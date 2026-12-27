"""Regenerate the bundled category snapshots (run before every release).

    python scripts/update_category_snapshot.py

Crawls each site sequentially with a pause between requests and writes
src/marktplaats_2dehands_mcp/data/categories-<site>.json. Exits non-zero
without writing anything for a site whose crawl was incomplete.
"""

from __future__ import annotations

import datetime
import json
import sys
from pathlib import Path

from marktplaats_2dehands_mcp.category_fetcher import crawl_snapshot, snapshot_payload
from marktplaats_2dehands_mcp.sites import SITES

DATA_DIR = Path(__file__).resolve().parent.parent / "src" / "marktplaats_2dehands_mcp" / "data"


def main() -> int:
    today = datetime.date.today().isoformat()
    status = 0
    for site in SITES:
        try:
            l1, entries = crawl_snapshot(site)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            status = 1
            continue
        payload = snapshot_payload(site, l1, entries, today)
        path = DATA_DIR / f"categories-{site}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        print(f"{site}: {len(l1)} main categories, {len(entries)} subcategories -> {path.name}")
    return status


if __name__ == "__main__":
    sys.exit(main())
