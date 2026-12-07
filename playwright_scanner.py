"""Retailer homepage -> five-second warm-up -> on-site Pokémon search -> product-page evidence.

This module deliberately does not bypass CAPTCHAs, access controls, or rate limits.
It uses normal browser navigation and retailer search interfaces. A retailer that
blocks automation is reported as blocked; no proxy rotation or stealth plugins.
"""
import json
import logging
import re
import time
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

log = logging.getLogger("poketrack.playwright")

RETAILERS = {
    "Target": {"home": "https://www.target.com/", "domains": ["target.com"]},
    "Walmart": {"home": "https://www.walmart.com/", "domains": ["walmart.com"]},
    "Best Buy": {"home": "https://www.bestbuy.com/", "domains": ["bestbuy.com"]},
    "Amazon": {"home": "https://www.amazon.com/", "domains": ["amazon.com"]},
    "Barnes & Noble": {"home": "https://www.barnesandnoble.com/", "domains": ["barnesandnoble.com"]},
    "Costco": {"home": "https://www.costco.com/", "domains": ["costco.com"]},
    "Sam's Club": {"home": "https://www.samsclub.com/", "domains": ["samsclub.com"]},
    "Walgreens": {"home": "https://www.walgreens.com/", "domains": ["walgreens.com"]},
    "Dollar General": {"home": "https://www.dollargeneral.com/", "domains": ["dollargeneral.com"]},
    "Hobby Lobby": {"home": "https://www.hobbylobby.com/", "domains": ["hobbylobby.com"]},
    "Books-A-Million": {"home": "https://www.booksamillion.com/", "domains": ["booksamillion.com"]},
    "Gabe's": {"home": "https://www.gabesstores.com/", "domains": ["gabesstores.com"]},
}

DEFAULT_SEARCHES = [
    "Pokemon Trading Card Game",
    "Pokemon Delta Reign",
    "Pokemon 30th Anniversary",
    "Pokemon Elite Trainer Box",
    "Pokemon Booster Bundle",
    "Pokemon Booster Box",
]
SEARCH_SELECTORS = [
    'input[type="search"]', 'input[name="q"]', 'input[name="search"]',
    'input[placeholder*="Search" i]', 'input[aria-label*="Search" i]',
    'input[id*="search" i]',
]
ADD_TO_CART = re.compile(r"add\s+to\s+(cart|bag)", re.I)
BLOCK_TEXT = re.compile(
    r"verify you are human|captcha|access denied|unusual traffic|robot check|too many requests",
    re.I,
)
IN_STOCK = {"https://schema.org/instock", "http://schema.org/instock", "instock"}
OUT_STOCK = {
    "https://schema.org/outofstock", "http://schema.org/outofstock",
    "outofstock", "soldout", "https://schema.org/soldout",
}


def _same_retailer(url, domains):
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def _blocked(page):
    try:
        body = page.locator("body").inner_text(timeout=2500)
    except Exception:
        return False
    return bool(BLOCK_TEXT.search(body[:12000]))


def _jsonld_availability(value, found):
    if isinstance(value, dict):
        for key, child in value.items():
            if key.lower() == "availability" and isinstance(child, str):
                normalized = child.strip().lower()
                if normalized in IN_STOCK:
                    found.add("schema_in_stock")
                elif normalized in OUT_STOCK:
                    found.add("schema_out_of_stock")
            else:
                _jsonld_availability(child, found)
    elif isinstance(value, list):
        for child in value:
            _jsonld_availability(child, found)


def inspect_product(page, url):
    evidence = set()
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(1800)
        if response and response.status in (403, 429):
            return {"url": url, "status": "blocked", "evidence": ["http_" + str(response.status)]}
        if _blocked(page):
            return {"url": url, "status": "blocked", "evidence": ["anti_bot_or_access_interstitial"]}

        title = page.title()
        buttons = page.locator("button, [role=button], input[type=submit]")
        for i in range(min(buttons.count(), 100)):
            button = buttons.nth(i)
            try:
                if not button.is_visible(timeout=500) or not ADD_TO_CART.search(
                    (button.inner_text(timeout=500) or button.get_attribute("value") or "").strip()
                ):
                    continue
                if button.is_enabled():
                    evidence.add("enabled_add_to_cart")
                else:
                    evidence.add("disabled_add_to_cart")
            except Exception:
                continue

        scripts = page.locator('script[type="application/ld+json"]')
        for i in range(min(scripts.count(), 100)):
            try:
                raw = scripts.nth(i).inner_text(timeout=500)
                _jsonld_availability(json.loads(raw), evidence)
            except (ValueError, TypeError, PlaywrightTimeoutError):
                continue

        microdata = page.locator('[itemprop="availability"]')
        for i in range(min(microdata.count(), 30)):
            try:
                node = microdata.nth(i)
                value = (node.get_attribute("href") or node.get_attribute("content") or node.inner_text()).strip().lower()
                if value in IN_STOCK:
                    evidence.add("microdata_in_stock")
                elif value in OUT_STOCK:
                    evidence.add("microdata_out_of_stock")
            except Exception:
                continue

        if "schema_in_stock" in evidence or "microdata_in_stock" in evidence:
            status = "availability_candidate"
        elif "enabled_add_to_cart" in evidence:
            status = "availability_candidate"
        elif "schema_out_of_stock" in evidence or "microdata_out_of_stock" in evidence:
            status = "out_of_stock_signal"
        elif "disabled_add_to_cart" in evidence:
            status = "out_of_stock_signal"
        else:
            status = "unknown"
        return {"url": page.url, "title": title, "status": status, "evidence": sorted(evidence)}
    except PlaywrightTimeoutError:
        return {"url": url, "status": "unknown", "evidence": ["page_timeout"]}
    except Exception as exc:
        return {"url": url, "status": "error", "evidence": [type(exc).__name__]}


def scan_retailer(retailer, searches=None, homepage_wait_ms=5000, max_products_per_search=8):
    if retailer not in RETAILERS:
        raise ValueError("Unsupported retailer: " + retailer)
    config = RETAILERS[retailer]
    searches = searches or DEFAULT_SEARCHES
    output = {
        "retailer": retailer, "homepage": config["home"], "homepage_wait_ms": homepage_wait_ms,
        "status": "completed", "discovered": 0, "products": [], "message": None,
    }
    seen = set()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale="en-US", timezone_id="America/New_York",
            viewport={"width": 1365, "height": 900},
        )
        page = context.new_page()
        try:
            response = page.goto(config["home"], wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(homepage_wait_ms)  # requested 5-second homepage warm-up
            if response and response.status in (403, 429):
                output.update(status="blocked", message="Homepage returned HTTP " + str(response.status))
                return output
            if _blocked(page):
                output.update(status="blocked", message="Retailer presented an anti-bot/access interstitial")
                return output

            for term in searches:
                search_box = None
                for selector in SEARCH_SELECTORS:
                    candidate = page.locator(selector).first
                    try:
                        if candidate.is_visible(timeout=700):
                            search_box = candidate
                            break
                    except Exception:
                        continue
                if search_box is None:
                    output["message"] = "No usable on-site search field was found; retailer-specific selector is needed."
                    output["status"] = "partial"
                    break
                try:
                    search_box.fill(term, timeout=5000)
                    search_box.press("Enter", timeout=5000)
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=12000)
                    except PlaywrightTimeoutError:
                        pass
                    page.wait_for_timeout(1200)
                except Exception as exc:
                    output["message"] = "On-site search failed: " + type(exc).__name__
                    output["status"] = "partial"
                    break

                if _blocked(page):
                    output.update(status="blocked", message="Retailer blocked the search session")
                    break

                links = page.locator("a[href]")
                found_urls = []
                for i in range(min(links.count(), 500)):
                    link = links.nth(i)
                    try:
                        href = link.get_attribute("href")
                        text = (link.inner_text(timeout=250) or "").strip()
                        if not href:
                            continue
                        absolute = page.url if href.startswith("#") else page.evaluate(
                            "(href) => new URL(href, location.href).href", href
                        )
                        if absolute in seen or not _same_retailer(absolute, config["domains"]):
                            continue
                        if not re.search(r"pokemon|pokémon|trading card|tcg", text, re.I):
                            continue
                        if any(x in absolute.lower() for x in ("/search", "/category", "/browse", "/c/")):
                            continue
                        seen.add(absolute)
                        found_urls.append(absolute)
                        if len(found_urls) >= max_products_per_search:
                            break
                    except Exception:
                        continue

                for product_url in found_urls:
                    result = inspect_product(page, product_url)
                    # DOM/JSON-LD signals are candidates only, never verified stock.
                    result["availability"] = "unknown"
                    result["verification"] = "unverified_page_signal"
                    result["search_term"] = term
                    output["products"].append(result)
                    page.goto(config["home"], wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(900)
                    # Re-establish the search page for the next product/term.
                    try:
                        box = None
                        for selector in SEARCH_SELECTORS:
                            candidate = page.locator(selector).first
                            if candidate.is_visible(timeout=400):
                                box = candidate
                                break
                        if box:
                            box.fill(term, timeout=3000)
                            box.press("Enter", timeout=3000)
                            page.wait_for_timeout(900)
                    except Exception:
                        pass
            output["discovered"] = len(output["products"])
        finally:
            context.close()
            browser.close()
    return output
