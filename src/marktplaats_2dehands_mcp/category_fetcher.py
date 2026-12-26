"""Resolve category mappings dynamically with on-disk cache and fallback.

The Adevinta `/lrp/api/search` endpoint exposes the L1 categories under
`searchCategoryOptions` (36 entries). L2 entries are only returned when
filtering by a parent L1, so the fetcher makes one extra call per L1 (in
parallel) and caches the full tree for a week. The curated names from
`categories.py` are merged in as aliases and used as offline fallback.

L2 names are keyed by their lowercased `fullName`; a name that occurs under
more than one L1 gets the L1 name appended in parentheses. A short `name`
that is unique across the tree is added as an extra alias.

Both marktplaats.nl and 2dehands.be share the same numeric IDs, but
results are cached per site so future locale-specific labels stay
correct.
"""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import requests

from .categories import L1_CATEGORIES, L2_CATEGORIES
from .sites import search_url

CATEGORY_CACHE_TTL_SECONDS = 7 * 86400

DEFAULT_CACHE_DIR = Path(
    os.environ.get("MARKTPLAATS_2DEHANDS_CACHE_DIR")
    or Path.home() / ".cache" / "marktplaats-2dehands-mcp"
)

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

REQUEST_TIMEOUT = 15

L2_FETCH_WORKERS = 8

# Bump when the cached shape or semantics change, so stale files are ignored.
CACHE_VERSION = 2


def _cache_path(site: str, cache_dir: Path = DEFAULT_CACHE_DIR) -> Path:
    return cache_dir / f"categories-v{CACHE_VERSION}-{site}.json"


def _read_cache(path: Path, ttl_seconds: int) -> dict[str, Any] | None:
    if not path.exists():
        return None
    if time.time() - path.stat().st_mtime > ttl_seconds:
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _write_cache(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _fallback() -> dict[str, Any]:
    return {
        "l1": dict(L1_CATEGORIES),
        "l2": _curated_l2(),
    }


def _curated_l2() -> dict[str, dict[str, int]]:
    return {name: dict(info) for name, info in L2_CATEGORIES.items()}


def _get_options(site: str, params: dict[str, str]) -> list[Any] | None:
    try:
        response = requests.get(
            search_url(site),
            params=params,
            headers=REQUEST_HEADERS,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        return None
    options = payload.get("searchCategoryOptions")
    if not isinstance(options, list):
        return None
    return options


def _fetch_l2_for(site: str, parent: int) -> list[dict[str, Any]] | None:
    options = _get_options(site, {"query": "", "limit": "1", "l1CategoryId": str(parent)})
    if options is None:
        return None
    entries = []
    for option in options:
        if not isinstance(option, dict) or option.get("parentId") != parent:
            continue
        full_name = option.get("fullName")
        cat_id = option.get("id")
        if not isinstance(full_name, str) or not isinstance(cat_id, int):
            continue
        short = option.get("name")
        entries.append(
            {
                "full": full_name.lower(),
                "short": short.lower() if isinstance(short, str) else None,
                "id": cat_id,
                "parent": parent,
            }
        )
    return entries


def _build_l2(entries: list[dict[str, Any]], l1_names: dict[int, str]) -> dict[str, dict[str, int]]:
    full_counts = Counter(e["full"] for e in entries)
    l2: dict[str, dict[str, int]] = {}
    for e in entries:
        key = e["full"] if full_counts[e["full"]] == 1 else f"{e['full']} ({l1_names[e['parent']]})"
        l2[key] = {"id": e["id"], "parent": e["parent"]}

    short_counts = Counter(e["short"] for e in entries if e["short"])
    for e in entries:
        short = e["short"]
        if short and short_counts[short] == 1 and short not in l2 and short not in full_counts:
            l2[short] = {"id": e["id"], "parent": e["parent"]}

    for name, info in _curated_l2().items():
        l2.setdefault(name, info)
    return l2


def _fetch_remote(site: str) -> tuple[dict[str, Any], bool] | None:
    """Fetch the category tree. Returns `(tree, complete)` or None on L1 failure."""
    options = _get_options(site, {"query": "*", "limit": "1"})
    if not options:
        return None

    l1: dict[str, int] = {}
    for option in options:
        if not isinstance(option, dict):
            continue
        name = option.get("fullName")
        cat_id = option.get("id")
        if not isinstance(name, str) or not isinstance(cat_id, int):
            continue
        if option.get("parentId") is not None:
            continue
        l1[name.lower()] = cat_id

    if not l1:
        return None

    l1_names = {cat_id: name for name, cat_id in l1.items()}
    with ThreadPoolExecutor(max_workers=L2_FETCH_WORKERS) as pool:
        results = list(pool.map(lambda parent: _fetch_l2_for(site, parent), l1_names))

    complete = all(r is not None for r in results)
    entries = [e for r in results if r for e in r]
    return {"l1": l1, "l2": _build_l2(entries, l1_names)}, complete


def resolve_subcategory(cats: dict[str, Any], value: str) -> dict[str, int] | None:
    """Look up an L2 entry by (case-insensitive) name or by numeric id."""
    key = value.strip().lower()
    if key in cats["l2"]:
        return cats["l2"][key]
    if key.isdigit():
        for info in cats["l2"].values():
            if info["id"] == int(key):
                return info
    return None


def get_categories(
    site: str,
    *,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    ttl_seconds: int = CATEGORY_CACHE_TTL_SECONDS,
) -> dict[str, Any]:
    """Return `{"l1": {...}, "l2": {...}}` for `site`, refreshing cache as needed."""
    path = _cache_path(site, cache_dir)
    cached = _read_cache(path, ttl_seconds)
    if cached is not None:
        return cached

    fetched = _fetch_remote(site)
    if fetched is not None:
        tree, complete = fetched
        if complete:
            _write_cache(path, tree)
        return tree

    return _fallback()
