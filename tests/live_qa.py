"""Isolated live QA: exercise public retailer catalogs and store geocoding without Railway."""
import os
import tempfile
from pathlib import Path

fd, db_path = tempfile.mkstemp(prefix="poketrack-live-qa-", suffix=".db")
os.close(fd)
os.environ["DB_PATH"] = db_path
os.environ["START_ZIP"] = "22601"
os.environ["RADIUS_MILES"] = "80"

import app as radar  # noqa: E402


def main():
    print("=== LIVE STORE DIRECTORY DISCOVERY ===", flush=True)
    stores_found = radar.discover_stores()
    db = radar.conn()
    store_rows = db.execute("SELECT retailer, name, distance, postcode FROM stores ORDER BY distance").fetchall()
    db.close()
    outside = [dict(x) for x in store_rows if float(x["distance"]) > 80]
    invalid = [dict(x) for x in store_rows if x["retailer"] not in radar.RETAILERS]
    print(f"Store rows added this run: {stores_found}; rows in DB: {len(store_rows)}", flush=True)
    print(f"Out-of-radius rows: {len(outside)}; invalid retailer rows: {len(invalid)}", flush=True)
    if outside or invalid:
        raise AssertionError(f"Store directory validation failed: outside={outside[:3]}, invalid={invalid[:3]}")

    print("=== LIVE PRODUCT SCAN: ALL RETAILERS ===", flush=True)
    result = radar.run_scan("products")
    if isinstance(result, tuple):
        result = result[0]
    print(f"Overall scan: {result}", flush=True)
    db = radar.conn()
    statuses = db.execute(
        "SELECT retailer, status, product_count, detail FROM retailer_scan_status ORDER BY retailer"
    ).fetchall()
    products = db.execute(
        "SELECT retailer, title, availability, seller_verified, seller_name FROM products ORDER BY retailer"
    ).fetchall()
    db.close()
    print("=== PER-RETAILER RESULTS ===", flush=True)
    for row in statuses:
        print(f"{row['retailer']}: {row['status']} | {row['product_count']} listings | {row['detail'][:220]}", flush=True)
    print(f"Total saved product offers: {len(products)}", flush=True)
    for row in products[:60]:
        print(f"PRODUCT | {row['retailer']} | {row['availability']} | verified={row['seller_verified']} | seller={row['seller_name']} | {row['title'][:130]}", flush=True)
    if len(statuses) != len(radar.RETAILERS):
        raise AssertionError(f"Expected status rows for {len(radar.RETAILERS)} retailers, got {len(statuses)}")

    print("=== BRANCH STOCK CLASSIFIER CHECKS ===", flush=True)
    assert radar.branch_stock_status("Only 3 left in stock")[:2] == ("in_stock", 3)
    assert radar.branch_stock_status("Sold out")[:2] == ("out_of_stock", None)
    assert radar.branch_stock_status("Shipping available")[:2] == ("unknown", None)
    assert radar.inventory_status_from_product_page("Available for pickup at this store")[:2] == ("in_stock", None)
    assert radar.inventory_status_from_product_page("Not available at this store")[:2] == ("out_of_stock", None)
    assert radar.inventory_status_from_product_page("Add to cart for delivery")[:2] == ("unknown", None)
    assert radar.branch_matches_page(
        {"postcode": "22601", "city": "Winchester", "name": "Example Store", "address": "123 Main St"},
        "Pickup available in Winchester VA 22601"
    )
    assert not radar.branch_matches_page(
        {"postcode": "22601", "city": "Winchester", "name": "Example Store", "address": "123 Main St"},
        "Pickup available in Fairfax VA 22030"
    )
    print("Branch stock status and exact-branch matching: PASS", flush=True)

    print("=== HTTP DASHBOARD/API SMOKE ===", flush=True)
    client = radar.app.test_client()
    for path in ("/", "/health", "/api/stores", "/api/products", "/api/history",
                 "/api/summary", "/api/inventory", "/api/retailer-scan-status"):
        response = client.get(path)
        print(f"{path}: HTTP {response.status_code}", flush=True)
        if response.status_code != 200:
            raise AssertionError(f"{path} returned HTTP {response.status_code}")
    print("LIVE QA COMPLETED. Retailer access failures are reported above, not misrepresented as zero stock.", flush=True)


if __name__ == "__main__":
    try:
        main()
    finally:
        try:
            os.unlink(db_path)
        except OSError:
            pass
