"""Category mappings: bundled snapshot, per-category live refresh, fallback.

The Adevinta `/lrp/api/search` endpoint only returns the subcategories (L2)
of one main category (L1) per request. Crawling all ~2000 of them at
runtime takes 37 requests per site, which trips the sites' bot protection
(HTTP 403). So the full tree ships with the package as a snapshot per site
(`data/categories-<site>.json`, regenerated with
`scripts/update_category_snapshot.py`), and lookups never crawl:

- main categories and subcategory names/ids resolve from the snapshot;
- `get_subcategories` refreshes one main category live (one request),
  caches it for a week, and those live entries override the snapshot;
- without a snapshot, the curated aliases in `categories.py` remain.

L2 names are keyed by their lowercased `fullName`. A name that occurs under
more than one L1 is ambiguous and only resolves in its parent-qualified
form, `"<name> (<l1 name>)"`, which works for every entry. A short `name`
that is unique across the tree is added as an extra alias.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections import Counter
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any, Callable

import requests

from .categories import L1_CATEGORIES, L2_CATEGORIES, REMOVED_L2_NAMES
from .sites import search_url

CATEGORY_CACHE_TTL_SECONDS = 7 * 86400

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

REQUEST_TIMEOUT = 15

# Bump when the cached shape or semantics change, so stale files are ignored.
CACHE_VERSION = 3


def _default_cache_dir() -> Path:
    return Path(
        os.environ.get("MARKTPLAATS_2DEHANDS_CACHE_DIR")
        or Path.home() / ".cache" / "marktplaats-2dehands-mcp"
    )


DEFAULT_CACHE_DIR = _default_cache_dir()


class UnknownSubcategoryError(LookupError):
    """Raised when a subcategory name or id cannot be resolved."""


Entry = dict[str, Any]  # {"full": str, "short": str | None, "id": int, "parent": int}


# --- entries -----------------------------------------------------------------


def _is_entry(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("full"), str)
        and (value.get("short") is None or isinstance(value.get("short"), str))
        and isinstance(value.get("id"), int)
        and isinstance(value.get("parent"), int)
    )


def _curated_entries() -> list[Entry]:
    return [
        {"full": name, "short": None, "id": info["id"], "parent": info["parent"]}
        for name, info in L2_CATEGORIES.items()
    ]


def _qualified(full: str, parent_name: str) -> str:
    return f"{full} ({parent_name})"


def _build_l2(
    entries: list[Entry], l1_names: dict[int, str]
) -> tuple[dict[str, dict[str, int]], dict[str, list[str]]]:
    """Return `(l2, ambiguous)`; `ambiguous` maps a bare name to its options."""
    full_counts = Counter(e["full"] for e in entries)
    l2: dict[str, dict[str, int]] = {}
    ambiguous: dict[str, list[str]] = {}
    for e in entries:
        info = {"id": e["id"], "parent": e["parent"]}
        parent_name = l1_names.get(e["parent"], str(e["parent"]))
        qualified = _qualified(e["full"], parent_name)
        if full_counts[e["full"]] == 1:
            l2[e["full"]] = info
        else:
            ambiguous.setdefault(e["full"], []).append(qualified)
        l2.setdefault(qualified, info)

    short_counts = Counter(e["short"] for e in entries if e["short"])
    for e in entries:
        short = e["short"]
        if short and short_counts[short] == 1 and short not in l2 and short not in full_counts:
            l2[short] = {"id": e["id"], "parent": e["parent"]}

    for name, info in L2_CATEGORIES.items():
        l2.setdefault(name, dict(info))
    return l2, {name: sorted(opts) for name, opts in ambiguous.items()}


# --- bundled snapshot --------------------------------------------------------


def _parse_snapshot(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    l1, rows = data.get("l1"), data.get("entries")
    if not isinstance(l1, dict) or not isinstance(rows, list) or not rows:
        return None
    if not all(isinstance(k, str) and isinstance(v, int) for k, v in l1.items()):
        return None
    entries = []
    for row in rows:
        if not (isinstance(row, list) and len(row) == 4):
            return None
        entry = {"id": row[0], "parent": row[1], "full": row[2], "short": row[3]}
        if not _is_entry(entry):
            return None
        entries.append(entry)
    return {"l1": l1, "entries": entries, "generated": data.get("generated")}


def _read_snapshot_text(site: str) -> str | None:
    try:
        return (resources.files(__package__) / "data" / f"categories-{site}.json").read_text(
            encoding="utf-8"
        )
    except (FileNotFoundError, OSError):
        return None


@lru_cache(maxsize=None)
def _load_snapshot(site: str) -> dict[str, Any] | None:
    text = _read_snapshot_text(site)
    if text is None:
        return None
    try:
        return _parse_snapshot(json.loads(text))
    except json.JSONDecodeError:
        return None


def _base(site: str) -> dict[str, Any]:
    snapshot = _load_snapshot(site)
    if snapshot is not None:
        return snapshot
    return {"l1": dict(L1_CATEGORIES), "entries": _curated_entries(), "generated": None}


def snapshot_payload(site: str, l1: dict[str, int], entries: list[Entry], generated: str) -> dict[str, Any]:
    """The on-disk snapshot format (compact rows keep the file small)."""
    rows = sorted([e["id"], e["parent"], e["full"], e["short"]] for e in entries)
    return {"site": site, "generated": generated, "l1": dict(sorted(l1.items())), "entries": rows}


# --- cache -------------------------------------------------------------------


def _dir(cache_dir: Path | None) -> Path:
    # Resolved at call time so a patched DEFAULT_CACHE_DIR takes effect.
    return cache_dir if cache_dir is not None else DEFAULT_CACHE_DIR


def _parent_cache_path(site: str, parent: int, cache_dir: Path | None) -> Path:
    return _dir(cache_dir) / f"subcategories-v{CACHE_VERSION}-{site}-{parent}.json"


def _read_parent_cache(path: Path) -> list[Entry] | None:
    try:
        if time.time() - path.stat().st_mtime > CATEGORY_CACHE_TTL_SECONDS:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, list) or not data or not all(_is_entry(e) for e in data):
        return None
    return data


def _write_cache(path: Path, data: Any) -> None:
    tmp: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # A unique temp file per writer, so concurrent processes never
        # interleave writes; os.replace makes the publish atomic.
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
        tmp = None
    except OSError:
        pass
    finally:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)


# --- remote ------------------------------------------------------------------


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
    if not isinstance(payload, dict):
        return None
    options = payload.get("searchCategoryOptions")
    if not isinstance(options, list):
        return None
    return options


def fetch_main_categories(site: str) -> dict[str, int] | None:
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
    return l1 or None


def fetch_subcategories(site: str, parent: int) -> list[Entry] | None:
    """Live children of one L1, or None on failure. Every live L1 has
    children, so an empty or wholly unusable answer is a failure too."""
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
    return entries or None


def crawl_snapshot(
    site: str, *, delay_seconds: float = 1.0, sleep: Callable[[float], None] = time.sleep
) -> tuple[dict[str, int], list[Entry]]:
    """Fetch the full tree for the snapshot script. Raises on any failure,
    so a partial snapshot is never written."""
    l1 = fetch_main_categories(site)
    if l1 is None:
        raise RuntimeError(f"{site}: main categories unavailable")
    entries: list[Entry] = []
    for name, parent in l1.items():
        sleep(delay_seconds)
        children = fetch_subcategories(site, parent)
        if children is None:
            raise RuntimeError(f"{site}: subcategories of {name!r} ({parent}) unavailable")
        entries.extend(children)
    return l1, entries


# --- public API --------------------------------------------------------------


def get_main_categories(site: str) -> dict[str, int]:
    """Return the L1 mapping (no network)."""
    return dict(_base(site)["l1"])


def get_categories(site: str, *, cache_dir: Path | None = None) -> dict[str, Any]:
    """Return `{"l1", "l2", "ambiguous"}`: snapshot plus live per-category caches."""
    base = _base(site)
    entries = list(base["entries"])
    pattern = f"subcategories-v{CACHE_VERSION}-{site}-*.json"
    for path in sorted(_dir(cache_dir).glob(pattern)):
        live = _read_parent_cache(path)
        if live is None:
            continue
        parent = live[0]["parent"]
        entries = [e for e in entries if e["parent"] != parent] + live
    l1 = dict(base["l1"])
    l2, ambiguous = _build_l2(entries, {v: k for k, v in l1.items()})
    return {"l1": l1, "l2": l2, "ambiguous": ambiguous}


def resolve_subcategory(cats: dict[str, Any], value: str) -> dict[str, int] | None:
    """Look up an L2 entry by (case-insensitive) name or by numeric id."""
    key = value.strip().lower()
    if key in cats["l2"]:
        return cats["l2"][key]
    if key.isascii() and key.isdigit():
        wanted = int(key)
        for info in cats["l2"].values():
            if info["id"] == wanted:
                return info
    return None


def lookup_subcategory(site: str, value: str, *, cache_dir: Path | None = None) -> dict[str, int]:
    """Resolve a subcategory name or id without any network call."""
    key = value.strip().lower()
    if key in REMOVED_L2_NAMES:
        raise UnknownSubcategoryError(
            f"Subcategory {value!r} no longer exists; {REMOVED_L2_NAMES[key]}"
        )
    tree = get_categories(site, cache_dir=cache_dir)
    options = tree["ambiguous"].get(key)
    if options:
        raise UnknownSubcategoryError(
            f"Subcategory {value!r} is ambiguous; use one of: "
            + ", ".join(repr(o) for o in options)
            + ", or the numeric id."
        )
    found = resolve_subcategory(tree, value)
    if found is None:
        raise UnknownSubcategoryError(
            f"Unknown subcategory: {value}. Use list_categories(category=...) to see the options."
        )
    return found


def get_subcategories(
    site: str,
    parent: int,
    *,
    parent_name: str | None = None,
    cache_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """One row per subcategory of `parent`: canonical name, id and aliases.

    Refreshes this one main category live (cached for a week); falls back to
    the snapshot, then to the curated aliases.
    """
    path = _parent_cache_path(site, parent, cache_dir)
    entries = _read_parent_cache(path)
    if entries is None:
        entries = fetch_subcategories(site, parent)
        if entries is not None:
            _write_cache(path, entries)
    if entries is None:
        entries = [e for e in _base(site)["entries"] if e["parent"] == parent]

    by_id: dict[int, list[str]] = {}
    for e in entries:
        names = by_id.setdefault(e["id"], [e["full"]])
        if parent_name:
            names.append(_qualified(e["full"], parent_name))
    for name, info in L2_CATEGORIES.items():
        if info["parent"] == parent and info["id"] in by_id and name not in by_id[info["id"]]:
            by_id[info["id"]].append(name)

    suffix = f" ({parent_name})" if parent_name else None
    rows = []
    for cat_id, names in by_id.items():
        plain = [n for n in names if not (suffix and n.endswith(suffix))]
        canonical = max(plain or names, key=len)
        aliases = sorted(n for n in set(names) if n != canonical)
        rows.append({"name": canonical, "id": cat_id, "aliases": aliases})
    return sorted(rows, key=lambda r: r["name"])
