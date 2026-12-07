"""Live retailer smoke test. Uses the same normal-browser scanner as production.

Runs one Pokémon search per retailer to limit traffic. It does not evade bot
checks; blocked retailers are reported as blocked, not as test failures.
"""
import json
import sys
from pathlib import Path

# Python puts tests/ at sys.path[0] when this file is run by path. Add the
# repository root so the sibling playwright_scanner.py can be imported.
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from playwright_scanner import RETAILERS, scan_retailer

failures = []
summary = []
for retailer in RETAILERS:
    try:
        result = scan_retailer(
            retailer,
            searches=["Pokemon Trading Card Game"],
            homepage_wait_ms=5000,
            max_products_per_search=1,
        )
        row = {
            "retailer": retailer,
            "status": result.get("status"),
            "products_found": result.get("discovered", 0),
            "message": result.get("message"),
        }
        summary.append(row)
        if result.get("status") == "error":
            failures.append(retailer)
    except Exception as exc:
        summary.append({"retailer": retailer, "status": "error", "message": type(exc).__name__})
        failures.append(retailer)

print(json.dumps(summary, indent=2))
completed = sum(x["status"] == "completed" for x in summary)
partial = sum(x["status"] == "partial" for x in summary)
blocked = sum(x["status"] == "blocked" for x in summary)
errored = sum(x["status"] == "error" for x in summary)
print(f"TOTAL: {len(summary)} retailers | completed={completed} partial={partial} blocked={blocked} error={errored}")
# A blocked or unsupported retailer is an environmental result, not a code failure.
sys.exit(1 if failures else 0)
