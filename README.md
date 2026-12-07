# PokeTrack

A Flask API for discovering Pokémon TCG product listings. Product discovery and stock verification are separate: search results and ordinary HTML pages may discover a listing, but they cannot confirm inventory.

## Deploy on Railway

1. Create a Railway service from this GitHub repository. The included Dockerfile uses the official Playwright Python image with Chromium installed.
2. Add a persistent volume mounted at `/data` so SQLite data survives restarts.
3. Set `DB_PATH=/data/poketrack.db`, `START_ZIP=22601`, and `RADIUS_MILES=80` (or your chosen radius).
4. Optionally set `SCAN_TOKEN` and send it as the `X-Scan-Token` header to protect scan endpoints.
5. The scanner opens each retailer homepage, waits 5 seconds, searches through the retailer's own search field, opens matching product pages, and records Add to Cart / schema.org availability signals as unverified evidence.
6. Add a Railway Cron service using the same repo and run `curl -X POST https://YOUR-APP-URL/api/scan` on your desired schedule.

## API

- `GET /health`
- `POST /api/scan` — scans all configured retailers
- `POST /api/scan-retailer?name=Target` — scans one retailer
- `GET /api/products` — lists discovered products; filter with `retailer` and `availability`
- `GET /api/retailer-status`
- `GET /api/history`

Configured discovery retailers: Target, Walmart, Best Buy, Amazon, Barnes & Noble, Costco, Sam's Club, Walgreens, Dollar General, Hobby Lobby, Books-A-Million, and Gabe's.

## Playwright homepage-first scanning

- The scan begins at the retailer homepage and waits exactly 5 seconds before interacting with the page.
- It searches the retailer's own search interface for general Pokémon TCG products, Delta Reign, 30th Anniversary, ETBs, booster bundles, and booster boxes.
- It opens discovered retailer product pages and records visible enabled/disabled Add to Cart controls and schema.org JSON-LD / microdata availability values.
- Evidence is stored in the `evidence` field returned by `GET /api/products`. The API keeps `availability=unknown` because page markup is not a confirmed order or inventory response.
- If a CAPTCHA, access-denied page, or HTTP 403/429 is encountered, that retailer scan is marked blocked/partial; the scanner does not attempt to evade the restriction.
- Search interfaces vary. A retailer without a usable search field is marked partial and needs a retailer-specific selector rather than being falsely reported as scanned successfully.

## Stock verification rules

- Search results and ordinary product-page HTML are discovery evidence only. They are never treated as proof of stock.
- A discovered listing without a verified inventory response is stored as `unknown`, not `in_stock`.
- Existing `in_stock` rows created by the old HTML/snippet classifier are automatically downgraded to `unknown` unless their source is explicitly tagged `retailer_api_verified:`.
- The database write layer rejects any `in_stock` update that does not come from a source tagged `retailer_api_verified:`.
- The current repository does not yet contain retailer-specific inventory API adapters. Those require the exact public/authorized JSON endpoint and response fields for each retailer; do not guess endpoint URLs or interpret generic words like "pickup" or "add to cart" as stock.
- Store-level shelf inventory is separate from online ship-to-home or pickup availability. A verified online offer must not be presented as a shelf count.
- Search engines and retailers may block automated requests or change page markup, so product discovery remains best-effort. No stock counts are fabricated.

## Next integration step

For each retailer, capture a product-page Network > Fetch/XHR request that returns the relevant SKU/TCIN/item ID and fulfillment/availability fields. Share the sanitized request URL, method, required non-secret headers, and a sample JSON response. Remove cookies, authorization tokens, session IDs, and other secrets before sharing. The matching adapter can then be implemented and tested against the actual response schema. If a retailer does not expose an authorized stable endpoint, keep its result `unknown` rather than attempting to evade its anti-bot protections.
