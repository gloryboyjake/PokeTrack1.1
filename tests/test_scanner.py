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
        self.assertEqual(set(radar.MARKETPLACES), {"eBay", "TCGplayer", "Whatnot", "Mercari"})
        self.assertEqual(len(radar.PRODUCT_SOURCES), 14)

    def test_marketplace_seller_is_retained_but_not_verified(self):
        ok, seller = radar.verify_retailer_seller(
            "Walmart", '{"seller":{"name":"Marketplace Seller"}}'
        )
        self.assertFalse(ok)
        self.assertEqual(seller, "Marketplace Seller")
        ok, seller = radar.verify_retailer_seller(
            "Walmart", '{"seller":{"name":"Walmart.com"}}'
        )
        self.assertTrue(ok)
        self.assertEqual(seller, "Walmart")
        ok, seller = radar.verify_retailer_seller(
            "Walmart", '{"seller":{"name":"Marketplace Seller"},"alternateSeller":{"name":"Walmart.com"}}'
        )
        self.assertFalse(ok)
        self.assertEqual(seller, "Marketplace Seller")
        ok, seller = radar.verify_retailer_seller("Walmart", "<html><title>Pokemon TCG ETB</title></html>")
        self.assertFalse(ok)
        self.assertEqual(seller, "Seller not identified")
        ok, seller = radar.verify_retailer_seller("eBay", "<html>listing</html>")
        self.assertFalse(ok)
        self.assertTrue(seller.startswith("Marketplace: eBay"))

    def test_non_card_accessories_are_excluded(self):
        self.assertFalse(radar.is_pokemon_tcg_title("Pokémon Totodile Gold Mirror Holo Coin - Pokémon Trading Card Game"))
        self.assertTrue(radar.is_pokemon_tcg_title("Pokémon TCG 30th Anniversary Elite Trainer Box"))

    def test_marketplace_product_url_rules(self):
        self.assertTrue(radar.retailer_product_url_is_valid("eBay", "https://www.ebay.com/itm/12345"))
        self.assertFalse(radar.retailer_product_url_is_valid("eBay", "https://www.ebay.com/sch/i.html"))
        self.assertTrue(radar.retailer_product_url_is_valid("TCGplayer", "https://www.tcgplayer.com/product/12345"))
        self.assertTrue(radar.retailer_product_url_is_valid("Whatnot", "https://www.whatnot.com/listing/12345"))
        self.assertTrue(radar.retailer_product_url_is_valid("Mercari", "https://www.mercari.com/item/m12345"))

    def test_products_api_includes_both_seller_types_retailer_first(self):
        db = radar.conn()
        stamp = radar.now()
        rows = [
            ("Walmart", "Marketplace Pokemon TCG ETB", "https://www.walmart.com/ip/marketplace/1", 0, "Marketplace Seller"),
            ("Walmart", "Retailer Pokemon TCG ETB", "https://www.walmart.com/ip/2", 1, "Walmart"),
            ("eBay", "Marketplace Pokemon TCG ETB", "https://www.ebay.com/itm/3", 0, "Marketplace: eBay · Seller")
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
        self.assertEqual(len(products), 3)
        self.assertEqual(products[0]["seller_name"], "Walmart")
        self.assertEqual(products[1]["seller_name"], "Marketplace Seller")
        self.assertEqual(products[1]["seller_verified"], 0)
        self.assertEqual(products[2]["retailer"], "eBay")

    def test_catalog_discovery_stops_at_ten_pages(self):
        calls = []
        def fake_get(url, **kwargs):
            calls.append(url)
            page = len(calls)
            html = ""
            if page < 12:
                html = f'<a rel="next" href="https://www.barnesandnoble.com/s/pokemon?page={page+1}">Next</a>'
            return SimpleNamespace(text=html, ok=True, status_code=200,
                                   raise_for_status=lambda: None)
        with patch.object(radar, "restockr_product_terms", return_value=[]), \
             patch.object(radar, "retailer_get", side_effect=fake_get):
            radar.search_products("Barnes & Noble")
        self.assertEqual(len(calls), 10)

    def test_source_fails_when_all_candidate_product_pages_are_unparseable(self):
        calls = 0
        def fake_get(url, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                html = '<a href="https://www.tcgplayer.com/product/12345">Pokemon TCG Elite Trainer Box</a>'
            else:
                html = "<html><head><title>TCGplayer</title></head><body>Access denied</body></html>"
            return SimpleNamespace(ok=True, status_code=200, url=url, text=html,
                                   raise_for_status=lambda: None)
        with patch.object(radar, "restockr_product_terms", return_value=[]), \
             patch.object(radar, "retailer_get", side_effect=fake_get):
            with self.assertRaisesRegex(RuntimeError, "none yielded a parseable"):
                radar.search_products("TCGplayer")

    def test_marketplace_uses_rendered_fallback_when_direct_catalog_is_blocked(self):
        def fake_get(url, **kwargs):
            if "/sch/" in url:
                raise radar.requests.HTTPError("403 blocked")
            return SimpleNamespace(
                ok=True, status_code=200, url=url,
                text="<html><head><title>Pokemon TCG Elite Trainer Box</title></head><body>Pokemon TCG Elite Trainer Box</body></html>",
                raise_for_status=lambda: None
            )
        rendered = SimpleNamespace(
            ok=True,
            text="[Pokemon TCG Elite Trainer Box](https://www.ebay.com/itm/12345)"
        )
        with patch.object(radar, "restockr_product_terms", return_value=[]), \
             patch.object(radar, "retailer_get", side_effect=fake_get), \
             patch.object(radar, "jina_read_url", return_value=rendered) as fallback:
            products = radar.search_products("eBay")
        fallback.assert_called_once()
        self.assertEqual(len(products), 1)
        self.assertEqual(products[0]["url"], "https://www.ebay.com/itm/12345")
        self.assertEqual(products[0]["seller"], "Marketplace: eBay · Seller not identified")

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
        self.assertEqual(len(rows), 14)
        self.assertTrue(all(row["status"] == "successful" for row in rows))


if __name__ == "__main__":
    unittest.main(verbosity=2)
