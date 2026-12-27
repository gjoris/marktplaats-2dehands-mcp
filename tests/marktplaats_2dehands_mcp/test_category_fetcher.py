"""Tests for category resolution: bundled snapshot, live per-category refresh, fallback."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
import responses
from responses import matchers

from marktplaats_2dehands_mcp import categories, category_fetcher
from marktplaats_2dehands_mcp.sites import SITES

# Captured before the conftest autouse fixture swaps them out.
_REAL_GET_OPTIONS = category_fetcher._get_options
_REAL_LOAD_SNAPSHOT = category_fetcher._load_snapshot

URL = "https://www.marktplaats.nl/lrp/api/search"

SNAPSHOT = {
    "l1": {"computers en software": 322, "auto-onderdelen": 2600},
    "entries": [
        {"full": "processors", "short": "processors", "id": 343, "parent": 322},
        {"full": "windows laptops", "short": "windows laptops", "id": 339, "parent": 322},
        {"full": "scanners", "short": "scanners", "id": 10, "parent": 322},
        {"full": "scanners", "short": "scanners", "id": 20, "parent": 2600},
        {"full": "auto-onderdelen | remmen", "short": "remmen", "id": 2601, "parent": 2600},
    ],
    "generated": "2026-12-27",
}


@pytest.fixture(autouse=True)
def _real_network_layer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the conftest network stub: these tests mock HTTP with `responses`."""
    monkeypatch.setattr(category_fetcher, "_get_options", _REAL_GET_OPTIONS)
    monkeypatch.setattr(category_fetcher, "_load_snapshot", lambda site: SNAPSHOT)


@pytest.fixture
def cache_dir(tmp_path: Path) -> Path:
    return tmp_path / "cache"


def _options(parent: int, *children: tuple[int, str, str]) -> dict:
    opts = [{"fullName": "Parent", "id": parent}]
    for cat_id, full, short in children:
        opts.append({"fullName": full, "name": short, "id": cat_id, "parentId": parent})
    return {"searchCategoryOptions": opts}


def _add(mocked, parent: int | None = None, **kwargs):
    match = []
    if parent is not None:
        match = [matchers.query_param_matcher({"l1CategoryId": str(parent)}, strict_match=False)]
    mocked.add(responses.GET, URL, match=match, **kwargs)


def _write_parent_cache(cache_dir: Path, parent: int, entries, age: float = 0) -> Path:
    path = category_fetcher._parent_cache_path("marktplaats", parent, cache_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries), encoding="utf-8")
    if age:
        t = time.time() - age
        os.utime(path, (t, t))
    return path


# --- shipped snapshot ----------------------------------------------------------


@pytest.mark.parametrize("site", list(SITES))
class TestShippedSnapshot:
    @pytest.fixture(autouse=True)
    def _real_snapshot(self, monkeypatch: pytest.MonkeyPatch):
        _REAL_LOAD_SNAPSHOT.cache_clear()
        monkeypatch.setattr(category_fetcher, "_load_snapshot", _REAL_LOAD_SNAPSHOT)

    def test_parses_and_is_plausible(self, site: str):
        snap = category_fetcher._load_snapshot(site)
        assert snap is not None
        assert len(snap["l1"]) >= 30
        assert len(snap["entries"]) >= 1500
        assert snap["generated"]

    def test_every_entry_has_a_known_parent(self, site: str):
        snap = category_fetcher._load_snapshot(site)
        parents = set(snap["l1"].values())
        assert all(e["parent"] in parents for e in snap["entries"])

    def test_curated_aliases_exist_in_snapshot(self, site: str):
        """Catches the curated list going stale again (issue #18)."""
        snap = category_fetcher._load_snapshot(site)
        live = {(e["id"], e["parent"]) for e in snap["entries"]}
        for name, info in categories.L2_CATEGORIES.items():
            assert (info["id"], info["parent"]) in live, name


class TestLoadSnapshot:
    def test_missing_file(self):
        assert category_fetcher._read_snapshot_text("no-such-site") is None

    def test_missing_text_gives_none(self, monkeypatch):
        _REAL_LOAD_SNAPSHOT.cache_clear()
        monkeypatch.setattr(category_fetcher, "_read_snapshot_text", lambda site: None)
        assert _REAL_LOAD_SNAPSHOT("x") is None
        _REAL_LOAD_SNAPSHOT.cache_clear()

    def test_invalid_json_gives_none(self, monkeypatch):
        _REAL_LOAD_SNAPSHOT.cache_clear()
        monkeypatch.setattr(category_fetcher, "_read_snapshot_text", lambda site: "not json")
        assert _REAL_LOAD_SNAPSHOT("y") is None
        _REAL_LOAD_SNAPSHOT.cache_clear()

    @pytest.mark.parametrize(
        "data",
        [
            [],
            {"l1": [], "entries": [[1, 2, "a", None]]},
            {"l1": {"a": 1}, "entries": []},
            {"l1": {"a": "1"}, "entries": [[1, 1, "a", None]]},
            {"l1": {"a": 1}, "entries": [[1, 1, "a"]]},
            {"l1": {"a": 1}, "entries": [["1", 1, "a", None]]},
            {"l1": {"a": 1}, "entries": [[1, 1, "a", 5]]},
        ],
    )
    def test_rejects_malformed(self, data):
        assert category_fetcher._parse_snapshot(data) is None

    def test_payload_round_trip(self):
        payload = category_fetcher.snapshot_payload(
            "marktplaats", SNAPSHOT["l1"], SNAPSHOT["entries"], "2026-12-27"
        )
        assert payload["entries"][0] == [10, 322, "scanners", "scanners"]  # sorted by id
        parsed = category_fetcher._parse_snapshot(json.loads(json.dumps(payload)))
        assert parsed["generated"] == "2026-12-27"
        assert sorted(e["id"] for e in parsed["entries"]) == [10, 20, 339, 343, 2601]

    def test_without_snapshot_falls_back_to_curated(self, monkeypatch):
        monkeypatch.setattr(category_fetcher, "_load_snapshot", lambda site: None)
        assert category_fetcher.get_main_categories("marktplaats") == dict(categories.L1_CATEGORIES)
        assert category_fetcher.lookup_subcategory("marktplaats", "bmw") == {"id": 96, "parent": 91}


# --- lookups -------------------------------------------------------------------


class TestGetCategories:
    def test_main_categories_come_from_snapshot(self):
        assert category_fetcher.get_main_categories("marktplaats") == SNAPSHOT["l1"]

    def test_tree_from_snapshot(self, cache_dir: Path):
        tree = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert tree["l2"]["processors"] == {"id": 343, "parent": 322}
        assert tree["l2"]["remmen"] == {"id": 2601, "parent": 2600}  # unique short name
        assert tree["l2"]["laptops"] == {"id": 339, "parent": 322}  # curated alias
        assert "scanners" not in tree["l2"]
        assert tree["ambiguous"]["scanners"] == [
            "scanners (auto-onderdelen)",
            "scanners (computers en software)",
        ]

    def test_fresh_live_cache_replaces_that_parent(self, cache_dir: Path):
        _write_parent_cache(cache_dir, 322, [{"full": "gpu's", "short": None, "id": 9, "parent": 322}])
        tree = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert tree["l2"]["gpu's"] == {"id": 9, "parent": 322}
        assert "processors" not in tree["l2"]
        assert tree["l2"]["remmen"] == {"id": 2601, "parent": 2600}

    @pytest.mark.parametrize(
        "content",
        ["not json", "[]", "{}", '[{"full": "x"}]', '[{"full": "x", "short": null, "id": "1", "parent": 322}]'],
    )
    def test_malformed_live_cache_is_ignored(self, cache_dir: Path, content: str):
        path = category_fetcher._parent_cache_path("marktplaats", 322, cache_dir)
        path.parent.mkdir(parents=True)
        path.write_text(content)
        tree = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert tree["l2"]["processors"] == {"id": 343, "parent": 322}

    def test_expired_live_cache_is_ignored(self, cache_dir: Path):
        _write_parent_cache(
            cache_dir,
            322,
            [{"full": "gpu's", "short": None, "id": 9, "parent": 322}],
            age=category_fetcher.CATEGORY_CACHE_TTL_SECONDS + 60,
        )
        tree = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert "gpu's" not in tree["l2"]

    def test_unknown_parent_name_is_qualified_by_id(self):
        l2, _ = category_fetcher._build_l2(
            [{"full": "x", "short": None, "id": 1, "parent": 77}], {}
        )
        assert l2["x (77)"] == {"id": 1, "parent": 77}


class TestLookupSubcategory:
    def test_by_name_and_case(self, cache_dir: Path):
        assert category_fetcher.lookup_subcategory("marktplaats", " Processors ", cache_dir=cache_dir) == {
            "id": 343,
            "parent": 322,
        }

    def test_by_numeric_id(self, cache_dir: Path):
        assert category_fetcher.lookup_subcategory("marktplaats", "2601", cache_dir=cache_dir) == {
            "id": 2601,
            "parent": 2600,
        }

    def test_qualified_name(self, cache_dir: Path):
        info = category_fetcher.lookup_subcategory(
            "marktplaats", "Scanners (Auto-onderdelen)", cache_dir=cache_dir
        )
        assert info == {"id": 20, "parent": 2600}

    def test_ambiguous_name_lists_options(self, cache_dir: Path):
        with pytest.raises(category_fetcher.UnknownSubcategoryError, match=r"ambiguous.*auto-onderdelen"):
            category_fetcher.lookup_subcategory("marktplaats", "scanners", cache_dir=cache_dir)

    @pytest.mark.parametrize("name", ["tablets", "Mobiele telefoons"])
    def test_removed_legacy_names_explain_alternatives(self, cache_dir: Path, name: str):
        with pytest.raises(category_fetcher.UnknownSubcategoryError, match="no longer"):
            category_fetcher.lookup_subcategory("marktplaats", name, cache_dir=cache_dir)

    @pytest.mark.parametrize("value", ["phantom", "1", "²"])
    def test_unknown(self, cache_dir: Path, value: str):
        with pytest.raises(category_fetcher.UnknownSubcategoryError, match="Unknown subcategory"):
            category_fetcher.lookup_subcategory("marktplaats", value, cache_dir=cache_dir)

    def test_live_name_beats_curated_alias(self, cache_dir: Path):
        _write_parent_cache(cache_dir, 322, [{"full": "laptops", "short": None, "id": 999, "parent": 322}])
        info = category_fetcher.lookup_subcategory("marktplaats", "laptops", cache_dir=cache_dir)
        assert info == {"id": 999, "parent": 322}

    def test_makes_no_http_calls(self, cache_dir: Path):
        with responses.RequestsMock():  # any request would raise
            category_fetcher.lookup_subcategory("marktplaats", "processors", cache_dir=cache_dir)


class TestGetSubcategories:
    def test_live_refresh_is_cached(self, cache_dir: Path, mocked_responses):
        _add(mocked_responses, 322, json=_options(322, (343, "Processors", "Processors"), (339, "Windows Laptops", "Windows Laptops")))
        rows = category_fetcher.get_subcategories(
            "marktplaats", 322, parent_name="computers en software", cache_dir=cache_dir
        )
        assert {"name": "processors", "id": 343, "aliases": ["processors (computers en software)"]} in rows
        assert {
            "name": "windows laptops",
            "id": 339,
            "aliases": ["laptops", "windows laptops (computers en software)"],
        } in rows
        category_fetcher.get_subcategories("marktplaats", 322, cache_dir=cache_dir)
        assert len(mocked_responses.calls) == 1

    def test_live_refresh_feeds_lookups(self, cache_dir: Path, mocked_responses):
        _add(mocked_responses, 322, json=_options(322, (9, "GPU's", "GPU's")))
        category_fetcher.get_subcategories("marktplaats", 322, cache_dir=cache_dir)
        assert category_fetcher.lookup_subcategory("marktplaats", "gpu's", cache_dir=cache_dir) == {
            "id": 9,
            "parent": 322,
        }

    def test_failure_falls_back_to_snapshot_and_is_not_cached(self, cache_dir: Path, mocked_responses):
        _add(mocked_responses, 322, status=403)
        rows = category_fetcher.get_subcategories("marktplaats", 322, cache_dir=cache_dir)
        assert [r["id"] for r in rows] == [343, 10, 339]
        assert not category_fetcher._parent_cache_path("marktplaats", 322, cache_dir).exists()

    def test_ambiguous_names_are_listed_qualified(self, cache_dir: Path, mocked_responses):
        _add(mocked_responses, 2600, status=500)
        rows = category_fetcher.get_subcategories("marktplaats", 2600, cache_dir=cache_dir)
        assert rows == [
            {
                "name": "auto-onderdelen | remmen",
                "id": 2601,
                "aliases": ["auto-onderdelen | remmen (auto-onderdelen)", "remmen"],
            },
            {"name": "scanners (auto-onderdelen)", "id": 20, "aliases": []},
        ]

    def test_unknown_parent_falls_back_to_given_name(self, cache_dir: Path, mocked_responses):
        _add(mocked_responses, 77, json=_options(77, (1, "X", "X")))
        rows = category_fetcher.get_subcategories("marktplaats", 77, parent_name="zz", cache_dir=cache_dir)
        assert rows == [{"name": "x", "id": 1, "aliases": ["x (77)"]}]


# --- remote parsing --------------------------------------------------------------


class TestFetch:
    def test_main_categories_skip_children_and_malformed(self, mocked_responses):
        _add(mocked_responses, json={"searchCategoryOptions": [
            "x", {"fullName": None, "id": 1}, {"fullName": "Boeken", "id": "201"},
            {"fullName": "Laptops", "id": 339, "parentId": 322}, {"fullName": "Boeken", "id": 201},
        ]})
        assert category_fetcher.fetch_main_categories("marktplaats") == {"boeken": 201}

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"status": 500},
            {"body": "not json", "content_type": "application/json"},
            {"body": "null", "content_type": "application/json"},
            {"json": {"searchCategoryOptions": "broken"}},
            {"json": {"searchCategoryOptions": []}},
            {"json": {"searchCategoryOptions": [{"fullName": "Laptops", "id": 339, "parentId": 322}]}},
        ],
    )
    def test_main_categories_failures(self, mocked_responses, kwargs):
        _add(mocked_responses, **kwargs)
        assert category_fetcher.fetch_main_categories("marktplaats") is None

    def test_subcategories_filter_and_parse(self, mocked_responses):
        payload = _options(322, (343, "Processors", "Processors"))
        payload["searchCategoryOptions"] += [
            {"fullName": "Elsewhere", "id": 5, "parentId": 2600},
            {"fullName": "No short", "id": 8, "parentId": 322},
            "not a dict",
        ]
        _add(mocked_responses, 322, json=payload)
        assert category_fetcher.fetch_subcategories("marktplaats", 322) == [
            {"full": "processors", "short": "processors", "id": 343, "parent": 322},
            {"full": "no short", "short": None, "id": 8, "parent": 322},
        ]

    @pytest.mark.parametrize(
        "kwargs",
        [{"status": 403}, {"body": "[]", "content_type": "application/json"}, {"json": _options(322)}],
    )
    def test_subcategories_failures(self, mocked_responses, kwargs):
        _add(mocked_responses, 322, **kwargs)
        assert category_fetcher.fetch_subcategories("marktplaats", 322) is None


class TestCrawlSnapshot:
    def test_sequential_with_pause(self, mocked_responses):
        _add(mocked_responses, 322, json=_options(322, (343, "Processors", "Processors")))
        _add(mocked_responses, 2600, json=_options(2600, (2601, "Remmen", "Remmen")))
        _add(mocked_responses, json={"searchCategoryOptions": [
            {"fullName": "Computers en Software", "id": 322}, {"fullName": "Auto-onderdelen", "id": 2600},
        ]})
        sleeps: list[float] = []
        l1, entries = category_fetcher.crawl_snapshot("marktplaats", delay_seconds=1.5, sleep=sleeps.append)
        assert l1 == {"computers en software": 322, "auto-onderdelen": 2600}
        assert [e["id"] for e in entries] == [343, 2601]
        assert sleeps == [1.5, 1.5]

    def test_main_failure_raises(self, mocked_responses):
        _add(mocked_responses, status=403)
        with pytest.raises(RuntimeError, match="main categories"):
            category_fetcher.crawl_snapshot("marktplaats", sleep=lambda s: None)

    def test_any_subcategory_failure_raises(self, mocked_responses):
        _add(mocked_responses, 322, status=403)
        _add(mocked_responses, json={"searchCategoryOptions": [{"fullName": "Computers en Software", "id": 322}]})
        with pytest.raises(RuntimeError, match="computers en software"):
            category_fetcher.crawl_snapshot("marktplaats", sleep=lambda s: None)


# --- cache plumbing --------------------------------------------------------------


class TestCachePlumbing:
    def test_env_var_changes_default_cache_dir(self, monkeypatch, tmp_path: Path):
        # No importlib.reload: that would mint new exception classes that
        # modules which already imported the old ones no longer catch.
        monkeypatch.setenv("MARKTPLAATS_2DEHANDS_CACHE_DIR", str(tmp_path))
        assert category_fetcher._default_cache_dir() == tmp_path

    def test_default_without_env_var(self, monkeypatch):
        monkeypatch.delenv("MARKTPLAATS_2DEHANDS_CACHE_DIR", raising=False)
        assert category_fetcher._default_cache_dir() == Path.home() / ".cache" / "marktplaats-2dehands-mcp"

    def test_default_dir_is_resolved_at_call_time(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr(category_fetcher, "DEFAULT_CACHE_DIR", tmp_path)
        assert category_fetcher._parent_cache_path("marktplaats", 1, None).parent == tmp_path

    def test_write_leaves_no_temp_files(self, cache_dir: Path):
        path = cache_dir / "x.json"
        category_fetcher._write_cache(path, [1])
        assert [p.name for p in cache_dir.iterdir()] == ["x.json"]

    def test_failed_publish_removes_temp_file(self, cache_dir: Path, monkeypatch):
        def boom(*a, **kw):
            raise OSError("disk full")

        monkeypatch.setattr(category_fetcher.os, "replace", boom)
        category_fetcher._write_cache(cache_dir / "x.json", [1])
        assert list(cache_dir.iterdir()) == []

    def test_unwritable_dir_does_not_crash(self, cache_dir: Path, monkeypatch):
        def fail_mkdir(self, *args, **kwargs):
            raise OSError("read-only fs")

        monkeypatch.setattr(Path, "mkdir", fail_mkdir)
        category_fetcher._write_cache(cache_dir / "x.json", [1])
        assert not cache_dir.exists()


# --- review round on the snapshot design -------------------------------------


class TestReviewFindings:
    def test_partly_malformed_live_response_is_rejected(self, mocked_responses):
        payload = _options(322, (343, "Processors", "Processors"))
        payload["searchCategoryOptions"].append({"fullName": None, "id": 6, "parentId": 322})
        _add(mocked_responses, 322, json=payload)
        assert category_fetcher.fetch_subcategories("marktplaats", 322) is None

    def test_live_row_wins_by_id_after_a_move(self, cache_dir: Path):
        # Snapshot has 343 under 322; the live refresh of 2600 says it moved there.
        _write_parent_cache(cache_dir, 2600, [{"full": "processors", "short": None, "id": 343, "parent": 2600}])
        info = category_fetcher.lookup_subcategory("marktplaats", "343", cache_dir=cache_dir)
        assert info == {"id": 343, "parent": 2600}

    def test_listing_round_trips_through_search(self, cache_dir: Path, mocked_responses):
        _add(mocked_responses, 322, status=500)
        rows = category_fetcher.get_subcategories(
            "marktplaats", 322, parent_name="computers en software", cache_dir=cache_dir
        )
        for row in rows:
            for name in [row["name"], *row["aliases"]]:
                found = category_fetcher.lookup_subcategory("marktplaats", name, cache_dir=cache_dir)
                assert found["id"] == row["id"], name

    def test_ambiguous_row_is_listed_under_its_qualified_name(self, cache_dir: Path, mocked_responses):
        _add(mocked_responses, 322, status=500)
        rows = category_fetcher.get_subcategories(
            "marktplaats", 322, parent_name="computers en software", cache_dir=cache_dir
        )
        scanners = next(r for r in rows if r["id"] == 10)
        assert scanners["name"] == "scanners (computers en software)"
        assert "scanners" not in scanners["aliases"]

    def test_alias_shadowed_by_live_name_is_not_advertised(self, cache_dir: Path):
        _write_parent_cache(cache_dir, 322, [
            {"full": "windows laptops", "short": None, "id": 339, "parent": 322},
            {"full": "laptops", "short": None, "id": 999, "parent": 322},
        ])
        rows = category_fetcher.get_subcategories("marktplaats", 322, cache_dir=cache_dir)
        windows = next(r for r in rows if r["id"] == 339)
        assert "laptops" not in windows["aliases"]

    def test_same_name_twice_under_one_parent_stays_reachable_by_id(self, cache_dir: Path):
        _write_parent_cache(cache_dir, 322, [
            {"full": "twins", "short": None, "id": 1, "parent": 322},
            {"full": "twins", "short": None, "id": 2, "parent": 322},
        ])
        assert category_fetcher.lookup_subcategory("marktplaats", "2", cache_dir=cache_dir) == {"id": 2, "parent": 322}
        rows = category_fetcher.get_subcategories("marktplaats", 322, cache_dir=cache_dir)
        assert {"name": "2", "id": 2, "aliases": []} in rows

    def test_stray_files_in_cache_dir_are_ignored(self, cache_dir: Path):
        cache_dir.mkdir(parents=True)
        (cache_dir / f"subcategories-v{category_fetcher.CACHE_VERSION}-marktplaats-abc.json").write_text("[]")
        assert category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)["l2"]["processors"]

    def test_live_refresh_works_with_unwritable_cache(self, cache_dir: Path, mocked_responses, monkeypatch):
        _add(mocked_responses, 322, json=_options(322, (9, "GPU's", "GPU's")))
        monkeypatch.setattr(category_fetcher, "_write_cache", lambda path, data: None)
        category_fetcher.get_subcategories("marktplaats", 322, cache_dir=cache_dir)
        assert category_fetcher.lookup_subcategory("marktplaats", "9", cache_dir=cache_dir) == {"id": 9, "parent": 322}

    def test_cache_rows_must_match_the_parent_in_the_filename(self, cache_dir: Path):
        _write_parent_cache(cache_dir, 322, [{"full": "remmen", "short": None, "id": 2601, "parent": 2600}])
        tree = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert tree["l2"]["processors"] == {"id": 343, "parent": 322}  # cache ignored

    def test_invalid_utf8_cache_is_a_miss(self, cache_dir: Path):
        path = category_fetcher._parent_cache_path("marktplaats", 322, cache_dir)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\xff\xfe")
        assert category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)["l2"]["processors"]

    def test_invalid_utf8_snapshot_is_a_miss(self, monkeypatch):
        _REAL_LOAD_SNAPSHOT.cache_clear()

        def bad(site):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        monkeypatch.setattr(category_fetcher.resources, "files", lambda pkg: type("F", (), {"__truediv__": lambda s, o: s, "read_text": lambda s, encoding: bad(None)})())
        assert category_fetcher._read_snapshot_text("marktplaats") is None
        _REAL_LOAD_SNAPSHOT.cache_clear()

    def test_live_name_named_like_a_removed_alias_resolves(self, cache_dir: Path):
        _write_parent_cache(cache_dir, 322, [{"full": "tablets", "short": None, "id": 77, "parent": 322}])
        assert category_fetcher.lookup_subcategory("marktplaats", "tablets", cache_dir=cache_dir) == {"id": 77, "parent": 322}

    def test_unicode_decimal_id(self, cache_dir: Path):
        assert category_fetcher.lookup_subcategory("marktplaats", "３４３", cache_dir=cache_dir)["id"] == 343

    def test_huge_number_is_unknown_not_a_crash(self, cache_dir: Path):
        with pytest.raises(category_fetcher.UnknownSubcategoryError):
            category_fetcher.lookup_subcategory("marktplaats", "9" * 5000, cache_dir=cache_dir)


class TestSnapshotDiff:
    def test_counts_added_and_removed(self):
        old = [{"full": "a", "short": None, "id": 1, "parent": 9}, {"full": "b", "short": None, "id": 2, "parent": 9}]
        new = [{"full": "b", "short": None, "id": 2, "parent": 9}, {"full": "c", "short": None, "id": 3, "parent": 9}]
        assert category_fetcher.snapshot_diff(old, new) == {"added": 1, "removed": 1, "renamed": 0}

    def test_counts_renames(self):
        old = [{"full": "a", "short": None, "id": 1, "parent": 9}]
        new = [{"full": "z", "short": None, "id": 1, "parent": 9}]
        assert category_fetcher.snapshot_diff(old, new) == {"added": 0, "removed": 0, "renamed": 1}
