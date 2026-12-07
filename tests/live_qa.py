"""Live public-site QA against an isolated SQLite database."""
import os
import tempfile
import sys
from pathlib import Path

fd, db_path = tempfile.mkstemp(prefix="poketrack-live-qa-", suffix=".db")
os.close(fd)
os.environ["DB_PATH"] = db_path
os.environ["START_ZIP"] = "22601"
os.environ["RADIUS_MILES"] = "80"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as radar


def main():
    print("=== LIVE STORE DIRECTORY DISCOVERY ===", flush=True)
    added = radar.discover_stores()
    db = radar.conn()
    stores = db.execute("SELECT retailer,name,distance,postcode FROM stores ORDER BY distance").fetchall()
    db.close()
    outside = [dict(x) for x in stores if float(x["distance"]) > 80]
    invalid = [dict(x) for x in stores if x["retailer"] not in radar.RETAILERS]
    print(f"Added {added}; retained {len(stores)} branches; outside radius {len(outside)}; invalid retailers {len(invalid)}", flush=True)
    if outside or invalid:
        raise AssertionError("Store directory radius/retailer validation failed")

    print("=== LIVE PRODUCT SCAN: ALL TEN RETAILERS ===", flush=True)
    result = radar.run_scan("products")
    if isinstance(result, tuple):
        result = result[0]
    print(f"Overall result: {result}", flush=True)
    db = radar.conn()
    statuses = db.execute("SELECT retailer,status,product_count,detail FROM retailer_scan_status ORDER BY retailer").fetchall()
    products = db.execute("SELECT retailer,title,availability,seller_verified,seller_name FROM products ORDER BY retailer").fetchall()
    db.close()
    for row in statuses:
        print(f"RETAILER | {row['retailer']} | {row['status']} | {row['product_count']} listings | {row['detail'][:220]}", flush=True)
    print(f"Saved product offers: {len(products)}", flush=True)
    for row in products[:60]:
        print(f"PRODUCT | {row['retailer']} | {row['availability']} | verified={row['seller_verified']} | seller={row['seller_name']} | {row['title'][:120]}", flush=True)
    if len(statuses) != len(radar.RETAILERS):
        raise AssertionError(f"Expected {len(radar.RETAILERS)} retailer statuses, got {len(statuses)}")

    print("=== ONE-BRANCH LIVE TARGET INVENTORY SMOKE ===", flush=True)
    db = radar.conn()
    target_store = db.execute("SELECT * FROM stores WHERE retailer='Target' ORDER BY distance LIMIT 1").fetchone()
    target_product = db.execute("SELECT * FROM products WHERE retailer='Target' ORDER BY popularity_score DESC LIMIT 1").fetchone()
    if target_store and target_product:
        db.execute("DELETE FROM stores WHERE id<>?", (target_store["id"],))
        db.execute("DELETE FROM products WHERE url<>?", (target_product["url"],))
        # Disposable QA fixture: mark this candidate eligible only to exercise the branch browser path.
        db.execute("UPDATE products SET seller_verified=1 WHERE url=?", (target_product["url"],))
        db.commit()
        db.close()
        print(f"Checking one Target branch: {target_store['name']} ({target_store['postcode']}) with one disposable QA candidate: {target_product['title'][:100]}", flush=True)
        branch_result = radar.scan_store_inventory()
        print(f"Target branch inventory smoke result: {branch_result}", flush=True)
        db = radar.conn()
        branch_check = db.execute("SELECT status,detail FROM store_inventory_checks WHERE store_id=?", (target_store["id"],)).fetchone()
        db.close()
        if not branch_check:
            raise AssertionError("Target branch browser scan did not write a branch check result")
        print(f"Target branch browser check: {branch_check['status']} | {branch_check['detail']}", flush=True)
    else:
        db.close()
        print("SKIPPED live browser branch check: live scan did not produce both a Target branch and a verified Target product offer.", flush=True)

    print("=== BRANCH STOCK LOGIC ===", flush=True)
    assert radar.branch_stock_status("Only 3 left in stock")[:2] == ("in_stock", 3)
    assert radar.branch_stock_status("Sold out")[:2] == ("out_of_stock", None)
    assert radar.branch_stock_status("Shipping available")[:2] == ("unknown", None)
    assert radar.inventory_status_from_product_page("Available for pickup at this store")[:2] == ("in_stock", None)
    assert radar.inventory_status_from_product_page("Not available at this store")[:2] == ("out_of_stock", None)
    assert radar.inventory_status_from_product_page("Add to cart for delivery")[:2] == ("unknown", None)
    store = {"postcode":"22601","city":"Winchester","name":"Example Store","address":"123 Main St"}
    assert radar.branch_matches_page(store,"Pickup available in Winchester VA 22601")
    assert not radar.branch_matches_page(store,"Pickup available in Fairfax VA 22030")
    print("Branch availability parsing and exact branch matching: PASS", flush=True)

    print("=== DASHBOARD AND API ROUTES ===", flush=True)
    client = radar.app.test_client()
    for path in ("/", "/health", "/api/stores", "/api/products", "/api/history",
                 "/api/summary", "/api/inventory", "/api/retailer-scan-status"):
        response = client.get(path)
        print(f"{path}: HTTP {response.status_code}", flush=True)
        if response.status_code != 200:
            raise AssertionError(f"{path} returned HTTP {response.status_code}")
    print("LIVE QA COMPLETED. Blocked retailer sources are reported as failures, not zero inventory.", flush=True)


if __name__ == "__main__":
    try:
        main()
    finally:
        try:
            os.unlink(db_path)
        except OSError:
            pass
