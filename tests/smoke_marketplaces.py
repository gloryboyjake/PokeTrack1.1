import os
import sys
import time
from pathlib import Path
from bs4 import BeautifulSoup
from urllib.parse import urljoin

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DB_PATH", "/tmp/poketrack-marketplace-smoke.db")
os.environ.setdefault("START_ZIP", "22601")
os.environ.setdefault("RADIUS_MILES", "80")

import app as radar


def main():
    for source in radar.MARKETPLACES:
        url = radar.direct_catalog_url(source)
        try:
            response = radar.retailer_get(url, headers=radar.HEADERS, timeout=15)
            soup = BeautifulSoup(response.text or "", "html.parser")
            product_links = set()
            for anchor in soup.select("a[href]"):
                title = anchor.get_text(" ", strip=True)
                candidate = urljoin(url, anchor.get("href", ""))
                if (title and radar.is_pokemon_tcg_title(title)
                        and radar.retailer_domain_match(candidate, radar.MARKETPLACES[source][0])
                        and radar.retailer_product_url_is_valid(source, candidate)):
                    product_links.add(candidate)
            page_title = soup.title.get_text(" ", strip=True) if soup.title else "(no title)"
            fallback_links = set()
            if not response.ok or not product_links:
                rendered = radar.jina_read_url(url, timeout=15)
                if rendered and rendered.ok:
                    import re
                    for match in re.finditer(r'\[([^\]\n]{3,250})\]\((https?://[^)\s]+)\)', rendered.text or ""):
                        title = match.group(1).strip()
                        candidate = match.group(2).rstrip(".,")
                        if (radar.is_pokemon_tcg_title(title)
                                and radar.retailer_domain_match(candidate, radar.MARKETPLACES[source][0])
                                and radar.retailer_product_url_is_valid(source, candidate)):
                            fallback_links.add(candidate)
            outcome = "reachable" if response.ok else "blocked/error response"
            print(f"{source}: HTTP {response.status_code} | {outcome} | "
                  f"{len(response.text or '')} chars | {len(product_links)} direct / "
                  f"{len(fallback_links)} rendered-fallback product links | title={page_title[:100]}")
            if source in ("Whatnot", "TCGplayer") and (product_links or fallback_links):
                radar.RESTOCKR_TERMS_CACHE = []
                radar.RESTOCKR_TERMS_CACHE_AT = time.time()
                try:
                    scanned = radar.search_products(source)
                    stock_counts = {
                        "in_stock": sum(x.get("availability") == "in_stock" for x in scanned),
                        "out_of_stock": sum(x.get("availability") == "out_of_stock" for x in scanned),
                        "unknown": sum(x.get("availability") == "unknown" for x in scanned),
                    }
                    print(f"{source} live product-page scan: {len(scanned)} listings saved | {stock_counts}")
                except Exception as exc:
                    print(f"{source} live product-page scan unavailable: {type(exc).__name__}: {str(exc)[:180]}")
        except Exception as exc:
            print(f"{source}: request failed | {type(exc).__name__}: {str(exc)[:180]}")


if __name__ == "__main__":
    main()
