"""Regenerate the bundled category snapshots (run before every release).

    python scripts/update_category_snapshot.py

Crawls each site sequentially with a pause between requests and writes
src/marktplaats_2dehands_mcp/data/categories-<site>.json. Exits non-zero
without writing anything for a site whose crawl was incomplete, or when
more than 5% of the existing subcategories would disappear or be renamed
(pass --force after checking that the change is real).
"""

from __future__ import annotations

import datetime
import json
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))  # always use the checkout's code, not an installed release

from marktplaats_2dehands_mcp.category_fetcher import (  # noqa: E402
    _parse_snapshot,
    crawl_snapshot,
    snapshot_diff,
    snapshot_payload,
)
from marktplaats_2dehands_mcp.sites import SITES  # noqa: E402

DATA_DIR = SRC / "marktplaats_2dehands_mcp" / "data"
MAX_LOSS = 0.05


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
        path = DATA_DIR / f"categories-{site}.json"
        old = _parse_snapshot(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else None
        if old is not None:
            diff = snapshot_diff(old["entries"], entries)
            print(f"{site}: +{diff['added']} added, -{diff['removed']} removed, {diff['renamed']} renamed")
            if diff["removed"] + diff["renamed"] > MAX_LOSS * len(old["entries"]) and "--force" not in sys.argv:
                print(f"error: {site}: too many removals/renames; check and rerun with --force", file=sys.stderr)
                status = 1
                continue
        payload = snapshot_payload(site, l1, entries, today)
        path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        print(f"{site}: {len(l1)} main categories, {len(entries)} subcategories -> {path.name}")
    return status


if __name__ == "__main__":
    sys.exit(main())
