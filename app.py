import os, re, json, math, time, sqlite3, logging, threading
from difflib import SequenceMatcher
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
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
 "Target":["target.com"],"Walmart":["walmart.com"],"Best Buy":["bestbuy.com"],
"Barnes & Noble":["barnesandnoble.com"],"Costco":["costco.com"],
 "Sam's Club":["samsclub.com"],"Walgreens":["walgreens.com"],"Dollar General":["dollargeneral.com"],
 "Hobby Lobby":["hobbylobby.com"],"Books-A-Million":["booksamillion.com"],"Gabe's":["gabesstores.com"]
}
SCHEMA="""
CREATE TABLE IF NOT EXISTS stores(id INTEGER PRIMARY KEY, retailer TEXT NOT NULL, name TEXT NOT NULL, address TEXT,
 city TEXT, state TEXT, postcode TEXT, lat REAL NOT NULL, lon REAL NOT NULL, distance REAL NOT NULL,
 source TEXT NOT NULL, source_url TEXT, checked_at TEXT NOT NULL, UNIQUE(retailer,name,lat,lon));
CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, retailer TEXT NOT NULL, title TEXT NOT NULL,
 url TEXT NOT NULL UNIQUE, sku TEXT, price TEXT, availability TEXT NOT NULL DEFAULT 'unknown',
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
    for name,decl in [("last_checked","TEXT NOT NULL DEFAULT ''"),("sku","TEXT"),("seller_verified","INTEGER NOT NULL DEFAULT 0"),("seller_name","TEXT"),("popularity_score","INTEGER NOT NULL DEFAULT 0"),("popularity_reason","TEXT"),("discovery_sources","TEXT"),("stock_checked_at","TEXT"),("watch_sku","TEXT"),("purchase_mode","TEXT NOT NULL DEFAULT 'standard'"),("purchase_detail","TEXT NOT NULL DEFAULT ''"),("priority","INTEGER NOT NULL DEFAULT 0")]:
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
  "Amazon":"https://www.amazon.com/s?k=pokemon+trading+cards"
 }
 return urls.get(retailer)
def is_pokemon_tcg_title(title):
 title=(title or "").lower()
 if not re.search(r'pokemon|pokémon',title): return False
 if re.search(r'figure|plush|costume|apparel|backpack|toy car|lunch box',title): return False
 return bool(re.search(r'trading card|tcg|booster|elite trainer|etb|collection box|blister|tin|deck|card pack|card game',title))
def verify_retailer_seller(retailer, page_text):
 text=(page_text or "").lower()
 aliases={"Target":("target",),"Walmart":("walmart",),"Best Buy":("best buy","bestbuy")}
 sellers=re.findall(r'"seller"\s*:\s*\{[^{}]*?"name"\s*:\s*"([^"]+)"',text,re.I)
 sellers+=re.findall(r'sold\s*(?:and|&)\s*shipped\s*by\s+([a-z0-9 .&-]{2,60})',text,re.I)
 sellers+=re.findall(r'sold by\s+([a-z0-9 .&-]{2,60})',text,re.I)
 sellers=[re.sub(r"\s+"," ",x).strip(" .,:;") for x in sellers]
 if sellers:
  expected=aliases.get(retailer,(retailer.lower(),))
  if any(any(alias in name.lower() for alias in expected) for name in sellers):
   return True,retailer
  if retailer=="Best Buy":
   # Best Buy Marketplace listings are valid tracked offers too; preserve the
   # exact marketplace seller name instead of rejecting it as non-retailer.
   return True,sellers[0]
  return False,None
 if re.search(r"more options from marketplace sellers|marketplace only|third.party seller|sold by a third party",text):
  return False,None
 return True,"retailer offer (seller not separately named)"

def popularity_for(title, page_text):
 t=(title or "").lower(); body=(page_text or "").lower(); score=0; reason=[]
 for pts,term in [(35,"30th celebration"),(32,"ascended heroes"),(30,"chaos rising"),(28,"pitch black"),(27,"perfect order"),(26,"prismatic evolutions"),(25,"phantasmal flames"),(24,"151"),(23,"destined rivals"),(22,"pokemon day 2026"),(20,"first partner illustration"),(19,"delta reign"),(18,"black bolt"),(18,"white flare"),(17,"journey together"),(16,"surging sparks"),(15,"mega evolution")]:
  if term in t: score=max(score,pts); reason.append(term.title())
 if re.search(r"best.?sell|popular|top seller|customer favorite",body): score+=8; reason.append("retailer popularity")
 return min(score,100),(", ".join(reason) or "standard TCG listing")
def retailer_domain_match(url,domain):
 host=(urlparse(url).hostname or "").lower()
 domain=(domain or "").lower()
 return host==domain or host.endswith("."+domain)
def online_stock_status(page_text, embedded_text="", retailer=None):
 text=((page_text or "")+" "+(embedded_text or "")).lower()
 if re.search(r"captcha|robot or human|access denied|verify you are human|unusual traffic",text[:30000]): return "unknown"
 if re.search(r'aria-disabled="true"[^>]*>.*?add to cart|<button[^>]*disabled[^>]*>.*?add to cart|add to cart.{0,200}(?:disabled|aria-disabled="true")',text,re.S): return "unknown"
 if re.search(r'"availability"\s*:\s*"[^"]*(?:OutOfStock|SoldOut)',text): return "out_of_stock"
 if re.search(r'"availability"\s*:\s*"[^"]*(?:InStock|LimitedAvailability)',text):
  if retailer=="Target" and not re.search(r"add to cart|pickup today|available for pickup|available for shipping|ship it",text):
   return "unknown"
  return "in_stock"
 if re.search(r'"availability_status"\s*:\s*"out_of_stock"|"availabilityStatus"\s*:\s*"out_of_stock"',text): return "out_of_stock"
 if re.search(r'"availability_status"\s*:\s*"in_stock"|"availabilityStatus"\s*:\s*"in_stock"',text): return "in_stock"
 if re.search(r"out of stock|sold out|currently unavailable|not available online",text): return "out_of_stock"
 if re.search(r"add to cart|available to ship|in stock online|available online|ready to ship|available for pickup",text):
  if retailer=="Target" and re.search(r"loading|placeholder|disabled",text): return "unknown"
  return "in_stock"
 return "unknown"

RESTOCKR_TERMS_CACHE=[]
RESTOCKR_TERMS_CACHE_AT=0
def restockr_product_terms():
 global RESTOCKR_TERMS_CACHE,RESTOCKR_TERMS_CACHE_AT
 if RESTOCKR_TERMS_CACHE and time.time()-RESTOCKR_TERMS_CACHE_AT<21600:
  return RESTOCKR_TERMS_CACHE
 terms=[]
 # TrackaLacker public Pokemon tracker catalog: product names, not retailer stock truth.
 for page_no in range(1,5):
  try:
   url=f"https://www.trackalacker.com/articles/news/pokemon-trackers?page={page_no}"
   r=requests.get(url,headers=HEADERS,timeout=12); r.raise_for_status()
   soup=BeautifulSoup(r.text,"html.parser")
   for a in soup.select('a[href*="/products/showcase/"]'):
    label=re.sub(r"\s+"," ",a.get_text(" ",strip=True)).strip()
    label=re.sub(r"^\d+\s+options\s+","",label,flags=re.I)
    label=re.sub(r"\$\s*[\d,.]+(?:\s*-\s*\$\s*[\d,.]+)?$","",label).strip()
    if is_pokemon_tcg_title(label) and label.lower() not in [x.lower() for x in terms]:
     terms.append(label[:120])
  except requests.RequestException as e:
   log.warning("TrackaLacker catalog page %s unavailable: %s",page_no,e)
 # Rippr Restockr's daily-updated catalog adds more sealed-product names.
 try:
  r=requests.get("https://rippr.app/restockr",headers=HEADERS,timeout=20); r.raise_for_status()
  text=BeautifulSoup(r.text,"html.parser").get_text(" ",strip=True)
  pattern=re.compile(r"((?:(?:19|20)\d{2}\s+)?Pok[eé]mon[^$]{5,120}?)\s+Pok[eé]mon\s+\$",re.I)
  for match in pattern.finditer(text):
   title=re.sub(r"\s+"," ",match.group(1)).strip()
   if is_pokemon_tcg_title(title) and title.lower() not in [x.lower() for x in terms]:
    terms.append(title[:120])
 except requests.RequestException as e:
  log.warning("Rippr Restockr catalog unavailable: %s",e)
 # Card Restock Tracker publishes product-level in-stock and sold-out pages for independent shops.
 try:
  r=requests.get("https://cardrestocktracker.com/",headers=HEADERS,timeout=20); r.raise_for_status()
  soup=BeautifulSoup(r.text,"html.parser")
  for a in soup.select('a[href^="/us/"]'):
   href=a.get("href","")
   if "/store/" in href or href.endswith("/retailers"): continue
   label=re.sub(r"\s+"," ",a.get_text(" ",strip=True)).strip()
   label=re.split(r"\s+(?:in stock at|sold out)\b",label,flags=re.I)[0].strip()
   if not label or not re.search(r"booster|elite trainer|etb|collection|blister|tin|deck|card pack",label,re.I): continue
   title=label if re.search(r"pok[eé]mon",label,re.I) else "Pokemon TCG "+label
   if is_pokemon_tcg_title(title) and title.lower() not in [x.lower() for x in terms]:
    terms.append(title[:120])
 except requests.RequestException as e:
  log.warning("Card Restock Tracker catalog unavailable: %s",e)
 RESTOCKR_TERMS_CACHE=terms[:40]
 RESTOCKR_TERMS_CACHE_AT=time.time()
 log.info("TrackaLacker, Rippr Restockr and Card Restock Tracker supplied %s Pokémon TCG product names",len(RESTOCKR_TERMS_CACHE))
 return RESTOCKR_TERMS_CACHE

TRACKER_CANDIDATES_CACHE={}
TRACKER_CANDIDATES_CACHE_AT=0
def tracker_candidates(retailer):
 # TrackaLacker's product detail pages are access-restricted; use its public catalog for product names instead.
 return {}

SEED_PRODUCT_URLS={
 "Target":["https://www.target.com/p/-/A-1010892076","https://www.target.com/p/-/A-1011483406"],
 "Walmart":["https://www.walmart.com/ip/15718673510","https://www.walmart.com/ip/20161351456","https://www.walmart.com/ip/20754418655","https://business.walmart.com/ip/POKEMON-SV10-DESTINED-RIVALS-D7-ELITE-TRAINER-BOX/19965460207"],
 "Best Buy":[
  "https://www.bestbuy.com/product/pokemon-trading-card-game-30th-celebration-elite-trainer-box/JJG2TL8XCJ",
  "https://www.bestbuy.com/product/pokemon-trading-card-game-mega-evolution-pitch-black-elite-trainer-box/JJG2TL8J45",
  "https://www.bestbuy.com/product/pokemon-trading-card-game-mega-evolution-chaos-rising-elite-trainer-box/JJG2TL34RT",
  "https://www.bestbuy.com/product/pokemon-trading-card-game-mega-evolution-delta-reign-elite-trainer-box/JJG2TL8QGY",
  "https://www.bestbuy.com/product/pokemon-trading-card-game-mega-evolution-perfect-order-elite-trainer-box/JJG2TL3W86",
  "https://www.bestbuy.com/product/pokemon-trading-card-game-30th-celebration-ultra-premium-collection-day-or-night-1-ultra-premium-collection-per-order-styles-may-vary/JJG2TL8254"
 ]
}

BESTBUY_SKU_WATCHLIST={
 "6685559":"Pokémon - Trading Card Game: 30th Celebration Elite Trainer Box",
 "6685573":"Pokémon - Trading Card Game: 30th Celebration Booster Bundle",
 "6685563":"Pokémon - Trading Card Game: 30th Celebration Ultra-Premium Collection",
 "6685574":"Pokémon - Trading Card Game: 30th Celebration Tech Sticker Collection",
 "6685567":"Pokémon - Trading Card Game: 30th Celebration Knock Out Collection",
 "6685565":"Pokémon - Trading Card Game: 30th Celebration Poster Collection",
 "6685564":"Pokémon - Trading Card Game: 30th Celebration Figure Collection",
 "6685561":"Pokémon - Trading Card Game: 30th Celebration Tin",
 "6685568":"Pokémon - Trading Card Game: 30th Celebration Binder Collection",
 "6689677":"Pokémon - Trading Card Game: Mega Evolution Delta Reign Booster Box (36 Packs)",
 "6689672":"Pokémon - Trading Card Game: Mega Evolution Delta Reign Elite Trainer Box",
 "6689678":"Pokémon - Trading Card Game: Mega Evolution Delta Reign Booster Bundle",
 "6689673":"Pokémon - Trading Card Game: Mega Evolution Delta Reign 3-Pack Booster",
 "6689674":"Pokémon - Trading Card Game: Mega Evolution Delta Reign Sleeved Booster",
 "6639103":"Pokémon - Trading Card Game: Mega Evolution Elite Trainer Box",
 "6678361":"Pokémon - Trading Card Game: Mega Evolution Pitch Black Elite Trainer Box",
 "6678362":"Pokémon - Trading Card Game: Mega Evolution Pitch Black Booster Box (36 Packs)",
 "6673725":"Pokémon - Trading Card Game: Mega Evolution Chaos Rising Elite Trainer Box",
 "6606082":"Pokémon - Trading Card Game: Scarlet & Violet Prismatic Evolutions Elite Trainer Box",
 "6644581":"Pokémon - Trading Card Game: Mega Charizard X ex Ultra-Premium Collection"
}


BESTBUY_INVITE_ONLY_SKUS={
 "6689677":"Best Buy exclusive sales event — invitation required; request an invite.",
 "6606082":"Best Buy exclusive sales event — invitation required; request an invite."
}

BESTBUY_MARKETPLACE_SKU_URLS={
 "10890219":("Pokémon - Trading Card Game: Scarlet & Violet Destined Rivals Booster Box (36 Packs)","https://www.bestbuy.com/product/pokemon-trading-card-game-scarlet-violet-destined-rivals-booster-box-36-packs/JJG2TL25CG/sku/10890219"),
 "10983098":("Pokémon - Trading Card Game: Scarlet & Violet Journey Together Booster Box (36 Packs)","https://www.bestbuy.com/product/pokemon-trading-card-game-scarlet-violet-journey-together-booster-box-36-packs/JJG2TL2QS8/sku/10983098"),
 "11402077":("Pokémon - Trading Card Game: Charizard ex Super-Premium Collection","https://www.bestbuy.com/product/pokemon-trading-card-game-charizard-ex-super-premium-collection/J3YSYH83CQ/sku/11402077"),
 "11871215":("Pokémon - Trading Card Game: Collector Chest (Fall 2025)","https://www.bestbuy.com/product/pokemon-trading-card-game-collector-chest-fall-2025/JJG2TLXQ8R/sku/11871215"),
 "11871273":("Pokémon - Trading Card Game: Collector Chest (Fall 2025)","https://www.bestbuy.com/product/pokemon-trading-card-game-collector-chest-fall-2025/JJG2TLXQ8R/sku/11871273"),
 "12547983":("Pokémon - Trading Card Game: Collector Chest (Fall 2025)","https://www.bestbuy.com/product/pokemon-trading-card-game-collector-chest-fall-2025/JJG2TLXQ8R/sku/12547983"),
 "13102099":("Pokémon - Trading Card Game: Scarlet & Violet Journey Together Booster Display Box (36 Packs)","https://www.bestbuy.com/product/pokemon-pokemon-tcg-scarlet-violet-journey-together-booster-display-box-36-packs/JJG2TL2QSF/sku/13102099"),
 "13213784":("Pokémon - Trading Card Game: 30th Celebration Binder Collection","https://www.bestbuy.com/product/pokemon-trading-card-game-30th-celebration-binder-collection/JJG2TL8245/sku/13213784"),
 "12378226":("Pokémon - Pokémon TCG Scarlet & Violet Journey Together Booster Display (2-Pack)","https://www.bestbuy.com/product/pokemon-pokemon-scarlet-violet-journey-together-booster-display-2-pack/J3YSYH6FJG/sku/12378226")
}

def watchlist_sku_for_title(title):
 # Cross-reference retailer listings against the canonical Best Buy SKU watchlist.
 def tokens(value):
  words=re.findall(r"[a-z0-9]+",re.sub(r"pok[eé]mon","pokemon",(value or "").lower()))
  ignored={"pokemon","trading","card","game","tcg","the","and","with","per","order","may","vary","packs","pack"}
  return {w for w in words if w not in ignored and len(w)>1}
 candidate=tokens(title)
 if not candidate: return None
 best_sku=None; best_score=0.0
 for sku,canonical in BESTBUY_SKU_WATCHLIST.items():
  expected=tokens(canonical)
  if not expected: continue
  overlap=len(candidate & expected)/len(expected)
  ratio=SequenceMatcher(None," ".join(sorted(candidate))," ".join(sorted(expected))).ratio()
  score=max(overlap,ratio)
  if score>best_score: best_sku,best_score=sku,score
 return best_sku if best_score>=0.66 else None

def purchase_access_from_text(page_text):
 text=(page_text or "").lower()
 if re.search(r"available by invitation|available by invite|ask for an invite|invitation required|exclusive sales event|invite[- ]only|request an invitation",text):
  return "invite_required","Invitation required — request an invite; do not count as open checkout stock."
 if re.search(r"raffle|product drawing|purchase drawing|sweepstakes|enter to win|entry window|register for a chance|chance to purchase|drawing registration",text):
  return "raffle","Raffle/drawing entry required — track separately from ordinary stock."
 return "standard","Standard purchase flow; availability still depends on the retailer's stock signal."

def retailer_product_url_is_valid(retailer,url):
 path=(urlparse(url).path or "").lower()
 if retailer=="Target": return path.startswith("/p/") and bool(re.search(r"/a-\d+",path))
 if retailer=="Walmart": return bool(re.match(r"^/ip/(?:[^/]+/)?\d+",path))
 if retailer=="Best Buy": return path.startswith("/product/") or bool(re.match(r"^/site/.+\.p",path))
 if path.startswith(("/search","/s/","/q/","/c/","/category/","/browse/")): return False
 return True

def bestbuy_sku_product_url(sku,title):
 slug=re.sub(r"[^a-z0-9]+","-",title.lower().replace("pokémon","pokemon")).strip("-")
 return f"https://www.bestbuy.com/product/{slug}/{sku}"

def search_products(retailer, progress_callback=None):
 global GOOGLE_RATE_LIMITED
 catalog=direct_catalog_url(retailer)
 domain=RETAILERS[retailer][0]
 found={}
 if retailer=="Best Buy":
  for sku,title in BESTBUY_SKU_WATCHLIST.items():
   # Best Buy product pages resolve from a human-readable slug plus the exact SKU.
   found[bestbuy_sku_product_url(sku,title)]=title
  for sku,(title,url) in BESTBUY_MARKETPLACE_SKU_URLS.items():
   found[url]=title
 def add_candidate(raw_url,title):
  u=clean_url(raw_url)
  title=(title or "").strip()
  if not u or not retailer_domain_match(u,domain) or not retailer_product_url_is_valid(retailer,u): return
  if not title or not is_pokemon_tcg_title(title): return
  if retailer!="Best Buy" and not watchlist_sku_for_title(title): return
  found.setdefault(u,title[:250])
 for seed in (SEED_PRODUCT_URLS.get(retailer,[]) if retailer != "Best Buy" else []):
  seed_url=clean_url(seed)
  if seed_url and retailer_domain_match(seed_url,domain) and retailer_product_url_is_valid(retailer,seed_url):
   found.setdefault(seed_url,"Pokemon TCG Elite Trainer Box")
 if catalog and retailer != "Best Buy":
  try:
   # Target category listings are paginated. Walk the visible category pages and
   # collect every retailer-owned product link exposed by the page, not just a
   # small hand-picked sample. Stop at the retailer's last page or a safe ceiling.
   page_urls=[catalog]
   seen_pages=set()
   while page_urls and len(seen_pages)<(30 if retailer=="Target" else 1):
    page_url=page_urls.pop(0)
    if page_url in seen_pages: continue
    seen_pages.add(page_url)
    if progress_callback: progress_callback(0.02+0.18*len(seen_pages)/30,f"{retailer}: reading catalog page {len(seen_pages)} (up to 30)")
    r=retailer_get(page_url,headers=HEADERS,timeout=18)
    r.raise_for_status()
    soup=BeautifulSoup(r.text,"html.parser")
    for a in soup.select("a[href]"):
     title=a.get_text(" ",strip=True)
     if not title:
      image_node=a.find("img")
      title=(image_node.get("alt") if image_node else None) or a.get("aria-label") or a.get("title") or ""
     if not title and a.parent: title=a.parent.get_text(" ",strip=True)
     add_candidate(requests.compat.urljoin(page_url,a.get("href","")),title)
    if retailer=="Target":
     for selector in ('a[rel="next"]','a[aria-label*="Next" i]','a[data-test*="next" i]'):
      nxt=soup.select_one(selector)
      if nxt and nxt.get("href"):
       nu=requests.compat.urljoin(page_url,nxt["href"])
       if nu not in seen_pages: page_urls.append(nu)
       break
     if not page_urls and len(seen_pages)<30:
      from urllib.parse import urlsplit,urlunsplit,parse_qsl,urlencode
      parts=urlsplit(page_url); params=dict(parse_qsl(parts.query))
      current=int(params.get("Nao","0") or 0)
      params["Nao"]=str(current+24)
      next_url=urlunsplit((parts.scheme,parts.netloc,parts.path,urlencode(params),parts.fragment))
      if next_url not in seen_pages: page_urls.append(next_url)
   def walk_catalog_json(obj):
    if isinstance(obj,dict):
     name=obj.get("name") or obj.get("title") or obj.get("productName")
     url=obj.get("url") or obj.get("productUrl") or obj.get("productURL") or obj.get("canonicalUrl") or obj.get("href")
     if isinstance(name,str) and isinstance(url,str):
      add_candidate(requests.compat.urljoin(catalog,url),name)
     for value in obj.values():
      if isinstance(value,(dict,list)): walk_catalog_json(value)
    elif isinstance(obj,list):
     for value in obj:
      if isinstance(value,(dict,list)): walk_catalog_json(value)
   for node in soup.select('script[type="application/ld+json"],script#__NEXT_DATA__,script[type="application/json"]'):
    try:
     data=json.loads(node.string or node.get_text())
     walk_catalog_json(data)
    except Exception: pass
  except requests.RequestException as e:
   log.warning("Direct catalog unavailable for %s: %s; using public search fallback",retailer,e)
 # Target's catalog is rendered dynamically and may return an incomplete page to
 # ordinary HTTP clients. Use Jina Reader's text rendering as a fallback to
 # collect actual Target product-page links across its paginated catalog.
 if retailer=="Target" and len(found)<20:
  from urllib.parse import urlsplit,urlunsplit,parse_qsl,urlencode
  for page_no in range(3):
   parts=urlsplit(catalog); params=dict(parse_qsl(parts.query))
   params["Nao"]=str(page_no*24)
   target_page=urlunsplit((parts.scheme,parts.netloc,parts.path,urlencode(params),parts.fragment))
   if progress_callback: progress_callback(0.08+0.10*(page_no+1)/32,f"Target: reading catalog results page {page_no+1}/32")
   rendered=jina_read_url(target_page,timeout=20)
   if not rendered or not rendered.ok:
    log.warning("Target rendered catalog page %s could not be read",page_no+1)
    continue
   page_text=rendered.text or ""
   page_added=0
   for match in re.finditer(r'\[([^\]\n]{3,250})\]\((https?://[^)\s]+)\)',page_text):
    title=re.sub(r"^\d+†","",match.group(1)).strip()
    url=match.group(2).rstrip(".,")
    before=len(found)
    add_candidate(url,title)
    if len(found)>before: page_added+=1
   log.info("Target rendered catalog page %s: %s product URLs collected (%s total)",page_no+1,page_added,len(found))
   if page_no>=3 and page_added==0:
    break
 # Retailer-owned XML sitemaps are a no-search-engine discovery path and
 # can expose product URLs even when the site's search page is JS-rendered.
 sitemap_queue=[]
 if progress_callback: progress_callback(0.22,f"{retailer}: checking retailer sitemap index")
 try:
  robots=retailer_get("https://www."+domain+"/robots.txt",headers=HEADERS,timeout=8)
  if robots.ok:
   for line in robots.text.splitlines():
    if line.lower().startswith("sitemap:"):
     sitemap_queue.append(line.split(":",1)[1].strip())
 except requests.RequestException as e:
  log.warning("Robots.txt unavailable for %s: %s",retailer,e)
 if not sitemap_queue and retailer != "Best Buy": sitemap_queue=[f"https://www.{domain}/sitemap.xml"]
 sitemap_seen=set()
 sitemap_product_count=0
 while retailer != "Best Buy" and sitemap_queue and len(sitemap_seen)<8 and sitemap_product_count<150:
  sitemap_url=sitemap_queue.pop(0)
  if sitemap_url in sitemap_seen: continue
  sitemap_seen.add(sitemap_url)
  if progress_callback: progress_callback(0.22+0.12*min(1,len(sitemap_seen)/40),f"{retailer}: checking sitemap {len(sitemap_seen)} of up to 40")
  try:
   response=retailer_get(sitemap_url,headers=HEADERS,timeout=8)
   if not response.ok: continue
   root=ET.fromstring(response.content)
   locs=[(node.text or "").strip() for node in root.iter() if node.tag.lower().endswith("loc") and node.text]
   if root.tag.lower().endswith("sitemapindex"):
    preferred=[u for u in locs if any(term in u.lower() for term in ("product","catalog","item","pdp"))]
    sitemap_queue.extend((preferred or locs)[:8])
    continue
   for product_url in locs:
    if "pokemon" not in product_url.lower(): continue
    if not retailer_domain_match(product_url,domain): continue
    slug_title=unquote(urlparse(product_url).path.rsplit("/",1)[-1]).replace("-"," ")
    add_candidate(product_url,slug_title)
    sitemap_product_count+=1
    if sitemap_product_count>=500: break
  except (requests.RequestException,ET.ParseError) as e:
   log.warning("Retailer sitemap unavailable for %s (%s): %s",retailer,sitemap_url,e)
 if sitemap_product_count:
  log.info("%s: %s Pokémon URLs found in retailer-owned sitemaps",retailer,sitemap_product_count)
 # Free, keyless Bing RSS discovery. This public search-results feed requires no account or key.
 # Results discover candidate URLs only; retailer pages remain the source of truth.
 search_terms=[
  '"30th Celebration" OR "Delta Reign"',
  '"Prismatic Evolutions" OR "Pitch Black" OR "Charizard ex" OR "Journey Together" OR "Destined Rivals"'
 ]
 for term_index,term in enumerate(search_terms if retailer != "Best Buy" else [],1):
  query=f"site:{domain} ({term})"
  try:
   if progress_callback: progress_callback(0.24+0.08*term_index/len(search_terms),f"{retailer}: searching public product results {term_index}/{len(search_terms)}")
   rss_url="https://www.bing.com/search?format=rss&count=50&q="+requests.utils.quote(query)
   sr=requests.get(rss_url,headers={**HEADERS,"Accept":"application/rss+xml, application/xml;q=0.9, */*;q=0.8"},timeout=12)
   sr.raise_for_status()
   root=ET.fromstring(sr.content)
   for item in root.findall(".//item"):
    result_title=(item.findtext("title") or "").strip()
    result_link=(item.findtext("link") or "").strip()
    result_desc=(item.findtext("description") or "").strip()
    candidates_from_result=[]
    if result_link: candidates_from_result.append(result_link)
    # Some RSS entries expose retailer links in description anchors.
    for raw in re.findall(r"""href=['"]([^'"]+)['"]""",result_desc,re.I):
     candidates_from_result.append(raw)
    for raw in candidates_from_result:
     raw=unquote(raw.replace("&amp;","&"))
     if "bing.com/ck/a" in raw:
      try:
       from urllib.parse import urlparse as local_urlparse,parse_qs as local_parse_qs
       params=local_parse_qs(local_urlparse(raw).query)
       encoded=params.get("u",[""])[0]
       if encoded.startswith("a1"):
        import base64
        raw=base64.urlsafe_b64decode(encoded[2:]+"===" ).decode("utf-8","ignore")
      except Exception: pass
     raw=raw.split("&amp;")[0]
     add_candidate(raw,result_title)
   log.info("%s: Bing RSS query %s found %s total candidate URLs",retailer,term_index,len(found))
  except (requests.RequestException,ET.ParseError) as e:
   log.warning("%s: free Bing RSS discovery query failed (%s): %s",retailer,term_index,str(e)[:180])
 # Search-engine results supplement retailer catalog pages, sitemaps and curated seeds.
 products=[]; c=conn()
 if retailer=="Best Buy":
  keep_urls=[bestbuy_sku_product_url(sku,title) for sku,title in BESTBUY_SKU_WATCHLIST.items()]
  keep_urls.extend(url for _,url in BESTBUY_MARKETPLACE_SKU_URLS.values())
  placeholders=",".join("?" for _ in keep_urls)
  c.execute(f"DELETE FROM products WHERE retailer=? AND url NOT IN ({placeholders})",("Best Buy",*keep_urls))
  # Commit the pruning before network requests and progress updates. Leaving this
  # DELETE transaction open held SQLite's single writer lock while the scan's
  # progress callback opened a second connection, causing "database is locked".
  c.commit()
 priority=("30th","delta-reign","ascended-heroes","chaos-rising","pitch-black","prismatic","mega-evolution","151","charizard","booster-bundle","elite-trainer")
 candidate_limit=len(BESTBUY_SKU_WATCHLIST) if retailer=="Best Buy" else 30
 candidates=sorted(found.items(),key=lambda item:(0 if any(term in (item[0]+" "+item[1]).lower() for term in priority) else 1))[:candidate_limit]
 if retailer=="Best Buy":
  # Keep the 20 direct retailer SKUs on every 15-minute pass. Marketplace
  # offer URLs remain stored separately; scanning all 29 pages hits the
  # keyless reader's rate limit and obscures the direct-stock pass.
  direct_sku_urls={bestbuy_sku_product_url(sku,title) for sku,title in BESTBUY_SKU_WATCHLIST.items()}
  candidates=[item for item in candidates if item[0] in direct_sku_urls]
 def fetch_candidate(item):
  u,title=item
  try:
   page=retailer_get(u,headers=HEADERS,timeout=18)
   if (retailer in ("Target","Best Buy") and ((not page.ok) or re.search(r"robot or human|captcha|verify you are human|access denied|unusual traffic",page.text[:30000],re.I))):
    rendered=jina_read_url(u,timeout=20)
    if rendered and rendered.ok:
     log.info("%s product page retrieved through rendered-page fallback: %s",retailer,u)
     return item,rendered
   if (not page.ok) or re.search(r"robot or human|captcha|verify you are human|access denied|unusual traffic",page.text[:30000],re.I):
    log.info("Retailer page blocked for %s; availability remains unknown",u)
    return item,None
   return item,page
  except Exception as e:
   log.debug("Retailer product fetch failed for %s: %s",u,e)
   return item,None
 fetched=[]
 if progress_callback: progress_callback(0.35,f"{retailer}: found {len(candidates)} product pages; checking availability")
 with ThreadPoolExecutor(max_workers=6) as pool:
  futures={pool.submit(fetch_candidate,item):item for item in candidates}
  for completed,future in enumerate(as_completed(futures),1):
   try: fetched.append(future.result())
   except Exception: fetched.append((futures[future],None))
   if progress_callback: progress_callback(0.35+0.55*completed/max(1,len(candidates)),f"{retailer}: checked {completed} of {len(candidates)} product pages")
 log.info("%s: checking %s retailer product pages from %s discovered candidates",retailer,len(candidates),len(found))
 for (candidate_index,((u,title),page)) in enumerate(fetched,1):
  try:
   if page is None:
    log.info("%s candidate %s: request failed",retailer,candidate_index)
    continue
   if not page.ok:
    log.info("%s candidate %s: retailer page HTTP %s",retailer,candidate_index,page.status_code)
    continue
   ps=BeautifulSoup(page.text,"html.parser")
   page_text=ps.get_text(" ",strip=True)
   page_sku_match=re.search(r"/(\d{7,8})(?:/|$)",urlparse(u).path)
   page_sku=page_sku_match.group(1) if page_sku_match else None
   embedded=" ".join(x.get_text(" ",strip=True) for x in ps.select("script[type='application/ld+json'],script#__NEXT_DATA__,script[type='application/json']"))
   verification_text=(page_text+" "+embedded)[:500000]
   og=ps.find("meta",property="og:title")
   if og and og.get("content"):
    title=og["content"][:250]
   elif ps.title:
    title=ps.title.get_text(" ",strip=True)[:250]
   elif "URL Source:" in page.text:
    heading=re.search(r"^#\s+(.+)$",page.text,re.M)
    title=heading.group(1).strip()[:250] if heading else ""
   else:
    title=""
   if retailer=="Best Buy" and page_sku in BESTBUY_SKU_WATCHLIST and not is_pokemon_tcg_title(title):
    title=BESTBUY_SKU_WATCHLIST[page_sku]
   price=None
   # Read the actual Product/Offer price from JSON-LD where retailers publish it.
   def find_offer_price(obj):
    if isinstance(obj,dict):
     offers=obj.get("offers")
     if isinstance(offers,dict):
      val=offers.get("price") or offers.get("lowPrice")
      if val is not None: return str(val)
     if isinstance(offers,list):
      for offer in offers:
       if isinstance(offer,dict) and (offer.get("price") or offer.get("lowPrice")) is not None:
        return str(offer.get("price") or offer.get("lowPrice"))
     for value in obj.values():
      found_price=find_offer_price(value)
      if found_price: return found_price
    elif isinstance(obj,list):
     for value in obj:
      found_price=find_offer_price(value)
      if found_price: return found_price
    return None
   for node in ps.select('script[type="application/ld+json"]'):
    try:
     structured=json.loads(node.string or node.get_text())
     price=find_offer_price(structured)
     if price: break
    except Exception: pass
   if not price:
    for sel in ['meta[property="product:price:amount"]','meta[property="og:price:amount"]','meta[itemprop="price"]']:
     n=ps.select_one(sel)
     if n and n.get("content"):
      price=n["content"].strip()
      if re.fullmatch(r"\\d+(?:\\.\\d{1,2})?",price): break
      price=None
   if not price:
    price_match=re.search(r"(?:Price|Our price|Now)\\s*:?\\s*\\$\\s*(\\d{1,4}(?:,\\d{3})*(?:\\.\\d{2})?)",page_text,re.I)
    if not price_match: price_match=re.search(r"\\$\\s*(\\d{1,4}(?:,\\d{3})*\\.\\d{2})",page_text)
    if price_match: price=price_match.group(1).replace(",","")
   if not is_pokemon_tcg_title(title):
    log.info("%s candidate %s rejected: page title not a Pokémon TCG product (%s)",retailer,candidate_index,title[:100])
    continue
   verified,seller=verify_retailer_seller(retailer,verification_text)
   if not verified and retailer=="Best Buy" and page_sku in BESTBUY_SKU_WATCHLIST:
    verified,seller=True,"Best Buy"
   if not verified:
    log.info("%s candidate %s rejected: seller not verified (%s)",retailer,candidate_index,title[:100])
    continue
   stock=online_stock_status(page_text,embedded+" "+page.text,retailer)
   purchase_mode,purchase_detail=purchase_access_from_text(verification_text+" "+page.text)
   if retailer=="Best Buy" and page_sku in BESTBUY_INVITE_ONLY_SKUS:
    purchase_mode="invite_required"
    purchase_detail=BESTBUY_INVITE_ONLY_SKUS[page_sku]
   # Invitation and raffle pages are actionable leads, not open-to-everyone stock.
   if purchase_mode=="invite_required": stock="invite_required"
   elif purchase_mode=="raffle": stock="raffle"
   log.info("%s verified: %s | online=%s | access=%s | price=%s",retailer,title[:100],stock,purchase_mode,price)
   score,reason=popularity_for(title,verification_text)
   t=now()
   sku=page_sku
   watch_sku=(sku if retailer=="Best Buy" and sku in BESTBUY_SKU_WATCHLIST else watchlist_sku_for_title(title))
   priority=1 if purchase_mode in ("invite_required","raffle") else 0
   c.execute("""INSERT INTO products(retailer,title,url,sku,price,availability,source,first_seen,last_seen,last_checked,seller_verified,seller_name,popularity_score,popularity_reason,discovery_sources,stock_checked_at,watch_sku,purchase_mode,purchase_detail,priority)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET title=excluded.title,sku=COALESCE(excluded.sku,products.sku),
    price=COALESCE(excluded.price,products.price),seller_verified=excluded.seller_verified,seller_name=excluded.seller_name,
    popularity_score=excluded.popularity_score,popularity_reason=excluded.popularity_reason,
    availability=excluded.availability,source=excluded.source,last_seen=excluded.last_seen,
    last_checked=excluded.last_checked,discovery_sources=excluded.discovery_sources,stock_checked_at=excluded.stock_checked_at,
    watch_sku=COALESCE(excluded.watch_sku,products.watch_sku),purchase_mode=excluded.purchase_mode,
    purchase_detail=excluded.purchase_detail,priority=excluded.priority""",
    (retailer,title,u,sku,price,stock,"retailer product page",t,t,t,1,seller,score,reason,("Best Buy SKU watchlist + Marketplace offers; matched to canonical watch SKU" if retailer=="Best Buy" else "Retailer catalog/sitemap + free Bing RSS + curated seeds; matched to canonical watch SKU by product title"),t,watch_sku,purchase_mode,purchase_detail,priority))
   products.append({"retailer":retailer,"title":title,"sku":sku,"url":u,"price":price,"availability":stock,"seller":seller,"popularity_score":score,"popularity_reason":reason})
  except Exception as e:
   log.warning("Retailer product page parse failed for %s (%s): %s",retailer,u,e)
 c.commit(); c.close()
 log.info("%s: %s retailer-owned Pokémon TCG product pages verified from %s candidates",retailer,len(products),len(found))
 return products

def branch_stock_status(blob):
 blob=(blob or "").lower()
 if re.search(r'out of stock|sold out|unavailable for pickup|not available at this store',blob): return "out_of_stock",None,"Out of stock"
 if re.search(r'in stock|available for pickup|pickup available|ready for pickup|limited stock|available now',blob):
  m=re.search(r'(?:only\s*)?(\d+)\s*(?:left|available|in stock)',blob)
  qty=int(m.group(1)) if m else None
  return "in_stock",qty,(str(qty) if qty is not None else "count unavailable")
 return "unknown",None,"count unavailable"
def branch_matches_page(store, page_text):
 text=(page_text or "").lower()
 postcode=str(store.get("postcode") or "").strip().lower()
 city=str(store.get("city") or "").strip().lower()
 name=str(store.get("name") or "").strip().lower()
 address=str(store.get("address") or "").strip().lower()
 # Require an exact branch identifier, not merely the same retailer or ZIP region.
 if postcode and postcode in text and city and city in text: return True
 if name and len(name)>5 and name in text: return True
 street=re.match(r'\s*(\d+)',address)
 if street and city and re.search(r'\b'+re.escape(street.group(1))+r'\b',text) and city in text: return True
 return False
def inventory_status_from_product_page(page_text):
 text=(page_text or "").lower()
 # Do not interpret shipping, delivery, or generic Add to Cart as local store stock.
 if re.search(r'not available at this store|not sold at your store|out of stock at this store|unavailable for pickup at this store',text):
  return "out_of_stock",None,"Out of stock"
 if re.search(r'in stock at this store|available for pickup at this store|pickup available at this store|in stock at \w[\w -]{0,45}store',text):
  m=re.search(r'(?:only\s*)?(\d+)\s*(?:left|available|in stock)',text)
  qty=int(m.group(1)) if m else None
  return "in_stock",qty,(str(qty) if qty is not None else "count unavailable")
 return "unknown",None,"count unavailable"
def scan_store_inventory(progress_callback=None):
 c=conn()
 stores=[dict(x) for x in c.execute("SELECT * FROM stores ORDER BY retailer,distance")]
 products=[dict(x) for x in c.execute("SELECT * FROM products WHERE seller_verified=1 ORDER BY popularity_score DESC,last_seen DESC LIMIT 30")]
 checked=0; confirmed=0; unknown=0; errors=0; unsupported=0
 target_stores=[x for x in stores if x["retailer"]=="Target"]
 work_total=max(1,len(stores)+len(target_stores)*len(products)); work_done=0
 # Target begins rate-limiting this shared server after repeated product-page
 # requests. Once it returns 403/429 or Chromium crashes, stop requesting more
 # Target pages for this run instead of spending many minutes repeating failures.
 target_access_blocked=False
 target_access_block_reason=""
 for store in stores:
  if store["retailer"]!="Target":
   unsupported+=1
   detail="This retailer does not expose a supported branch-level stock source yet; online listings are not counted as local stock."
   c.execute("INSERT INTO store_inventory_checks(store_id,status,checked_at,detail) VALUES(?,?,?,?) ON CONFLICT(store_id) DO UPDATE SET status=excluded.status,checked_at=excluded.checked_at,detail=excluded.detail",(store["id"],"unsupported",now(),detail))
   c.commit(); work_done+=1
   if progress_callback: progress_callback(work_done,work_total,"Skipping unsupported branch-level source")
   continue
  branch_rows=[]; failures=0
  for product in products:
   if target_access_blocked:
    work_done+=1
    if progress_callback: progress_callback(work_done,work_total,f"Target checks paused: {target_access_block_reason}")
    continue
   try:
    page=browser_get(product["url"],timeout=25,store=store)
    if not page.ok: raise requests.HTTPError(f"Retailer page HTTP {page.status_code}")
    soup=BeautifulSoup(page.text,"html.parser")
    visible=re.sub(r"\s+"," ",soup.get_text(" ",strip=True)).lower()
    street=(store.get("address") or "").split(",")[0].lower()
    street_token=street.split()[0] if street else ""
    branch_name=(store.get("name") or "").lower()
    zip_code=str(store.get("postcode") or "")
    branch_context=(branch_name and branch_name in visible) or (street_token and street_token in visible and zip_code and zip_code in visible)
    status,quantity,label=branch_stock_status(visible)
    if not branch_context:
     status="unknown"; quantity=None
     evidence="Rendered product page did not visibly confirm this exact branch; stock left unknown"
    else:
     evidence=f"Rendered Target product page; branch context visible; {label}"
    branch_rows.append((product["url"],product["title"],status,quantity,evidence))
   except Exception as e:
    failures+=1
    error_text=str(e)
    log.warning("Target browser check failed for %s at %s: %s",product.get("title"),store.get("name"),error_text[:180])
    if "HTTP 403" in error_text or "HTTP 429" in error_text or "Target crashed" in error_text:
     target_access_blocked=True
     target_access_block_reason=("Target returned an access/rate-limit response" if ("HTTP 403" in error_text or "HTTP 429" in error_text) else "Target's browser renderer crashed")
   finally:
    work_done+=1
    if progress_callback: progress_callback(work_done,work_total,f"Checking {store.get('name','Target branch')} — {product.get('title','product')}")
  if not products:
   work_done+=1
   if progress_callback: progress_callback(work_done,work_total,f"No product pages available for {store.get('name','Target branch')}")
  if branch_rows:
   c.execute("DELETE FROM store_inventory WHERE store_id=?",(store["id"],))
  for url,title,status,quantity,evidence in branch_rows:
   checked_at=now()
   label=(f"Retailer-reported units: {quantity}" if quantity is not None else "Count unavailable")
   c.execute("""INSERT INTO store_inventory(store_id,product_url,product_title,status,quantity,quantity_label,source_url,detail,checked_at)
    VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(store_id,product_url) DO UPDATE SET product_title=excluded.product_title,status=excluded.status,quantity=excluded.quantity,quantity_label=excluded.quantity_label,source_url=excluded.source_url,detail=excluded.detail,checked_at=excluded.checked_at""",
    (store["id"],url,title,status,quantity,label,url,evidence,checked_at))
   if status=="in_stock": confirmed+=1
   elif status=="unknown": unknown+=1
  state_value="checked" if branch_rows and failures==0 else ("partial" if branch_rows else "error")
  detail=f"Chromium browser scan: {sum(1 for x in branch_rows if x[2]=='in_stock')} in stock; {len(branch_rows)} product pages visited; {failures} browser errors."
  c.execute("INSERT INTO store_inventory_checks(store_id,status,checked_at,detail) VALUES(?,?,?,?) ON CONFLICT(store_id) DO UPDATE SET status=excluded.status,checked_at=excluded.checked_at,detail=excluded.detail",(store["id"],state_value,now(),detail))
  c.commit(); checked+=1
 c.close()
 return {"confirmed_products":confirmed,"message":f"Browser-based retailer scan: {checked} Target branches visited; {confirmed} confirmed product/store listings in stock; {unknown} unknown; {errors} branch errors; {unsupported} other retailer branches not yet supported."}

def update_scan_progress(run_id, progress, phase, current=0, total=0):
 c=conn()
 c.execute("UPDATE poketrack_scan_runs SET progress=?,phase=?,current=?,total=? WHERE id=? AND status='running'",
  (max(0,min(99,int(progress))),str(phase)[:240],int(current),int(total),run_id))
 c.commit();c.close()

def run_scan(kind):
 global JINA_CALLS
 if not SCAN_LOCK.acquire(blocking=False):
  return {"status":"busy","message":"A scan is already running. Please wait for it to finish."},409
 JINA_CALLS=0
 try:
  c=conn(); cur=c.execute("INSERT INTO poketrack_scan_runs(kind,started_at,status,progress,phase) VALUES(?,?,?,0,?)",(kind,now(),"running","Starting scan")); rid=cur.lastrowid;c.commit();c.close()
 except Exception:
  SCAN_LOCK.release()
  raise
 total=0; notes=[]; retailer_failures=[]
 try:
  if kind in ("all","stores"):
   update_scan_progress(rid,1,"Discovering physical store locations",0,1)
   n=discover_stores();total+=n;notes.append(f"{n} physical store locations discovered")
   update_scan_progress(rid,10 if kind=="all" else 95,"Physical store directory refreshed",1,1)
  if kind in ("all","products","bestbuy"):
   retailer_names=["Best Buy"] if kind=="bestbuy" else list(RETAILERS)
   for idx,retailer in enumerate(retailer_names,1):
    phase_pct=(10+int(idx*60/len(retailer_names))) if kind=="all" else int(idx*95/len(retailer_names))
    update_scan_progress(rid,phase_pct-1,f"Scanning {retailer} product listings",idx-1,len(retailer_names))
    status_conn=conn()
    status_conn.execute("INSERT INTO retailer_scan_status(retailer,status,checked_at,product_count,detail) VALUES(?,?,?,?,?) ON CONFLICT(retailer) DO UPDATE SET status=excluded.status,checked_at=excluded.checked_at,product_count=excluded.product_count,detail=excluded.detail",(retailer,"running",now(),0,"Scan in progress"))
    status_conn.commit();status_conn.close()
    try:
     def retailer_progress(fraction,detail):
      bounded=max(0.0,min(0.99,float(fraction)))
      pct=10+int(60*(idx-1+bounded)/len(retailer_names)) if kind=="all" else int(95*(idx-1+bounded)/len(retailer_names))
      update_scan_progress(rid,pct,detail,idx-1,len(retailer_names))
     n=len(search_products(retailer,progress_callback=retailer_progress));total+=n;notes.append(f"{retailer}: {n} product pages")
     retailer_status="successful";retailer_detail=f"Scan completed; {n} verified product pages"
    except Exception as e:
     retailer_failures.append(retailer)
     notes.append(f"{retailer}: FAILED — {str(e)[:100]}")
     log.exception("Product listing scan failed for %s",retailer)
     n=0;retailer_status="unsuccessful";retailer_detail=str(e)[:500]
    status_conn=conn()
    status_conn.execute("UPDATE retailer_scan_status SET status=?,checked_at=?,product_count=?,detail=? WHERE retailer=?",(retailer_status,now(),n,retailer_detail,retailer))
    status_conn.commit();status_conn.close()
    update_scan_progress(rid,phase_pct,f"{retailer}: scan finished"+(" with errors" if retailer in retailer_failures else ""),idx,len(retailer_names))
  if kind in ("all","inventory"):
   base=70 if kind=="all" else 0
   span=29 if kind=="all" else 95
   def inventory_progress(current,work_total,phase):
    pct=base+int(span*current/max(1,work_total))
    update_scan_progress(rid,pct,phase,current,work_total)
   result=scan_store_inventory(progress_callback=inventory_progress);total+=result["confirmed_products"];notes.append(result["message"])
  msg="; ".join(notes)
  final_status="partial" if retailer_failures else "completed"
  final_phase="Completed with retailer errors" if retailer_failures else "Completed"
  c=conn();c.execute("UPDATE poketrack_scan_runs SET finished_at=?,status=?,found=?,message=?,progress=100,phase=?,current=1,total=1 WHERE id=?",(now(),final_status,total,msg,final_phase,rid));c.commit();c.close()
  return {"status":final_status,"found":total,"message":msg}
 except Exception as e:
  log.exception("scan failed");c=conn();c.execute("UPDATE poketrack_scan_runs SET finished_at=?,status='error',found=?,message=?,phase='Failed' WHERE id=?",(now(),total,str(e)[:500],rid));c.commit();c.close()
  return {"status":"error","found":total,"message":str(e)},500
 finally:
  # Playwright's synchronous API is thread-affine. The scan runs in a
  # short-lived background thread, so never retain its browser/greenlet
  # globals for the next scan thread.
  try:
   _close_browser()
  except Exception as cleanup_error:
   log.warning("Browser cleanup after scan failed: %s",cleanup_error)
  SCAN_LOCK.release()
HTML="""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PokeTrack Radar</title>
<style>
:root{color-scheme:dark;--bg:#080d17;--surface:#101a2a;--surface2:#152238;--line:#253650;--muted:#93a6c0;--text:#edf4ff;--teal:#54d6c1;--gold:#f2c66d;--red:#ff8585;--green:#83e2a7}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 Inter,system-ui,-apple-system,sans-serif}
a{color:var(--teal);text-decoration:none}a:hover{text-decoration:underline}
.topbar{position:sticky;top:0;z-index:10;background:rgba(8,13,23,.94);backdrop-filter:blur(14px);border-bottom:1px solid var(--line)}
.topinner{max-width:1280px;margin:auto;padding:14px 22px;display:flex;align-items:center;justify-content:space-between;gap:16px}
.brand{display:flex;align-items:center;gap:10px;font-weight:850;font-size:18px;letter-spacing:-.4px}.brandmark{width:34px;height:34px;border-radius:11px;background:linear-gradient(145deg,#2d9c91,#174e68);display:grid;place-items:center;font-size:18px}
.brand small{display:block;color:var(--muted);font-size:10px;font-weight:600;letter-spacing:.8px;text-transform:uppercase}
.topmeta{display:flex;align-items:center;gap:10px;color:var(--muted);font-size:12px}.live-dot{width:7px;height:7px;border-radius:50%;background:var(--green);display:inline-block;box-shadow:0 0 10px #83e2a766}
.shell{max-width:1280px;margin:auto;padding:22px}
.nav{display:flex;gap:7px;overflow-x:auto;padding-bottom:15px;border-bottom:1px solid var(--line);margin-bottom:22px}
.nav button,.chip{border:1px solid transparent;background:transparent;color:var(--muted);border-radius:9px;padding:9px 13px;font:inherit;font-weight:650;white-space:nowrap;cursor:pointer}
.nav button.active{background:var(--surface2);border-color:#314966;color:var(--text)}
.nav button:hover,.chip:hover{color:var(--text);background:var(--surface2)}
.page{display:none}.page.active{display:block}
.heading{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;margin-bottom:18px}.eyebrow{color:var(--teal);font-size:10px;font-weight:800;letter-spacing:1.2px;text-transform:uppercase}
h1{font-size:27px;letter-spacing:-.8px;margin:3px 0 4px}h2{font-size:16px;margin:0 0 12px}h3{font-size:14px;margin:0}
.sub{color:var(--muted);font-size:12px}.actions{display:flex;gap:8px;flex-wrap:wrap}
button.primary{background:#177d73;color:#fff;border:1px solid #24968a;border-radius:9px;padding:10px 14px;font:inherit;font-weight:750;cursor:pointer}
button.secondary{background:var(--surface2);color:var(--text);border:1px solid var(--line);border-radius:9px;padding:9px 12px;font:inherit;font-weight:650;cursor:pointer}
button:disabled{opacity:.5;cursor:not-allowed}
.metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:11px;margin:18px 0}
.metric,.panel,.product-card,.store-card{background:var(--surface);border:1px solid var(--line);border-radius:13px}
.metric{padding:15px}.metric strong{display:block;font-size:25px;letter-spacing:-.7px}.metric span{color:var(--muted);font-size:11px}
.panel{padding:17px;margin-bottom:15px}.panelhead{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:12px}
.sectionlink{font-size:12px;font-weight:700}
.quickfilters{display:flex;gap:7px;flex-wrap:wrap;margin:10px 0 14px}.chip{border-color:var(--line);padding:7px 11px;font-size:12px}.chip.active{background:#174f4d;border-color:#287d75;color:#baf7e9}
.product-list{display:grid;gap:9px}.product-card{padding:13px;display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;align-items:center}
.product-title{font-weight:750;font-size:14px;line-height:1.35;margin-bottom:5px}.product-meta{color:var(--muted);font-size:11px;display:flex;flex-wrap:wrap;gap:5px 11px}
.product-right{text-align:right;min-width:112px}.price{font-weight:800;font-size:17px;margin-bottom:5px}.status{display:inline-flex;align-items:center;border:1px solid var(--line);border-radius:99px;padding:4px 8px;font-size:10px;font-weight:800;white-space:nowrap}
.status.stock{color:var(--green);border-color:#2e7753;background:#153527}.status.invite{color:var(--gold);border-color:#806333;background:#3a2d16}.status.raffle{color:#d6b5ff;border-color:#684b8b;background:#2d2040}.status.out{color:#ffaaaa;border-color:#754343;background:#3a2024}.status.unknown{color:#aabbd0}
.two-col{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(280px,.85fr);gap:15px}
.scan-row{display:flex;justify-content:space-between;gap:12px;padding:10px 0;border-top:1px solid var(--line);align-items:center}
.scan-row:first-child{border-top:0}.scan-retailer{font-weight:700}.scan-time{font-size:10px;color:var(--muted)}
.progress{height:7px;border-radius:10px;background:#24344a;overflow:hidden;margin-top:10px}.progress>div{height:100%;background:var(--teal);width:0;transition:width .25s}
.controls{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:13px}.controls input,.controls select{background:var(--surface2);color:var(--text);border:1px solid var(--line);border-radius:9px;padding:10px 11px;font:inherit;min-width:150px}.controls input{flex:1;min-width:200px}
.store-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.store-card{padding:14px}.store-top{display:flex;justify-content:space-between;gap:10px}.store-name{font-weight:750}.store-address{color:var(--muted);font-size:11px;margin:4px 0 10px}.store-stats{display:flex;gap:18px;flex-wrap:wrap}.store-stats strong{font-size:17px;display:block}.store-stats span{font-size:10px;color:var(--muted)}
.details{margin-top:10px;border-top:1px solid var(--line);padding-top:9px}.details summary{cursor:pointer;color:var(--teal);font-size:11px;font-weight:700}.detail-line{font-size:11px;color:var(--muted);padding:6px 0}
.empty{color:var(--muted);padding:22px;text-align:center;border:1px dashed var(--line);border-radius:10px}
.smallnote{color:var(--muted);font-size:10px}.hidden{display:none!important}
@media(max-width:760px){.shell{padding:15px}.topinner{padding:12px 15px}.metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.two-col{grid-template-columns:1fr}.store-grid{grid-template-columns:1fr}.heading{align-items:flex-start;flex-direction:column}.heading h1{font-size:24px}.product-card{grid-template-columns:minmax(0,1fr) auto;padding:11px}.product-right{min-width:90px}.metric{padding:12px}.metric strong{font-size:22px}.topmeta{font-size:10px}}
</style>
</head>
<body>
<header class="topbar"><div class="topinner"><div class="brand"><div class="brandmark">⚡</div><div>PokeTrack Radar<small>Pokémon inventory tracker</small></div></div><div class="topmeta"><span><i class="live-dot"></i> Scanner online</span><span>22601 · 80 mi</span></div></div></header>
<main class="shell">
<nav class="nav">
<button class="active" data-page="overview" onclick="showPage('overview',this)">Overview</button>
<button data-page="products" onclick="showPage('products',this)">Products <span id="productNavCount"></span></button>
<button data-page="stores" onclick="showPage('stores',this)">Stores <span id="storeNavCount"></span></button>
<button data-page="activity" onclick="showPage('activity',this)">Scan activity</button>
</nav>
<section id="overview" class="page active">
<div class="heading"><div><div class="eyebrow">Your collection radar</div><h1>Good finds start here.</h1><div class="sub">A live view of Pokémon TCG availability across your tracked retailers.</div></div><div class="actions"><button class="secondary" onclick="refreshData()">↻ Refresh</button><button class="primary" onclick="startScan('all')">Run full scan</button></div></div>
<div class="metrics">
<div class="metric"><strong id="mInStock">—</strong><span>Confirmed online in stock</span></div>
<div class="metric"><strong id="mInvite">—</strong><span>Invite-only / raffle</span></div>
<div class="metric"><strong id="mStores">—</strong><span>Physical stores tracked</span></div>
<div class="metric"><strong id="mProducts">—</strong><span>Verified product listings</span></div>
</div>
<div class="two-col">
<div>
<section class="panel"><div class="panelhead"><div><h2>Available now</h2><div class="sub">Verified retailer-owned listings reported in stock</div></div><a class="sectionlink" href="#" onclick="showPage('products');return false">View all →</a></div><div id="featuredProducts" class="product-list"><div class="empty">Loading products…</div></div></section>
<section class="panel"><div class="panelhead"><div><h2>Priority watch</h2><div class="sub">Invitation windows and purchase drawings</div></div></div><div id="priorityProducts" class="product-list"><div class="empty">Loading priority items…</div></div></section>
</div>
<div>
<section class="panel"><div class="panelhead"><div><h2>Scan health</h2><div class="sub">Latest result by retailer</div></div><a class="sectionlink" href="#" onclick="showPage('activity');return false">Details →</a></div><div id="scanHealth"><div class="empty">No scan results yet</div></div></section>
<section class="panel"><h2>Quick actions</h2><div class="actions" style="display:grid;grid-template-columns:1fr 1fr"><button class="secondary" onclick="startScan('bestbuy')">Best Buy SKU scan</button><button class="secondary" onclick="startScan('stores')">Refresh stores</button><button class="secondary" onclick="startScan('inventory')">Branch stock scan</button><button class="secondary" onclick="refreshData()">Refresh dashboard</button></div><div id="scanMessage" class="sub" style="margin-top:12px">Ready when you are.</div><div class="progress"><div id="progressFill"></div></div><div class="sub" id="progressLabel" style="margin-top:7px">No scan running</div></section>
</div>
</div>
<div class="smallnote">Online availability is retailer-reported. Branch stock is shown separately and only when branch-specific evidence exists. Blocked or unverified results remain unknown.</div>
</section>
<section id="products" class="page">
<div class="heading"><div><div class="eyebrow">Your watchlist</div><h1>Tracked products</h1><div class="sub">Compare availability, price, seller and purchase path at a glance.</div></div><button class="primary" onclick="startScan('products')">Scan products</button></div>
<div class="panel">
<div class="controls"><input id="productSearch" placeholder="Search product, SKU or retailer…" oninput="renderProducts()"><select id="productRetailer" onchange="renderProducts()"><option value="">All retailers</option></select><select id="productSort" onchange="renderProducts()"><option value="priority">Priority first</option><option value="stock">In stock first</option><option value="price">Lowest price</option></select></div>
<div class="quickfilters"><button class="chip active" data-filter="all" onclick="setProductFilter('all',this)">All products</button><button class="chip" data-filter="in_stock" onclick="setProductFilter('in_stock',this)">In stock</button><button class="chip" data-filter="invite_required" onclick="setProductFilter('invite_required',this)">Invite required</button><button class="chip" data-filter="raffle" onclick="setProductFilter('raffle',this)">Raffle / drawing</button><button class="chip" data-filter="out_of_stock" onclick="setProductFilter('out_of_stock',this)">Sold out</button><button class="chip" data-filter="unknown" onclick="setProductFilter('unknown',this)">Unknown</button></div>
<div id="productResults" class="product-list"><div class="empty">Loading products…</div></div>
</div></section>
<section id="stores" class="page">
<div class="heading"><div><div class="eyebrow">Local inventory</div><h1>Stores near you</h1><div class="sub">Retailer branches within 80 miles of ZIP 22601, with branch stock separated from online availability.</div></div><button class="primary" onclick="startScan('inventory')">Check branch stock</button></div>
<div class="panel"><div class="controls"><input id="storeSearch" placeholder="Search store, city or address…" oninput="renderStores()"><select id="storeRetailer" onchange="renderStores()"><option value="">All retailers</option></select><select id="storeSort" onchange="renderStores()"><option value="distance">Nearest first</option><option value="branch">Most branch stock</option><option value="online">Most online stock</option></select></div><div id="storeResults" class="store-grid"><div class="empty">Loading stores…</div></div></div>
</section>
<section id="activity" class="page">
<div class="heading"><div><div class="eyebrow">System status</div><h1>Scan activity</h1><div class="sub">Retailer scan results, recent scan history and progress.</div></div><button class="secondary" onclick="refreshData()">↻ Refresh status</button></div>
<div class="panel"><h2>Retailer status</h2><div id="allScanHealth"><div class="empty">No scan results yet</div></div></div>
<div class="panel"><h2>Recent scans</h2><div id="historyResults"><div class="empty">Loading scan history…</div></div></div>
<div class="panel"><h2>Scan controls</h2><div class="actions"><button class="primary" onclick="startScan('all')">Full scan</button><button class="secondary" onclick="startScan('products')">Product scan</button><button class="secondary" onclick="startScan('bestbuy')">Best Buy SKU scan</button><button class="secondary" onclick="startScan('stores')">Store directory</button><button class="secondary" onclick="startScan('inventory')">Branch inventory</button></div><div id="activityMessage" class="sub" style="margin-top:12px">Ready.</div></div>
</section>
</main>
<script>
let stores=[],products=[],history=[],inventory=[],retailerStatuses=[],productFilter='all',lastSummary={};
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function showPage(name,btn){document.querySelectorAll('.page').forEach(x=>x.classList.remove('active'));document.getElementById(name).classList.add('active');document.querySelectorAll('.nav button').forEach(x=>x.classList.remove('active'));if(btn)btn.classList.add('active');if(name==='products')renderProducts();if(name==='stores')renderStores()}
function statusLabel(p){if(p.purchase_mode==='invite_required'||p.availability==='invite_required')return ['Invite required','invite'];if(p.purchase_mode==='raffle'||p.availability==='raffle')return ['Raffle / drawing','raffle'];if(p.availability==='in_stock')return ['In stock','stock'];if(p.availability==='out_of_stock')return ['Sold out','out'];return ['Unknown','unknown']}
function productCard(p){let [label,cls]=statusLabel(p);return '<article class="product-card"><div><div class="product-title"><a href="'+esc(p.url||'#')+'" target="_blank" rel="noopener">'+esc(p.title||'Untitled product')+'</a></div><div class="product-meta"><span>'+esc(p.retailer||'Retailer unknown')+'</span><span>'+esc(p.seller_name||'Seller not listed')+'</span><span>SKU '+esc(p.sku||'—')+'</span>'+(p.watch_sku?'<span>Watch SKU '+esc(p.watch_sku)+'</span>':'')+'</div>'+(p.purchase_detail?'<div class="sub" style="margin-top:5px">'+esc(p.purchase_detail)+'</div>':'')+'<div class="smallnote" style="margin-top:5px">Checked '+esc(p.stock_checked_at||p.last_checked||p.last_seen||'unknown')+'</div></div><div class="product-right"><div class="price">'+esc(p.price||'—')+'</div><span class="status '+cls+'">'+label+'</span></div></article>'}
function setProductFilter(v,btn){productFilter=v;document.querySelectorAll('.quickfilters .chip').forEach(x=>x.classList.remove('active'));if(btn)btn.classList.add('active');renderProducts()}
function renderProducts(){let q=(document.getElementById('productSearch')?.value||'').toLowerCase(),r=document.getElementById('productRetailer')?.value||'',sort=document.getElementById('productSort')?.value||'priority';let rows=products.filter(p=>(productFilter==='all'||p.availability===productFilter||p.purchase_mode===productFilter)&&(!r||p.retailer===r)&&JSON.stringify([p.title,p.sku,p.watch_sku,p.retailer,p.seller_name]).toLowerCase().includes(q));if(sort==='stock')rows.sort((a,b)=>(b.availability==='in_stock')-(a.availability==='in_stock')||Number(b.priority||0)-Number(a.priority||0));else if(sort==='price')rows.sort((a,b)=>priceNum(a.price)-priceNum(b.price));document.getElementById('productResults').innerHTML=rows.length?rows.map(productCard).join(''):'<div class="empty">No matching products. Try a different filter or run a product scan.</div>'}
function priceNum(v){let n=parseFloat(String(v||'').replace(/[^0-9.]/g,''));return Number.isFinite(n)?n:999999}
function renderStores(){let q=(document.getElementById('storeSearch')?.value||'').toLowerCase(),r=document.getElementById('storeRetailer')?.value||'',sort=document.getElementById('storeSort')?.value||'distance';let rows=stores.filter(s=>(!r||s.retailer===r)&&JSON.stringify([s.name,s.retailer,s.address,s.city]).toLowerCase().includes(q));rows.sort((a,b)=>sort==='branch'?Number(b.in_stock_products||0)-Number(a.in_stock_products||0):sort==='online'?Number(b.online_in_stock_products||0)-Number(a.online_in_stock_products||0):Number(a.distance||0)-Number(b.distance||0));document.getElementById('storeResults').innerHTML=rows.length?rows.map(storeCard).join(''):'<div class="empty">No stores match this search.</div>'}
function storeCard(s){let checked=['checked','partial'].includes(s.inventory_check_status);let branchCount=checked?Number(s.in_stock_products||0):'—';let offers=products.filter(p=>p.retailer===s.retailer&&p.availability==='in_stock');let branchRows=inventory.filter(i=>String(i.store_id)===String(s.id));return '<article class="store-card"><div class="store-top"><div><div class="store-name">'+esc(s.name||s.retailer)+'</div><div class="store-address">'+esc(s.retailer)+' · '+esc(s.address||s.city||'Address unavailable')+'<br>'+Number(s.distance||0).toFixed(1)+' mi from 22601</div></div><span class="status '+(checked?'stock':'unknown')+'">'+(checked?'Checked':'Not verified')+'</span></div><div class="store-stats"><div><strong>'+branchCount+'</strong><span>Branch items in stock</span></div><div><strong>'+Number(s.online_in_stock_products||0)+'</strong><span>Retailer online in stock</span></div><div><strong>'+Number(s.online_listings||0)+'</strong><span>Verified listings</span></div></div><div class="details"><details><summary>Branch check details</summary>'+(branchRows.length?branchRows.map(i=>'<div class="detail-line">'+esc(i.product_title)+' · '+esc(i.status)+' · '+esc(i.quantity_label||'')+'</div>').join(''):'<div class="detail-line">No confirmed branch-specific results. Unknown does not mean out of stock.</div>')+'</details><details><summary>Online in-stock products ('+offers.length+')</summary>'+(offers.length?offers.map(p=>'<div class="detail-line"><a href="'+esc(p.url)+'" target="_blank">'+esc(p.title)+'</a> · '+esc(p.price||'price unavailable')+'</div>').join(''):'<div class="detail-line">No verified online in-stock listings currently recorded.</div>')+'</details></div></article>'}
function renderHealth(target){let el=document.getElementById(target);if(!retailerStatuses.length){el.innerHTML='<div class="empty">No retailer scan results recorded yet.</div>';return}el.innerHTML=retailerStatuses.map(x=>'<div class="scan-row"><div><div class="scan-retailer">'+esc(x.retailer)+'</div><div class="scan-time">'+esc(x.checked_at?new Date(x.checked_at).toLocaleString():'Not checked')+'</div></div><div style="text-align:right"><span class="status '+(x.status==='successful'?'stock':x.status==='unsuccessful'?'out':'unknown')+'">'+esc(x.status||'unknown')+'</span><div class="scan-time">'+Number(x.product_count||0)+' verified listings</div></div></div>').join('')}
function renderHistory(){let el=document.getElementById('historyResults');el.innerHTML=history.length?history.slice(0,30).map(x=>'<div class="scan-row"><div><div class="scan-retailer">'+esc(x.kind||'Scan')+' · '+esc(x.status||'unknown')+'</div><div class="scan-time">'+esc(x.message||'')+'</div></div><div class="scan-time">'+esc(x.started_at||'')+'</div></div>').join(''):'<div class="empty">No scan history yet.</div>'}
function renderProgress(){let run=history.find(x=>x.status==='running')||history[0],active=run&&run.status==='running',pct=run?Math.max(0,Math.min(100,Number(run.progress||0))):0;document.getElementById('progressFill').style.width=pct+'%';document.getElementById('progressLabel').textContent=run?(run.phase||run.status)+(active?' · '+pct+'%':''):'No scan running'}
async function refreshData(){try{let paths=['/api/stores','/api/products','/api/history','/api/summary','/api/inventory','/api/retailer-scan-status'];let data=await Promise.all(paths.map(p=>fetch(p,{cache:'no-store'}).then(r=>{if(!r.ok)throw Error(p+' returned '+r.status);return r.json()})));stores=data[0].stores||[];products=data[1].products||[];history=data[2].runs||[];lastSummary=data[3]||{};inventory=data[4].inventory||[];retailerStatuses=data[5].retailers||[];document.getElementById('mInStock').textContent=products.filter(p=>p.availability==='in_stock').length;document.getElementById('mInvite').textContent=products.filter(p=>['invite_required','raffle'].includes(p.purchase_mode)||['invite_required','raffle'].includes(p.availability)).length;document.getElementById('mStores').textContent=stores.length;document.getElementById('mProducts').textContent=products.length;document.getElementById('productNavCount').textContent=products.length?'('+products.length+')':'';document.getElementById('storeNavCount').textContent=stores.length?'('+stores.length+')':'';let retailers=[...new Set([...products,...stores].map(x=>x.retailer).filter(Boolean))].sort();['productRetailer','storeRetailer'].forEach(id=>{let e=document.getElementById(id),v=e.value;e.innerHTML='<option value="">All retailers</option>'+retailers.map(r=>'<option value="'+esc(r)+'">'+esc(r)+'</option>').join('');e.value=v});let available=products.filter(p=>p.availability==='in_stock').slice(0,7);document.getElementById('featuredProducts').innerHTML=available.length?available.map(productCard).join(''):'<div class="empty">No verified online in-stock listings right now.</div>';let priority=products.filter(p=>['invite_required','raffle'].includes(p.purchase_mode)||['invite_required','raffle'].includes(p.availability)).slice(0,6);document.getElementById('priorityProducts').innerHTML=priority.length?priority.map(productCard).join(''):'<div class="empty">No invitation or raffle listings currently flagged.</div>';renderHealth('scanHealth');renderHealth('allScanHealth');renderHistory();renderProgress();renderProducts();renderStores()}catch(e){document.getElementById('featuredProducts').innerHTML='<div class="empty">Dashboard data could not be loaded: '+esc(e.message)+'</div>'}}
async function startScan(kind){let msg='Starting '+kind+' scan…';['scanMessage','activityMessage'].forEach(id=>{let e=document.getElementById(id);if(e)e.textContent=msg});try{let r=await fetch('/api/scan?kind='+encodeURIComponent(kind),{method:'POST'}),d=await r.json();let result=d.message||d.error||'Scan started';['scanMessage','activityMessage'].forEach(id=>{let e=document.getElementById(id);if(e)e.textContent=result});if(!r.ok)return;let tries=0,timer=setInterval(async()=>{tries++;await refreshData();let running=history.some(x=>x.status==='running');if(!running||tries>=180){clearInterval(timer);let done=running?'Scan is still running.':'Scan finished; results refreshed.';['scanMessage','activityMessage'].forEach(id=>{let e=document.getElementById(id);if(e)e.textContent=done})}},5000)}catch(e){['scanMessage','activityMessage'].forEach(id=>{let el=document.getElementById(id);if(el)el.textContent='Scan error: '+e.message})}}
refreshData();setInterval(refreshData,60000);
</script>
</body></html>"""
@app.get("/")
def index(): return render_template_string(HTML)
@app.get("/health")
def health():
 try: c=conn();c.execute("SELECT 1");c.close();return jsonify(ok=True,service="PokeTrack")
 except Exception as e:return jsonify(ok=False,error=str(e)),500
@app.get("/api/stores")
def api_stores():
 c=conn();rows=[dict(x) for x in c.execute("""SELECT s.*,COALESCE(SUM(CASE WHEN i.status='in_stock' THEN 1 ELSE 0 END),0) AS in_stock_products,COUNT(i.product_url) AS branch_product_results,(SELECT COUNT(*) FROM products p WHERE p.retailer=s.retailer AND p.seller_verified=1 AND p.availability='in_stock') AS online_in_stock_products,(SELECT COUNT(*) FROM products p WHERE p.retailer=s.retailer AND p.seller_verified=1) AS online_listings,MAX(i.checked_at) AS inventory_checked_at,MAX(k.status) AS inventory_check_status,MAX(k.checked_at) AS inventory_check_time FROM stores s LEFT JOIN store_inventory i ON i.store_id=s.id LEFT JOIN store_inventory_checks k ON k.store_id=s.id GROUP BY s.id ORDER BY s.distance,s.retailer""")];c.close();return jsonify(stores=rows)
@app.get("/api/retailer-scan-status")
def api_retailer_scan_status():
 c=conn();rows=[dict(x) for x in c.execute("SELECT retailer,status,checked_at,product_count,detail FROM retailer_scan_status ORDER BY retailer")];c.close();return jsonify(retailers=rows)

@app.get("/api/inventory")
def api_inventory():
 c=conn();rows=[dict(x) for x in c.execute("""SELECT i.*,s.name AS store_name,s.retailer,s.address,s.city,s.state FROM store_inventory i JOIN stores s ON s.id=i.store_id ORDER BY s.distance,s.retailer,s.name,i.product_title""")];c.close();return jsonify(inventory=rows)
@app.get("/api/products")
def api_products():
 c=conn();rows=[dict(x) for x in c.execute("SELECT * FROM products WHERE seller_verified=1 ORDER BY priority DESC,popularity_score DESC,last_seen DESC LIMIT 2000")];c.close();return jsonify(products=rows)
@app.get("/api/history")
def api_history():
 c=conn();rows=[dict(x) for x in c.execute("SELECT * FROM poketrack_scan_runs ORDER BY id DESC LIMIT 100")];c.close();return jsonify(runs=rows)
@app.get("/api/summary")
def summary():
 c=conn();last=c.execute("SELECT finished_at FROM poketrack_scan_runs WHERE status='completed' ORDER BY id DESC LIMIT 1").fetchone();c.close();return jsonify(last_scan=last[0] if last else None,zip=ZIP,radius=RADIUS)
@app.post("/api/scan")
def api_scan():
 kind=request.args.get("kind","all")
 if kind not in ("all","stores","products","inventory","bestbuy"):return jsonify(error="Invalid scan kind"),400
 if not SCAN_LOCK.acquire(blocking=False):
  return jsonify({"status":"busy","message":"A scan is already running. Please wait for it to finish."}),409
 SCAN_LOCK.release()
 worker=threading.Thread(target=run_scan,args=(kind,),daemon=True)
 worker.start()
 return jsonify({"status":"started","message":"Scan started in the background. The dashboard will remain available while it runs."}),202
if __name__=="__main__": app.run(host="0.0.0.0",port=int(os.getenv("PORT","8080")))
