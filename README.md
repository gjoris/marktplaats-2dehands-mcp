# marktplaats-2dehands-mcp

[![CI](https://github.com/gjoris/marktplaats-2dehands-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/gjoris/marktplaats-2dehands-mcp/actions/workflows/ci.yml)
[![E2E](https://github.com/gjoris/marktplaats-2dehands-mcp/actions/workflows/e2e.yml/badge.svg?branch=main)](https://github.com/gjoris/marktplaats-2dehands-mcp/actions/workflows/e2e.yml)
[![Latest release](https://img.shields.io/github/v/release/gjoris/marktplaats-2dehands-mcp?sort=semver)](https://github.com/gjoris/marktplaats-2dehands-mcp/releases)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

An MCP (Model Context Protocol) server that lets AI assistants search
[marktplaats.nl](https://www.marktplaats.nl) (NL) and
[2dehands.be](https://www.2dehands.be) (BE) classifieds. Both sites are
operated by Adevinta and share the same internal JSON API, so a single
server covers both via a `site` parameter.

## Tools

### Public (no login required)

| Tool | Description |
| --- | --- |
| `search_listings` | Keyword + filter search (price, distance, condition, category, seller type, …). |
| `get_listing_details` | Full title, description, images, stats, location for one listing. |
| `get_seller_info` | Ratings and verification status for a seller. |
| `list_categories` | Main categories, or with `category=` the full live list of its subcategories (shared IDs on both sites). |
| `get_category_filters` | Per-category attribute filters (RAM, brand, frame size, …). |
| `save_search` | Persist a query as a named saved search. |
| `list_saved_searches` | Show all saved searches with last-checked timestamp. |
| `delete_saved_search` | Remove a saved search. |
| `check_saved_search` | Re-run a saved search and return only listings unseen since the last check. |

### Authenticated (require `auth_setup` first; opt-in via the `[auth]` extra)

| Tool | Description |
| --- | --- |
| `auth_status` | Whether a saved login session exists for the site. |
| `auth_setup` | One-time browser-based login flow (needs the `[auth]` extra installed). |
| `auth_logout` | Forget the saved session. |
| `get_unread_counts` | Unread message + notification counts. |
| `list_my_messages` | Inbox conversations, newest first. |
| `list_my_listings` | The user's own active advertisements. |
| `list_my_favorites` | The user's favorited listings. |
| `list_my_bids` | Items the user has placed bids on. |
| `list_native_saved_searches` | Saved searches stored on the user's marktplaats/2dehands account (distinct from the local `save_search` above). |

## Installation

Using `uvx` (recommended, no install needed):

```jsonc
// ~/.claude.json or claude_desktop_config.json
{
  "mcpServers": {
    "marktplaats-2dehands": {
      "type": "stdio",
      "command": "uvx",
      "args": [
        "git+https://github.com/gjoris/marktplaats-2dehands-mcp",
        "marktplaats-2dehands-mcp"
      ]
    }
  }
}
```

Or manually:

```bash
git clone https://github.com/gjoris/marktplaats-2dehands-mcp.git
cd marktplaats-2dehands-mcp
pip install -e .
```

then in your MCP config:

```jsonc
{
  "mcpServers": {
    "marktplaats-2dehands": { "command": "marktplaats-2dehands-mcp" }
  }
}
```

## Usage examples

```text
search_listings(site="2dehands", query="trek emonda", price_to=2000, zip_code="2000", distance_km=30)
search_listings(site="marktplaats", subcategory="laptops", condition="as_good_as_new")
list_categories(site="2dehands", category="computers en software")
search_listings(site="2dehands", subcategory="processors", zip_code="1982")  # or subcategory="343"
get_listing_details(listing_id="m2404274827", site="marktplaats")

# Monitor for new bikes:
save_search(name="trek-bike-antwerp", params={
  "site": "2dehands", "query": "trek", "subcategory": "elektrische fietsen",
  "zip_code": "2000", "distance_km": 30, "price_to": 2000
})
check_saved_search(name="trek-bike-antwerp")
```

The category tree (36 main categories, ~2000 subcategories per site) ships with the package as a snapshot,
so category and subcategory lookups need no network call. `list_categories(category=...)` refreshes that one
main category live (a single request) and caches it for a week at `~/.cache/marktplaats-2dehands-mcp/`
(override with `MARKTPLAATS_2DEHANDS_CACHE_DIR`); those live entries take precedence over the snapshot.
A subcategory name that exists under more than one main category is ambiguous: use the qualified form,
e.g. `"scanners (computers en software)"`, or the numeric id.

Saved-search state lives at `~/.local/share/marktplaats-2dehands-mcp/saved_searches.json`
(override with `MARKTPLAATS_2DEHANDS_STATE_DIR`).

## Anti-bot

The Adevinta `/lrp/api/search` endpoint on `www.marktplaats.nl` and
`www.2dehands.be` returns JSON, requires no auth, and currently has no
detected rate limiting. No headless browser, proxy, or stealth library is
needed. If that changes, the entry points to swap are in
`marktplaats_2dehands_mcp/api.py`.

`get_listing_details` does not have a public JSON endpoint, but each listing
page is server-rendered with the full structured payload assigned to
`window.__CONFIG__`. The fetcher in
`marktplaats_2dehands_mcp/listing.py` extracts that JSON object, which is
substantially more robust than scraping the rendered Dutch UI text.

## Tests

- `tests/` — unit tests with mocked HTTP. Run with `pytest tests/`. CI gate: 100% line + branch coverage on the Python 3.10–3.13 matrix.
- `e2e/` — end-to-end tests against the live marktplaats.nl and 2dehands.be backends. Run with `pytest e2e/ --no-cov`. The `e2e` GitHub Actions workflow runs them daily and on `workflow_dispatch`; failures open an issue but do not block PR merges. Includes a meta-test enforcing 100% functional coverage (every MCP tool exercised against every site), and a drift check that compares the bundled category snapshot with the live site.
- `scripts/update_category_snapshot.py` — regenerates the bundled category snapshots in `src/marktplaats_2dehands_mcp/data/`. Run it before every release (it crawls both sites, one request per second, ~2 minutes) and commit the result. Crawling at runtime is avoided on purpose: a burst of 37 requests per site trips the sites' bot protection (HTTP 403).

## Attribution

This project's listing-formatting helpers (price/condition/seller-type
detection, JSON-LD parsing of detail pages) are
derived from
[PonClick/marktplaats-mcp](https://github.com/PonClick/marktplaats-mcp)
(MIT, © 2026 lessClick AI). Adapted to support both marktplaats.nl and
2dehands.be via a `site` parameter, plus saved-search persistence and a
slimmer module layout.

## License

MIT — see [LICENSE](LICENSE).
