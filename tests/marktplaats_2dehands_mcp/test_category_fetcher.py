"""Tests for dynamic category resolution with on-disk cache and fallback."""

from __future__ import annotations

import importlib
import json
import os
import time
from pathlib import Path

import pytest
import responses
from responses import matchers

from marktplaats_2dehands_mcp import categories, category_fetcher


SAMPLE_API_PAYLOAD = {
    "searchCategoryOptions": [
        {"fullName": "Antiek en Kunst", "id": 1, "key": "antiek-en-kunst"},
        {"fullName": "Computers en Software", "id": 322, "key": "computers-en-software"},
        # A subcategory that should be skipped (has parentId).
        {
            "fullName": "Laptops",
            "id": 339,
            "key": "laptops",
            "parentId": 322,
            "parentKey": "computers-en-software",
        },
    ],
}


@pytest.fixture
def cache_dir(tmp_path: Path) -> Path:
    return tmp_path / "cache"


def _add_search_response(mocked_responses, site: str = "marktplaats", **kwargs):
    host = "www.marktplaats.nl" if site == "marktplaats" else "www.2dehands.be"
    mocked_responses.add(
        responses.GET,
        f"https://{host}/lrp/api/search",
        **kwargs,
    )


class TestCachePath:
    def test_per_site(self, cache_dir: Path):
        assert category_fetcher._cache_path("marktplaats", cache_dir).name == "categories-v2-marktplaats.json"
        assert category_fetcher._cache_path("2dehands", cache_dir).name == "categories-v2-2dehands.json"


class TestGetCategories:
    def test_cache_hit_skips_http(self, cache_dir: Path):
        path = cache_dir / "categories-v2-marktplaats.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"l1": {"foo": 1}, "l2": {}}
        path.write_text(json.dumps(payload), encoding="utf-8")

        with responses.RequestsMock():
            result = category_fetcher.get_categories(
                "marktplaats", cache_dir=cache_dir
            )
        assert result == payload

    def test_cache_miss_fetches_and_persists(
        self, cache_dir: Path, mocked_responses
    ):
        _add_search_response(mocked_responses, json=SAMPLE_API_PAYLOAD)

        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l1"]["antiek en kunst"] == 1
        assert result["l1"]["computers en software"] == 322
        # Subcategory must not appear in L1.
        assert "laptops" not in result["l1"]
        # L2 falls back to the curated map.
        assert result["l2"]["laptops"] == {"id": 339, "parent": 322}

        cached_path = cache_dir / "categories-v2-marktplaats.json"
        assert cached_path.exists()
        on_disk = json.loads(cached_path.read_text(encoding="utf-8"))
        assert on_disk["l1"]["antiek en kunst"] == 1

    def test_cache_stale_refetches(self, cache_dir: Path, mocked_responses):
        path = cache_dir / "categories-v2-marktplaats.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"l1": {"old": 999}, "l2": {}}), encoding="utf-8")
        old = time.time() - 30 * 86400
        os.utime(path, (old, old))

        _add_search_response(mocked_responses, json=SAMPLE_API_PAYLOAD)
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert "old" not in result["l1"]
        assert result["l1"]["antiek en kunst"] == 1

    def test_http_failure_falls_back(self, cache_dir: Path, mocked_responses):
        _add_search_response(mocked_responses, status=500)
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l1"] == dict(categories.L1_CATEGORIES)
        assert not (cache_dir / "categories-v2-marktplaats.json").exists()

    def test_malformed_json_falls_back(self, cache_dir: Path, mocked_responses):
        _add_search_response(
            mocked_responses,
            body="not json",
            status=200,
            content_type="application/json",
        )
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l1"] == dict(categories.L1_CATEGORIES)

    def test_pure_value_error_falls_back(self, monkeypatch, cache_dir: Path):
        class FakeResponse:
            def raise_for_status(self):
                pass

            def json(self):
                raise ValueError("boom")

        monkeypatch.setattr(
            "marktplaats_2dehands_mcp.category_fetcher.requests.get",
            lambda *a, **kw: FakeResponse(),
        )
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l1"] == dict(categories.L1_CATEGORIES)

    def test_missing_options_falls_back(self, cache_dir: Path, mocked_responses):
        _add_search_response(mocked_responses, json={"searchCategoryOptions": []})
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l1"] == dict(categories.L1_CATEGORIES)

    def test_options_not_a_list_falls_back(
        self, cache_dir: Path, mocked_responses
    ):
        _add_search_response(
            mocked_responses, json={"searchCategoryOptions": "broken"}
        )
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l1"] == dict(categories.L1_CATEGORIES)

    def test_options_with_only_subcategories_falls_back(
        self, cache_dir: Path, mocked_responses
    ):
        # Every entry has parentId — yields no L1, falls back.
        _add_search_response(
            mocked_responses,
            json={
                "searchCategoryOptions": [
                    {
                        "fullName": "Laptops",
                        "id": 339,
                        "parentId": 322,
                    }
                ]
            },
        )
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l1"] == dict(categories.L1_CATEGORIES)

    def test_skips_non_dict_and_malformed_entries(
        self, cache_dir: Path, mocked_responses
    ):
        _add_search_response(
            mocked_responses,
            json={
                "searchCategoryOptions": [
                    "not a dict",
                    {"fullName": None, "id": 5},
                    {"fullName": "Boeken", "id": "201"},  # id not int
                    {"fullName": "Boeken", "id": 201},
                ]
            },
        )
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l1"] == {"boeken": 201}

    def test_corrupt_cache_refetches(self, cache_dir: Path, mocked_responses):
        path = cache_dir / "categories-v2-marktplaats.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("not json", encoding="utf-8")

        _add_search_response(mocked_responses, json=SAMPLE_API_PAYLOAD)
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l1"]["antiek en kunst"] == 1

    def test_unwritable_cache_does_not_crash(
        self, cache_dir: Path, mocked_responses, monkeypatch
    ):
        _add_search_response(mocked_responses, json=SAMPLE_API_PAYLOAD)

        def fail_mkdir(self, *args, **kwargs):
            raise OSError("read-only fs")

        monkeypatch.setattr(Path, "mkdir", fail_mkdir)
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l1"]["antiek en kunst"] == 1


class TestEnvDirOverride:
    def test_env_var_changes_default_cache_dir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setenv("MARKTPLAATS_2DEHANDS_CACHE_DIR", str(tmp_path))
        reloaded = importlib.reload(category_fetcher)
        assert reloaded.DEFAULT_CACHE_DIR == tmp_path
        monkeypatch.delenv("MARKTPLAATS_2DEHANDS_CACHE_DIR", raising=False)
        importlib.reload(category_fetcher)


L1_ONLY_PAYLOAD = {
    "searchCategoryOptions": [
        {"fullName": "Computers en Software", "id": 322},
        {"fullName": "Auto-onderdelen", "id": 2600},
    ],
}


def _l2_payload(parent: int, *entries: tuple[int, str, str]) -> dict:
    options = [{"fullName": "parent", "id": parent}]
    for cat_id, full_name, name in entries:
        options.append(
            {"fullName": full_name, "name": name, "id": cat_id, "parentId": parent}
        )
    return {"searchCategoryOptions": options}


def _register_tree(mocked_responses, l2_by_parent: dict[int, dict | int]):
    """Register the L1 call plus one L2 call per parent (dict = JSON, int = status)."""
    url = "https://www.marktplaats.nl/lrp/api/search"
    for parent, body in l2_by_parent.items():
        kwargs = {"json": body} if isinstance(body, dict) else {"status": body}
        mocked_responses.add(
            responses.GET,
            url,
            match=[matchers.query_param_matcher({"l1CategoryId": str(parent)}, strict_match=False)],
            **kwargs,
        )
    mocked_responses.add(
        responses.GET,
        url,
        match=[matchers.query_param_matcher({"query": "*"}, strict_match=False)],
        json=L1_ONLY_PAYLOAD,
    )


class TestDynamicL2:
    def test_fetches_l2_tree_per_l1(self, cache_dir: Path, mocked_responses):
        _register_tree(
            mocked_responses,
            {
                322: _l2_payload(322, (343, "Processors", "Processors")),
                2600: _l2_payload(2600, (2601, "Auto-onderdelen | Remmen", "Remmen")),
            },
        )
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l2"]["processors"] == {"id": 343, "parent": 322}
        assert result["l2"]["auto-onderdelen | remmen"] == {"id": 2601, "parent": 2600}

    def test_unique_short_name_is_alias(self, cache_dir: Path, mocked_responses):
        _register_tree(
            mocked_responses,
            {
                322: _l2_payload(322),
                2600: _l2_payload(2600, (2601, "Auto-onderdelen | Remmen", "Remmen")),
            },
        )
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l2"]["remmen"] == {"id": 2601, "parent": 2600}

    def test_duplicate_names_get_parent_suffix(self, cache_dir: Path, mocked_responses):
        _register_tree(
            mocked_responses,
            {
                322: _l2_payload(322, (10, "Scanners", "Scanners")),
                2600: _l2_payload(2600, (20, "Scanners", "Scanners")),
            },
        )
        l2 = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)["l2"]
        assert "scanners" not in l2
        assert l2["scanners (computers en software)"] == {"id": 10, "parent": 322}
        assert l2["scanners (auto-onderdelen)"] == {"id": 20, "parent": 2600}

    def test_curated_aliases_are_kept(self, cache_dir: Path, mocked_responses):
        _register_tree(mocked_responses, {322: _l2_payload(322), 2600: _l2_payload(2600)})
        l2 = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)["l2"]
        assert l2["laptops"] == {"id": 339, "parent": 322}

    def test_live_name_wins_over_curated_alias(self, cache_dir: Path, mocked_responses):
        _register_tree(
            mocked_responses,
            {322: _l2_payload(322, (999, "Laptops", "Laptops")), 2600: _l2_payload(2600)},
        )
        l2 = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)["l2"]
        assert l2["laptops"] == {"id": 999, "parent": 322}

    def test_ignores_entries_of_other_parents_and_malformed(
        self, cache_dir: Path, mocked_responses
    ):
        payload = _l2_payload(322, (343, "Processors", "Processors"))
        payload["searchCategoryOptions"] += [
            {"fullName": "Elsewhere", "id": 5, "parentId": 2600},
            {"fullName": None, "id": 6, "parentId": 322},
            {"fullName": "Bad id", "id": "7", "parentId": 322},
            "not a dict",
        ]
        _register_tree(mocked_responses, {322: payload, 2600: {"searchCategoryOptions": "x"}})
        l2 = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)["l2"]
        assert l2["processors"] == {"id": 343, "parent": 322}
        assert "elsewhere" not in l2
        assert "bad id" not in l2

    def test_complete_tree_is_cached(self, cache_dir: Path, mocked_responses):
        _register_tree(mocked_responses, {322: _l2_payload(322), 2600: _l2_payload(2600)})
        category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert (cache_dir / "categories-v2-marktplaats.json").exists()

    def test_partial_failure_is_returned_but_not_cached(
        self, cache_dir: Path, mocked_responses
    ):
        _register_tree(
            mocked_responses,
            {322: _l2_payload(322, (343, "Processors", "Processors")), 2600: 500},
        )
        result = category_fetcher.get_categories("marktplaats", cache_dir=cache_dir)
        assert result["l2"]["processors"] == {"id": 343, "parent": 322}
        assert not (cache_dir / "categories-v2-marktplaats.json").exists()


class TestResolveSubcategory:
    CATS = {"l1": {}, "l2": {"processors": {"id": 343, "parent": 322}}}

    def test_by_name_case_insensitive(self):
        assert category_fetcher.resolve_subcategory(self.CATS, " Processors ") == {
            "id": 343,
            "parent": 322,
        }

    def test_by_numeric_id(self):
        assert category_fetcher.resolve_subcategory(self.CATS, "343") == {
            "id": 343,
            "parent": 322,
        }

    def test_unknown(self):
        assert category_fetcher.resolve_subcategory(self.CATS, "phantom") is None
        assert category_fetcher.resolve_subcategory(self.CATS, "1") is None
