import os, re, json, math, time, sqlite3, logging, threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, urlunparse, parse_qs, unquote
import requests
try:
 from curl_cffi import requests as browser_requests
except Exception:
 browser_requests=None
import xml.etree.ElementTree as ET
from bs4 import BeautifulSoup
from flask import Flask, jsonify, request, render_template_string

app=Flask(__name__)
logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"))
log=logging.getLogger("poketrack")
SCAN_LOCK=threading.Lock()
DB_INIT_LOCK=threading.Lock()
DB_READY=False
GOOGLE_RATE_LIMITED=False
DB_PATH=os.getenv("DB_PATH","/data/poketrack.db")
ZIP=os.getenv("START_ZIP","22601")
RADIUS=int(os.getenv("RADIUS_MILES","80"))
UA=os.getenv("USER_AGENT","Mozilla/5.0 (compatible; PokeTrackRadar/1.0)")
HEADERS={"User-Agent":UA,"Accept-Language":"en-US,en;q=0.9"}
JINA_CALLS=0
JINA_CALL_LIMIT=48
JINA_LOCK=threading.Lock()
def jina_read_url(target_url, timeout=8):
 global JINA_CALLS
 with JINA_LOCK:
  if JINA_CALLS>=JINA_CALL_LIMIT: return None
  JINA_CALLS+=1
 try:
  reader_url="https://r.jina.ai/"+target_url
  response=requests.get(reader_url,headers={"Accept":"text/plain","User-Agent":"Mozilla/5.0"},timeout=timeout)
  if not response.ok:
   log.warning("Jina Reader returned HTTP %s for %s",response.status_code,target_url[:160])
   return None
  log.info("Jina Reader fetched %s (%s chars)",target_url[:120],len(response.text))
  return response
 except requests.RequestException as e:
  log.warning("Jina Reader failed for %s: %s",target_url[:160],e)
  return None

def search_get(url, **kwargs):
 if browser_requests is not None:
  headers={k:v for k,v in {**HEADERS,**kwargs.pop("headers",{})}.items() if k.lower()!="user-agent"}
  headers.setdefault("Referer","https://www.google.com/")
  return browser_requests.get(url,headers=headers,impersonate="chrome151",**kwargs)
 return requests.get(url,**kwargs)

def retailer_get(url, **kwargs):
 host=(urlparse(url).hostname or "").lower()
 protected=("target.com","walmart.com","barnesandnoble.com","bestbuy.com","samsclub.com","costco.com")
 if browser_requests is not None and any(host==d or host.endswith("."+d) for d in protected):
  headers={k:v for k,v in {**HEADERS,**kwargs.pop("headers",{})}.items() if k.lower()!="user-agent"}
  headers.setdefault("Referer","https://www.google.com/")
  try:
   return browser_requests.get(url,headers=headers,impersonate="chrome151",**kwargs)
  except Exception as e:
   log.warning("Browser-impersonated request failed for %s; retrying standard HTTP: %s",host,e)
 return requests.get(url,**kwargs)

BROWSER_LOCK=threading.RLock()
BROWSER_MANAGER=None
BROWSER_INSTANCE=None
BROWSER_CONTEXT=None
BROWSER_PAGE_COUNT=0

def _close_browser():
 global BROWSER_MANAGER,BROWSER_INSTANCE,BROWSER_CONTEXT,BROWSER_PAGE_COUNT
 try:
  if BROWSER_CONTEXT is not None: BROWSER_CONTEXT.close()
 except Exception: pass
 try:
  if BROWSER_INSTANCE is not None: BROWSER_INSTANCE.close()
 except Exception: pass
 try:
  if BROWSER_MANAGER is not None: BROWSER_MANAGER.stop()
 except Exception: pass
 BROWSER_MANAGER=None; BROWSER_INSTANCE=None; BROWSER_CONTEXT=None; BROWSER_PAGE_COUNT=0

def _start_browser():
 global BROWSER_MANAGER,BROWSER_INSTANCE,BROWSER_CONTEXT
 from playwright.sync_api import sync_playwright
 BROWSER_MANAGER=sync_playwright().start()
 BROWSER_INSTANCE=BROWSER_MANAGER.chromium.launch(headless=True,args=[
  "--no-sandbox","--disable-dev-shm-usage","--disable-gpu",
  "--disable-background-networking","--disable-extensions",
  "--disable-features=Translate,BackForwardCache"
 ])
 BROWSER_CONTEXT=BROWSER_INSTANCE.new_context(
  locale="en-US",timezone_id="America/New_York",
  viewport={"width":1280,"height":800},device_scale_factor=1,
  java_script_enabled=True)
 log.info("Lightweight Chromium session started")

def browser_get(url, timeout=25, store=None):
 # One lightweight page at a time. Drop expensive assets and recycle the
 # browser periodically so retailer pages cannot accumulate renderer memory.
 global BROWSER_MANAGER,BROWSER_INSTANCE,BROWSER_CONTEXT,BROWSER_PAGE_COUNT
 from types import SimpleNamespace
 with BROWSER_LOCK:
  if BROWSER_INSTANCE is not None:
   try:
    if not BROWSER_INSTANCE.is_connected(): _close_browser()
   except Exception: _close_browser()
  if BROWSER_INSTANCE is None:
   try: _start_browser()
   except Exception:
    _close_browser()
    raise
  if BROWSER_PAGE_COUNT>=8:
   log.info("Recycling Chromium after %s product pages",BROWSER_PAGE_COUNT)
   _close_browser(); _start_browser()
  page=None
  try:
   page=BROWSER_CONTEXT.new_page()
   page.set_default_timeout(min(8000,timeout*1000))
   page.route("**/*",lambda route: route.abort() if route.request.resource_type in ("image","font","media") else route.continue_())
   response=page.goto(url,wait_until="domcontentloaded",timeout=timeout*1000)
   if store and "target.com" in (urlparse(url).hostname or ""):
    try:
     for label in ("Change store","Choose store","Edit store","My store"):
      locator=page.get_by_text(label,exact=False).first
      if locator.count():
       locator.click(timeout=1200); break
     fields=page.locator("input:visible")
     for idx in range(min(fields.count(),6)):
      field=fields.nth(idx)
      hint=((field.get_attribute("placeholder") or "")+" "+(field.get_attribute("aria-label") or "")).lower()
      if any(x in hint for x in ("zip","city","state","location","store")):
       field.fill(str(store.get("postcode") or store.get("city") or ""))
       page.wait_for_timeout(500)
       target_label=store.get("name") or store.get("city") or ""
       option=page.get_by_text(target_label,exact=False).last
       if option.count(): option.click(timeout=1200)
       for action in ("Save","Use this store","Select store","Set as my store","Confirm"):
        btn=page.get_by_role("button",name=re.compile(action,re.I)).first
        if btn.count():
         btn.click(timeout=1200); break
       break
    except Exception as e:
     log.info("Visible store selection not completed for %s: %s",store.get("name"),str(e)[:120])
   html=page.content()
   status=response.status if response else 200
   final_url=page.url
   BROWSER_PAGE_COUNT+=1
   return SimpleNamespace(ok=status<400,status_code=status,text=html,url=final_url,
    raise_for_status=lambda: (_ for _ in ()).throw(requests.HTTPError(f"HTTP {status} for {final_url}")) if status>=400 else None)
  except Exception as e:
   log.warning("Chromium page failed for %s: %s; restarting browser",url[:160],str(e)[:180])
   _close_browser()
   raise
  finally:
   if page is not None:
    try: page.close()
    except Exception: pass

RETAILERS={
 "Walmart":["walmart.com"],"Target":["target.com"],"Best Buy":["bestbuy.com"],
 "Barnes & Noble":["barnesandnoble.com"],"Costco":["costco.com"],"Sam's Club":["samsclub.com"],
 "Books-A-Million":["booksamillion.com"],"Hobby Lobby":["hobbylobby.com"],"Gabe's":["gabesstores.com"],
 "Amazon":["amazon.com"]
}
# Product sources are selected retailers only; seller type is classified per offer.
PRODUCT_SOURCES=RETAILERS
SCHEMA="""
CREATE TABLE IF NOT EXISTS stores(id INTEGER PRIMARY KEY, retailer TEXT NOT NULL, name TEXT NOT NULL, address TEXT,
 city TEXT, state TEXT, postcode TEXT, lat REAL NOT NULL, lon REAL NOT NULL, distance REAL NOT NULL,
 source TEXT NOT NULL, source_url TEXT, checked_at TEXT NOT NULL, UNIQUE(retailer,name,lat,lon));
CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, retailer TEXT NOT NULL, title TEXT NOT NULL,
 url TEXT NOT NULL UNIQUE, price TEXT, availability TEXT NOT NULL DEFAULT 'unknown',
 source TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,last_checked TEXT NOT NULL DEFAULT '',
 seller_verified INTEGER NOT NULL DEFAULT 0, seller_name TEXT, popularity_score INTEGER NOT NULL DEFAULT 0, popularity_reason TEXT);
CREATE TABLE IF NOT EXISTS poketrack_scan_runs(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, started_at TEXT NOT NULL,
 finished_at TEXT, status TEXT NOT NULL, found INTEGER DEFAULT 0, message TEXT,
 progress INTEGER NOT NULL DEFAULT 0, phase TEXT NOT NULL DEFAULT '', current INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS store_inventory(id INTEGER PRIMARY KEY,store_id INTEGER NOT NULL,product_url TEXT NOT NULL,product_title TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'unknown',quantity INTEGER,quantity_label TEXT NOT NULL DEFAULT 'count unavailable',source_url TEXT,detail TEXT,checked_at TEXT NOT NULL,UNIQUE(store_id,product_url));
CREATE TABLE IF NOT EXISTS store_inventory_checks(store_id INTEGER PRIMARY KEY,status TEXT NOT NULL,checked_at TEXT NOT NULL,detail TEXT);
CREATE TABLE IF NOT EXISTS retailer_scan_status(retailer TEXT PRIMARY KEY,status TEXT NOT NULL,checked_at TEXT NOT NULL,product_count INTEGER NOT NULL DEFAULT 0,detail TEXT NOT NULL DEFAULT '');
"""
def now(): return datetime.now(timezone.utc).isoformat()
def conn():
 global DB_READY
 os.makedirs(os.path.dirname(DB_PATH) or ".",exist_ok=True)
 c=sqlite3.connect(DB_PATH,timeout=60,check_same_thread=True)
 c.row_factory=sqlite3.Row
 c.execute("PRAGMA busy_timeout=60000")
 # Initialize persistent schema once; repeating DDL on every request caused
 # avoidable write contention while dashboard reads and scan writes overlapped.
 if not DB_READY:
  with DB_INIT_LOCK:
   if not DB_READY:
    mode=c.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    if str(mode).lower()!="wal":
     raise RuntimeError("SQLite WAL mode could not be enabled; got "+str(mode))
    c.execute("PRAGMA synchronous=NORMAL")
    c.executescript(SCHEMA)
    scan_cols={r[1] for r in c.execute("PRAGMA table_info(poketrack_scan_runs)")}
    for name,decl in [("progress","INTEGER NOT NULL DEFAULT 0"),("phase","TEXT NOT NULL DEFAULT ''"),("current","INTEGER NOT NULL DEFAULT 0"),("total","INTEGER NOT NULL DEFAULT 0")]:
     if name not in scan_cols: c.execute(f"ALTER TABLE poketrack_scan_runs ADD COLUMN {name} {decl}")
    cols={r[1] for r in c.execute("PRAGMA table_info(products)")}
    for name,decl in [("last_checked","TEXT NOT NULL DEFAULT ''"),("seller_verified","INTEGER NOT NULL DEFAULT 0"),("seller_name","TEXT"),("popularity_score","INTEGER NOT NULL DEFAULT 0"),("popularity_reason","TEXT"),("discovery_sources","TEXT"),("stock_checked_at","TEXT")]:
     if name not in cols: c.execute(f"ALTER TABLE products ADD COLUMN {name} {decl}")
    # A worker thread cannot survive a Railway container restart. Close stale
    # running rows so the dashboard never displays a permanently frozen scan.
    c.execute("UPDATE poketrack_scan_runs SET status='interrupted',finished_at=?,phase='Interrupted by service restart' WHERE status='running'",(now(),))
    c.commit()
    DB_READY=True
 else:
  c.execute("PRAGMA synchronous=NORMAL")
 return c

def haversine(a,b,c,d):
 r=3958.7613; p1,p2=math.radians(a),math.radians(c)
 return 2*r*math.asin(math.sqrt(math.sin((p2-p1)/2)**2+math.cos(p1)*math.cos(p2)*math.sin(math.radians(d-b)/2)**2))
def zip_origin(z):
 z=str(z).strip()
 if not re.fullmatch(r'\d{5}',z): raise RuntimeError('Enter a valid 5-digit US ZIP code')
 # ZIP-code endpoint; unlike the Census street-address endpoint, it accepts ZIP alone.
 try:
  r=requests.get('https://api.zippopotam.us/us/'+z,headers=HEADERS,timeout=20)
  r.raise_for_status(); places=r.json().get('places',[])
  if places:
   return float(places[0]['latitude']),float(places[0]['longitude'])
 except Exception as e:
  log.warning('ZIP lookup service failed for %s: %s; trying Census',z,e)
 # Census fallback using a city/state/ZIP query rather than ZIP-only address.
 r=requests.get('https://geocoding.geo.census.gov/geocoder/locations/onelineaddress',
  params={'address':'Winchester, Virginia '+z,'benchmark':'Public_AR_Current','format':'json'},headers=HEADERS,timeout=20)
 r.raise_for_status()
 matches=r.json().get('result',{}).get('addressMatches',[])
 if not matches: raise RuntimeError('ZIP '+z+' could not be geocoded by ZIP lookup or Census fallback')
 x=matches[0]['coordinates']; return float(x['y']),float(x['x'])
def discover_stores():
 # Import the researched branch list; no map service or Overpass request is used.
 import pathlib
 directory_path=pathlib.Path(__file__).with_name('store_directory.json')
 with directory_path.open(encoding='utf-8') as f: branches=json.load(f)
 origin_lat,origin_lon=zip_origin(ZIP)
 cache={}; saved=0; c=conn()
 # Remove obsolete Overpass-sourced map entries; preserve all product and scan history.
 c.execute("DELETE FROM stores WHERE source='OpenStreetMap'")
 for retailer,name,street,city,state,postcode,source_url in branches:
  if retailer not in RETAILERS: continue
  try:
   if postcode not in cache:
    zr=requests.get('https://api.zippopotam.us/us/'+postcode,headers=HEADERS,timeout=15)
    zr.raise_for_status(); places=zr.json().get('places',[])
    if not places: continue
    cache[postcode]=(float(places[0]['latitude']),float(places[0]['longitude']))
   lat,lon=cache[postcode]; dist=haversine(origin_lat,origin_lon,lat,lon)
   if dist>RADIUS: continue
   address=f'{street}, {city}, {state} {postcode}'
   c.execute('''INSERT INTO stores(retailer,name,address,city,state,postcode,lat,lon,distance,source,source_url,checked_at)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(retailer,name,lat,lon) DO UPDATE SET address=excluded.address,
    city=excluded.city,state=excluded.state,postcode=excluded.postcode,distance=excluded.distance,
    source=excluded.source,source_url=excluded.source_url,checked_at=excluded.checked_at''',
    (retailer,name,address,city,state,postcode,lat,lon,round(dist,1),'Retailer web research',source_url,now()))
   saved+=1
  except Exception as e: log.warning('Skipping directory entry %s %s: %s',retailer,name,e)
 c.commit(); c.close(); return saved
def clean_url(u):
 u=unquote(u or "")
 if u.startswith("/url?"): u=parse_qs(urlparse(u).query).get("q",[""])[0]
 if "duckduckgo.com/l/" in u: u=parse_qs(urlparse(u).query).get("uddg",[u])[0]
 p=urlparse(u)
 if p.hostname and ("google." in p.hostname or p.hostname.endswith(".google.com")):
  params=parse_qs(p.query)
  u=(params.get("q") or params.get("url") or params.get("adurl") or [""])[0]
  p=urlparse(u)
 if p.scheme not in ("http","https") or not p.netloc:return None
 if p.hostname and ("google." in p.hostname or "bing.com" in p.hostname):return None
 return urlunparse((p.scheme,p.netloc,p.path,"","",""))

def direct_catalog_url(retailer):
 # Public retailer catalog/search pages; no search-engine result pages or paid APIs.
 urls={
  "Target":"https://www.target.com/c/trading-card-games-cards-toys/pokemon/-/N-d4gjqZ569t0",
  "Walmart":"https://www.walmart.com/cp/pokemon/3580439",
  "Walgreens":"https://www.walgreens.com/q/all-pokemon-cards",
  "Best Buy":"https://www.bestbuy.com/site/pokemon/pokemon-trading-cards/pcmcat1741200145801.c",
  "Barnes & Noble":"https://www.barnesandnoble.com/s/pokemon",
  "Costco":"https://www.costco.com/CatalogSearch?keyword=pokemon",
  "Sam's Club":"https://www.samsclub.com/browse/Pokemon/16860219",
  "Dollar General":"https://www.dollargeneral.com/c/toys?page=4",
  "Hobby Lobby":"https://www.hobbylobby.com/search/?q=pokemon",
  "Books-A-Million":"https://www.booksamillion.com/search?query=pokemon",
  "Gabe's":"https://www.gabesstores.com/",
  "Amazon":"https://www.amazon.com/s?k=pokemon+trading+cards",
  "eBay":"https://www.ebay.com/sch/i.html?_nkw=pokemon+trading+cards+elite+trainer+box&LH_BIN=1",
  "TCGplayer":"https://www.tcgplayer.com/search/pokemon/product?productLineName=pokemon&q=Pokemon%20TCG%20Elite%20Trainer%20Box&view=grid",
  "Whatnot":"https://www.whatnot.com/search?query=pokemon%20trading%20cards",
  "Mercari":"https://www.mercari.com/search/?keyword=pokemon%20trading%20cards"
 }
 return urls.get(retailer)
def is_pokemon_tcg_title(title):
 title=(title or "").lower()
 if not re.search(r'pokemon|pokémon',title): return False
 if re.search(r'figure|plush|costume|apparel|backpack|toy car|lunch box|\bcoin\b|sleeves|playmat|binder|deck box|toploader|storage box',title): return False
 return bool(re.search(r'trading card|tcg|booster|elite trainer|etb|collection box|blister|tin|deck|card pack|card game',title))
def verify_retailer_seller(retailer, page_text):
 raw_text=page_text or ""
 text=raw_text.lower()