"""Live Best Buy SKU smoke test for the 20 direct-retailer watchlist entries."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from playwright_scanner import BESTBUY_SKUS, scan_bestbuy_skus

result = scan_bestbuy_skus(homepage_wait_ms=5000, result_wait_ms=1200)
print(json.dumps(result, indent=2))
print(
    "BEST BUY SKU TOTAL: "
    f"searched={result.get('searched')} matched={result.get('matched')} "
    f"status={result.get('status')}"
)
# No-match results are valid observations; browser/runtime errors and full blocks
# should be visible as unsuccessful test outcomes, not silently counted as stock.
failed_rows = [p for p in result.get("products", []) if p.get("status") == "error"]
sys.exit(1 if result.get("status") == "blocked" or failed_rows else 0)
