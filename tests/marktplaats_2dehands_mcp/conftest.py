"""Shared fixtures for the marktplaats-2dehands-mcp test suite."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import responses

from marktplaats_2dehands_mcp import categories, category_fetcher


# A small, deterministic stand-in for the bundled snapshot.
TEST_SNAPSHOT: dict[str, Any] = {
    "l1": dict(categories.L1_CATEGORIES),
    "entries": [
        {"full": "windows laptops", "short": "windows laptops", "id": 339, "parent": 322},
        {"full": "desktop pc's", "short": "desktop pc's", "id": 328, "parent": 322},
        {"full": "processors", "short": "processors", "id": 343, "parent": 322},
        {"full": "scanners", "short": "scanners", "id": 3016, "parent": 322},
        {"full": "scanners", "short": "scanners", "id": 2701, "parent": 820},
        {"full": "fietsen | dames | damesfietsen", "short": "damesfietsen", "id": 447, "parent": 445},
    ],
    "generated": "2026-12-27",
}


@pytest.fixture(autouse=True)
def _isolated_categories(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deterministic category data: a temp cache dir, the test snapshot, and
    no category HTTP (every live refresh sees "API unavailable").

    test_category_fetcher restores the real network layer and mocks HTTP
    with `responses` instead.
    """
    cache_dir = tmp_path_factory.mktemp("category_cache")
    monkeypatch.setattr(category_fetcher, "DEFAULT_CACHE_DIR", cache_dir)
    monkeypatch.setattr(category_fetcher, "_load_snapshot", lambda site: TEST_SNAPSHOT)
    monkeypatch.setattr(category_fetcher, "_get_options", lambda *a, **kw: None)
    monkeypatch.setattr(category_fetcher, "_LIVE", {})


@pytest.fixture
def state_path(tmp_path: Path) -> Path:
    """A clean JSON state file path for saved-search tests."""
    return tmp_path / "saved_searches.json"


@pytest.fixture
def state_dir_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Override MARKTPLAATS_2DEHANDS_STATE_DIR for the test."""
    monkeypatch.setenv("MARKTPLAATS_2DEHANDS_STATE_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def mocked_responses() -> Any:
    """Activate the `responses` mock so any requests-call must be registered."""
    with responses.RequestsMock() as rsps:
        yield rsps


@pytest.fixture
def listing_factory():
    """Build a minimally-shaped listing dict matching the Adevinta API."""

    def _build(**overrides: Any) -> dict[str, Any]:
        base = {
            "itemId": "m1",
            "title": "Test item",
            "description": "Description",
            "priceInfo": {"priceType": "FIXED", "priceCents": 1000},
            "location": {"cityName": "Amsterdam", "distanceMeters": 5000},
            "sellerInformation": {
                "sellerId": 100,
                "sellerName": "alice",
                "isVerified": False,
            },
            "traits": [],
            "attributes": [],
            "pictures": [{"mediumUrl": "//example.com/img.jpg"}],
            "date": "Vandaag",
        }
        base.update(overrides)
        return base

    return _build


@pytest.fixture
def search_response_factory(listing_factory):
    """Build a minimal /lrp/api/search JSON response."""

    def _build(
        listings: list[dict[str, Any]] | None = None,
        total: int = 0,
        facets: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        listings = listings if listings is not None else []
        return {
            "listings": listings,
            "totalResultCount": total or len(listings),
            "facets": facets or [],
            "categoriesById": {},
            "attributeHierarchy": {},
            "alternativeLocales": [],
            "correlationId": "test",
            "hasErrors": False,
            "hubPage": False,
            "isSearchSaved": False,
        }

    return _build


@pytest.fixture
def write_state(state_path: Path):
    """Helper that writes a saved-searches state file directly."""

    def _write(data: dict[str, Any]) -> Path:
        state_path.write_text(json.dumps(data), encoding="utf-8")
        return state_path

    return _write
