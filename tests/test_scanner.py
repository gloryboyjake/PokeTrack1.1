import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

_TEST_DB = tempfile.NamedTemporaryFile(prefix="poketrack-test-", suffix=".db", delete=False)
_TEST_DB.close()
os.environ["DB_PATH"] = _TEST_DB.name
os.environ["START_ZIP"] = "22601"
os.environ["RADIUS_MILES"] = "80"

import app as radar


class RadarBranchTests(unittest.TestCase):
    def setUp(self):
        with radar.conn() as db:
            for table in ("products", "stores", "store_inventory", "store_inventory_checks",
                          "retailer_scan_status", "poketrack_scan_runs"):
                db.execute(f"DELETE FROM {table}")

    def test_health_and_dashboard_data_endpoints(self):
        client = radar.app.test_client()
        self.assertEqual(client.get("/health").status_code, 200)
        self.assertTrue(client.get("/api/stores").get_json()["stores"] == [])
        self.assertTrue(client.get("/api/products").get_json()["products"] == [])
        self.assertEqual(len(radar.RETAILERS), 10)
        self.assertIn("Amazon", radar.RETAILERS)
        self.assertNotIn("Dollar General", radar.RETAILERS)
        self.assertNotIn("Walgreens", radar.RETAILERS)
        self.assertEqual(radar.PRODUCT_SOURCES, radar.RETAILERS)
        self.assertEqual(len(radar.PRODUCT_SOURCES), 10)

    def test_third_party_seller_on_retailer_page_is_retained_but_not_verified(self):
        ok, seller = radar.verify_retailer_seller(
            "Walmart", '{"seller":{"name":"Marketplace Seller"}}'
        )
        self.assertFalse(ok)
        self.assertEqual(seller, "Third-party seller: Marketplace Seller")
        ok, seller = radar.verify_retailer_seller(
            "Walmart", '{"seller":{"name":"Walmart.com"}}'
        )
        self.assertTrue(ok)
        self.assertEqual(seller, "Walmart")
        ok, seller = radar.verify_retailer_seller(
            "Walmart", '{"seller":{"name":"Marketplace Seller"},"alternateSeller":{"name":"Walmart.com"}}'
        )
        self.assertFalse(ok)
        self.assertEqual(seller, "Third-party seller: Marketplace Seller")
        ok, seller = radar.verify_retailer_seller("Walmart", '<html>Sold by Thu Jul 17 2025 11</html>')
        self.assertFalse(ok)
        self.assertEqual(seller, "Seller not identified")
        ok, seller = radar.verify_retailer_seller("Walmart", "<html><title>Pokemon TCG ETB</title></html>")
        self.assertFalse(ok)
        self.assertEqual(seller, "Seller not identified")

    def test_branch_stock_classifier_requires_explicit_store_availability(self):
        self.assertEqual(radar.branch_stock_status("Only 3 left in stock")[:2], ("in_stock", 3))
        self.assertEqual(radar.branch_stock_status("Sold out")[:2], ("out_of_stock", None))
        self.assertEqual(radar.branch_stock_status("Shipping available")[:2], ("unknown", None))

    def test_product_page_branch_stock_classifier_ignores_delivery_only(self):
        self.assertEqual(radar.inventory_status_from_product_page("Available for pickup at this store")[:2], ("in_stock", None))
        self.assertEqual(radar.inventory_status_from_product_page("Not available at this store")[:2], ("out_of_stock", None))
        self.assertEqual(radar.inventory_status_from_product_page("Add to cart for delivery")[:2], ("unknown", None))

    def test_branch_matching_requires_exact_location_evidence(self):
        store = {"postcode": "22601", "city": "Winchester", "name": "Example Store", "address": "123 Main St"}
        self.assertTrue(radar.branch_matches_page(store, "Pickup available in Winchester VA 22601"))
        self.assertTrue(radar.branch_matches_page(store, "Example Store"))
        self.assertFalse(radar.branch_matches_page(store, "Pickup available in Fairfax VA 22030"))

    def test_non_card_accessories_are_excluded(self):
        self.assertFalse(radar.is_pokemon_tcg_title("Pokémon Totodile Gold Mirror Holo Coin - Pokémon Trading Card Game"))
        self.assertFalse(radar.is_pokemon_tcg_title("Pokémon Classic Story Collection Box Set, Paperback - Samsclub.com"))
        self.assertTrue(radar.is_pokemon_tcg_title("Pokémon TCG 30th Anniversary Elite Trainer Box"))

    def test_products_api_includes_retailer_site_third_party_offers_but_prioritizes_first_party(self):
        db = radar.conn()
        stamp = radar.now()
        rows = [
            ("Walmart", "Third-party Pokemon TCG ETB", "https://www.walmart.com/ip/marketplace/1", 0, "Marketplace Seller"),
            ("Walmart", "Retailer Pokemon TCG ETB", "https://www.walmart.com/ip/2", 1, "Walmart"),
        ]
        for retailer, title, url, verified, seller in rows:
            db.execute(
                """INSERT INTO products(retailer,title,url,price,availability,source,first_seen,last_seen,
                   last_checked,seller_verified,seller_name,popularity_score,popularity_reason,
                   discovery_sources,stock_checked_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (retailer,title,url,"$49.99","in_stock","test",stamp,stamp,stamp,verified,seller,0,"test","unit test",stamp)
            )
        db.commit()
        db.close()
        products = radar.app.test_client().get("/api/products").get_json()["products"]
        self.assertEqual(products[0]["seller_name"], "Walmart")
        self.assertEqual(products[1]["seller_name"], "Marketplace Seller")
        self.assertEqual(products[1]["seller_verified"], 0)
        self.assertEqual(len(products), 2)

    def test_unreachable_catalog_is_not_reported_as_successful_zero(self):
        with patch.object(radar, "restockr_product_terms", return_value=[]), \
             patch.object(radar, "retailer_get", side_effect=RuntimeError("HTTP 403 Forbidden")):
            with self.assertRaisesRegex(RuntimeError, "catalog request failed"):
                radar.search_products("Barnes & Noble")

    def test_catalog_discovery_stops_at_ten_pages(self):
        calls = []
        def fake_get(url, **kwargs):
            calls.append(url)
            if "/w/pokemon-tcg-etb/" in url:
                html = '<html><title>Pokémon TCG Elite Trainer Box</title><body>Sold by Barnes & Noble $49.99 In Stock</body></html>'
            else:
                page = sum(1 for item in calls if "/shop/pokemon" in item or "page=" in item)
                html = '<a href="https://www.barnesandnoble.com/w/pokemon-tcg-etb/123456789">Pokémon TCG Elite Trainer Box</a>'
                if page < 12:
                    html += f'<a rel="next" href="https://www.barnesandnoble.com/shop/pokemon?page={page+1}">Next</a>'
            return SimpleNamespace(text=html, ok=True, status_code=200,
                                   raise_for_status=lambda: None)
        with patch.object(radar, "restockr_product_terms", return_value=[]), \\
             patch.object(radar, "retailer_get", side_effect=fake_get):
            radar.search_products("Barnes & Noble")
        catalog_calls = [u for u in calls if "/shop/pokemon" in u or "page=" in u]
        self.assertEqual(len(catalog_calls), 10)

    def test_successful_empty_catalog_is_not_reported_as_zero_stock(self):
        html = '<html><body>No matching products</body></html>'
        fake = SimpleNamespace(text=html, ok=True, status_code=200, raise_for_status=lambda: None)
        with patch.object(radar, "restockr_product_terms", return_value=[]), \\
             patch.object(radar, "retailer_get", return_value=fake):
            with self.assertRaisesRegex(RuntimeError, "zero stock was not inferred"):
                radar.search_products("Barnes & Noble")

    def test_scan_runs_retailers_in_parallel_and_records_each_result(self):
        lock = threading.Lock()
        active = 0
        peak = 0
        def fake_search(retailer, progress_callback=None):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            if progress_callback:
                progress_callback(0.5, retailer + " test")
            time.sleep(0.04)
            with lock:
                active -= 1
            return []
        with patch.object(radar, "search_products", side_effect=fake_search), \
             patch.object(radar, "restockr_product_terms", return_value=[]):
            result = radar.run_scan("products")
        self.assertEqual(result["status"], "completed")
        self.assertGreaterEqual(peak, 2)
        self.assertLessEqual(peak, 3)
        db = radar.conn()
        rows = db.execute("SELECT retailer,status FROM retailer_scan_status").fetchall()
        db.close()
        self.assertEqual(len(rows), 10)
        self.assertTrue(all(row["status"] == "successful" for row in rows))

    def test_retailer_catalog_routes_and_verified_product_seeds(self):
        self.assertIn("pokemon+tcg", radar.direct_catalog_url("Books-A-Million"))
        self.assertIn("/shop/pokemon", radar.direct_catalog_url("Barnes & Noble"))
        self.assertIn("/CatalogSearch", radar.direct_catalog_url("Costco"))
        self.assertTrue(any("costco.com/p/-/" in u for u in radar.SEED_PRODUCT_URLS["Costco"]))
        self.assertTrue(any("samsclub.com/ip/" in u for u in radar.SEED_PRODUCT_URLS["Sam's Club"]))
        self.assertTrue(any("booksamillion.com/p/" in u for u in radar.SEED_PRODUCT_URLS["Books-A-Million"]))
        self.assertTrue(any("/product/" in u and "6685559" in u for u in radar.SEED_PRODUCT_URLS["Best Buy"]))
        self.assertIsNone(radar.direct_catalog_url("Amazon"))
        self.assertIsNone(radar.direct_catalog_url("Gabe's"))

    def test_retailer_without_public_catalog_or_verified_seed_fails_clearly(self):
        with patch.object(radar, "direct_catalog_url", return_value=None), patch.object(radar, "restockr_product_terms", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "no supported public"):
                radar.search_products("Gabe's")


if __name__ == "__main__":
    unittest.main(verbosity=2)
