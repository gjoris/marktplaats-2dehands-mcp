"""MCP server exposing tools for marktplaats.nl and 2dehands.be."""

from string import capwords
from typing import Any

import requests
from mcp.server.fastmcp import FastMCP

from . import auth as auth_mod
from . import saved_searches as ss
from .account import AccountError, NotAuthenticatedError
from .account import (
    get_unread_counts as _get_unread_counts,
    list_bid_favorites as _list_bid_favorites,
    list_conversations as _list_conversations,
    list_favorites as _list_favorites,
    list_my_listings as _list_my_listings,
    list_native_saved_searches as _list_native_saved_searches,
)
from .api import REQUEST_HEADERS, REQUEST_TIMEOUT, SearchError, build_search_params, search
from .category_fetcher import (
    UnknownSubcategoryError,
    get_main_categories,
    get_subcategories,
    lookup_subcategory,
)
from .categories import L2_CATEGORIES
from .formatting import format_listing
from .listing import fetch_listing_details
from .sites import SITES, listing_url, seller_url

mcp = FastMCP("marktplaats-2dehands")


def _make_listings(site: str, raw_listings: list[dict]) -> list[dict]:
    return [
        format_listing(l, listing_url(site, l.get("itemId", "")))
        for l in raw_listings
    ]


def _filter_by_seller_type(listings: list[dict], seller_type: str) -> list[dict]:
    st = seller_type.lower()
    if st in ("business", "zakelijk"):
        return [l for l in listings if l["seller"]["type"] == "business"]
    if st in ("private", "particulier"):
        return [l for l in listings if l["seller"]["type"] == "private"]
    return listings


@mcp.tool()
def search_listings(
    site: str = "marktplaats",
    query: str = "",
    category: str | None = None,
    subcategory: str | None = None,
    zip_code: str = "",
    distance_km: int = 1000,
    price_from: int | None = None,
    price_to: int | None = None,
    condition: str | None = None,
    seller_type: str | None = None,
    sort_by: str = "optimized",
    sort_order: str = "asc",
    limit: int = 10,
    offset: int = 0,
    offered_since_days: int | None = None,
    attribute_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Search for listings on marktplaats.nl or 2dehands.be.

    Args:
        site: "marktplaats" (NL, default) or "2dehands" (BE).
        query: Search query text (required if no category specified).
        category: Main category name (e.g., "computers en software").
        subcategory: Subcategory name or numeric id (e.g., "processors", "laptops",
            "343"). See list_categories(category=...) for the names.
        zip_code: Postal code for distance filtering. NL: "1016LV". BE: "2000".
        distance_km: Maximum distance in km (default 1000). Requires zip_code.
        price_from / price_to: Price range in euros.
        condition: "new", "as_good_as_new", "used", "refurbished", "not_working".
        seller_type: "business" / "zakelijk" or "private" / "particulier".
        sort_by: "date", "price", "optimized", "location".
        sort_order: "asc" or "desc".
        limit: 1-100 (default 10).
        offset: Pagination offset.
        offered_since_days: Only show items posted within the last N days.
        attribute_ids: Category-specific filter IDs (use get_category_filters).

    Returns:
        Dict with total_count, returned_count, listings, optional next_offset.
    """
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}. Use 'marktplaats' or '2dehands'."}
    if not query and not category and not subcategory:
        return {"error": "Provide a query, category, or subcategory."}

    try:
        params = build_search_params(
            site=site,
            query=query,
            category=category,
            subcategory=subcategory,
            zip_code=zip_code,
            distance_km=distance_km,
            price_from=price_from,
            price_to=price_to,
            condition=condition,
            sort_by=sort_by,
            sort_order=sort_order,
            limit=limit,
            offset=offset,
            offered_since_days=offered_since_days,
            attribute_ids=attribute_ids,
        )
        data = search(site, params)
    except SearchError as e:
        return {"error": str(e)}

    listings = _make_listings(site, data.get("listings", []))
    if seller_type:
        listings = _filter_by_seller_type(listings, seller_type)

    total_count = data.get("totalResultCount", 0)

    result: dict[str, Any] = {
        "site": site,
        "total_count": total_count,
        "returned_count": len(listings),
        "offset": offset,
        "listings": listings,
    }
    if not zip_code:
        result["note"] = "Provide zip_code to enable distance filtering."
    if offset + len(listings) < total_count:
        result["next_offset"] = offset + len(listings)
    return result


@mcp.tool()
def get_listing_details(listing_id: str, site: str = "marktplaats") -> dict[str, Any]:
    """Fetch a listing page and return title, price, description, images, stats.

    Args:
        listing_id: e.g. "m2340580395" (the 'm' prefix is added if missing).
        site: "marktplaats" or "2dehands".
    """
    return fetch_listing_details(site, listing_id)


@mcp.tool()
def get_seller_info(seller_id: int, site: str = "marktplaats") -> dict[str, Any]:
    """Fetch a seller profile (verification status, payment method, reviews).

    Note: the endpoint does not return seller name/id — those are available
    from the listing response. It only exposes verification flags, the
    accepted payment method, and aggregated review stats.
    """
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}."}
    if not seller_id:
        return {"error": "Provide a seller_id."}

    try:
        response = requests.get(
            f"{seller_url(site)}/{seller_id}",
            headers=REQUEST_HEADERS,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as e:
        return {"error": f"Request failed: {e}"}
    except ValueError:
        return {"error": "Invalid response"}

    reviews = data.get("reviews") or []
    review_summary = reviews[0] if reviews else {}

    return {
        "id": seller_id,
        "site": site,
        "is_business_verified": data.get("smbVerified", False),
        "verification": {
            "bank_account": data.get("bankAccount", False),
            "identification": data.get("identification", False),
            "phone_number": data.get("phoneNumber", False),
        },
        "payment_method": (data.get("paymentMethod") or {}).get("name"),
        "average_score": review_summary.get("averageScore"),
        "number_of_reviews": review_summary.get("numberOfReviews", 0),
    }


@mcp.tool()
def list_categories(site: str = "marktplaats", category: str | None = None) -> dict[str, Any]:
    """List the main categories, or the subcategories of one main category.

    Args:
        site: "marktplaats" (NL, default) or "2dehands" (BE).
        category: Main category name. When given, returns all its live
            subcategories (there are ~2000 in total, so they are listed per
            main category).

    Same IDs work on both marktplaats.nl and 2dehands.be.
    """
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}. Use 'marktplaats' or '2dehands'."}
    l1 = get_main_categories(site)
    if category is None:
        return {
            "main_categories": [
                {"name": capwords(name), "id": id_} for name, id_ in sorted(l1.items())
            ],
            "subcategories": [
                {"name": capwords(name), "id": info["id"], "parent_id": info["parent"]}
                for name, info in sorted(L2_CATEGORIES.items())
            ],
            "note": (
                "Use category names (not IDs) in search_listings. The subcategories "
                "above are common shortcuts; call list_categories with "
                "category=<name> to see all subcategories of a main category."
            ),
        }

    cat = category.strip().lower()
    if cat not in l1:
        return {"error": f"Unknown category: {category}"}
    parent = l1[cat]
    return {
        "category": {"name": capwords(cat), "id": parent},
        "subcategories": [
            {
                "name": capwords(row["name"]),
                "id": row["id"],
                "parent_id": parent,
                "aliases": row["aliases"],
            }
            for row in get_subcategories(site, parent, parent_name=cat)
        ],
        "note": "Pass a subcategory name or its numeric id as `subcategory` in search_listings.",
    }


@mcp.tool()
def get_category_filters(
    category: str | None = None,
    subcategory: str | None = None,
    site: str = "marktplaats",
) -> dict[str, Any]:
    """Discover the attribute filters available within a category."""
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}."}
    if not category and not subcategory:
        return {"error": "Provide a category or subcategory."}

    params: dict[str, Any] = {"limit": "1", "query": ""}
    if subcategory:
        try:
            sub = lookup_subcategory(site, subcategory)
        except UnknownSubcategoryError as e:
            return {"error": str(e)}
        params["l2CategoryIds"] = str(sub["id"])
        params["l1CategoryId"] = str(sub["parent"])
    else:
        # Both-None already returned above; subcategory is falsy here, so
        # category must be truthy.
        assert category is not None
        cat = category.lower()
        l1 = get_main_categories(site)
        if cat not in l1:
            return {"error": f"Unknown category: {category}"}
        params["l1CategoryId"] = str(l1[cat])

    try:
        data = search(site, params)
    except SearchError as e:
        return {"error": str(e)}

    filters: dict[str, list[dict]] = {}
    skip_keys = {"PriceCents", "RelevantCategories", "offeredSince"}
    for facet in data.get("facets", []):
        if facet.get("key") in skip_keys:
            continue
        label = facet.get("label", facet.get("key"))
        options = []
        for attr in facet.get("attributeGroup") or []:
            attr_id = attr.get("attributeValueId")
            if attr_id is not None:
                options.append({
                    "name": attr.get("attributeValueLabel") or attr.get("attributeValueKey"),
                    "id": attr_id,
                    "count": attr.get("histogramCount", 0),
                })
        if options:
            filters[label] = options

    return {
        "site": site,
        "category": subcategory or category,
        "filters": filters,
        "usage": "Pass selected ids via 'attribute_ids' on search_listings.",
    }


@mcp.tool()
def save_search(name: str, params: dict[str, Any]) -> dict[str, Any]:
    """Persist a search so it can be re-run via check_saved_search.

    Args:
        name: Identifier for the saved search (e.g. "trek-bike-antwerp").
        params: Same kwargs as search_listings (must include 'site').

    On creation, seen_ids is empty — the first check_saved_search call will
    return all current matches. To suppress that backfill, call check
    immediately after saving.
    """
    if "site" not in params:
        return {"error": "params must include 'site'."}
    return ss.save_search(name, params)


@mcp.tool()
def list_saved_searches() -> dict[str, Any]:
    """List all persisted searches."""
    return {"searches": ss.list_searches()}


@mcp.tool()
def delete_saved_search(name: str) -> dict[str, Any]:
    """Remove a persisted search."""
    return {"name": name, "deleted": ss.delete_search(name)}


@mcp.tool()
def check_saved_search(name: str, mark_seen: bool = True) -> dict[str, Any]:
    """Re-run a saved search and return only listings not seen before.

    Args:
        name: The saved search name.
        mark_seen: If True (default), record the returned IDs as seen so
            the next call returns only newer ones. Set False for a dry-run.
    """
    entry = ss.get_search(name)
    if entry is None:
        return {"error": f"No saved search named {name!r}"}

    params = dict(entry["params"])
    site = params.get("site")
    if site not in SITES:
        return {"error": f"Saved search has unknown site: {site!r}"}

    # Force a manageable limit for monitoring; user can override via params.
    params.setdefault("limit", 50)
    params.setdefault("sort_by", "date")
    params.setdefault("sort_order", "desc")

    result = search_listings(**params)
    if "error" in result:
        return result

    listings = result["listings"]
    seen_ids = set(entry.get("seen_ids", []))
    new_listings = [l for l in listings if l.get("id") not in seen_ids]

    if mark_seen:
        ss.record_check(name, [l["id"] for l in listings if l.get("id")])

    return {
        "name": name,
        "site": site,
        "checked_count": len(listings),
        "new_count": len(new_listings),
        "new_listings": new_listings,
        "first_check": entry.get("last_checked_at") is None,
    }


def _account_call(fn, *args, **kwargs) -> dict[str, Any]:
    try:
        return {"data": fn(*args, **kwargs)}
    except NotAuthenticatedError as e:
        return {"error": str(e), "needs_auth": True}
    except AccountError as e:
        return {"error": str(e)}


@mcp.tool()
def auth_status(site: str = "marktplaats") -> dict[str, Any]:
    """Check whether a saved login session exists for the given site.

    Returns {"authenticated": bool, "site": str}. Use auth_setup to log in
    if False.
    """
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}."}
    return {"authenticated": auth_mod.is_authenticated(site), "site": site}


@mcp.tool()
def auth_setup(site: str = "marktplaats") -> dict[str, Any]:
    """Open a browser window so the user can log in once.

    Requires the [auth] extra (Playwright + Chromium). After login, the
    session cookies are stored at
    ~/.local/share/marktplaats-2dehands-mcp/auth/storage_state_<site>.json
    and reused for all subsequent authenticated tool calls.

    The flow:
      1. A Chromium window opens on the homepage.
      2. The user clicks "Inloggen" / "Aanmelden" and completes the login.
      3. The user runs `touch ~/.local/share/marktplaats-2dehands-mcp/auth/done_<site>`
         in any terminal to confirm.
      4. The session is captured and saved.
    """
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}."}
    try:
        path = auth_mod.run_login_flow(site)
    except ImportError as e:
        return {"error": str(e), "needs_auth_extra": True}
    except TimeoutError as e:
        return {"error": str(e)}
    return {"site": site, "authenticated": True, "storage_state_path": str(path)}


@mcp.tool()
def auth_logout(site: str = "marktplaats") -> dict[str, Any]:
    """Delete the saved session for the given site."""
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}."}
    return {"site": site, "removed": auth_mod.clear_session(site)}


@mcp.tool()
def get_unread_counts(site: str = "marktplaats") -> dict[str, Any]:
    """Return unread message and notification counts for the logged-in user."""
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}."}
    return _account_call(_get_unread_counts, site)


@mcp.tool()
def list_my_messages(
    site: str = "marktplaats", limit: int = 20, offset: int = 0
) -> dict[str, Any]:
    """List inbox conversations for the logged-in user, newest first."""
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}."}
    return _account_call(_list_conversations, site, limit, offset)


@mcp.tool()
def list_my_listings(
    site: str = "marktplaats",
    batch_number: int = 1,
    batch_size: int = 20,
    query: str = "",
) -> dict[str, Any]:
    """List the user's own active advertisements with optional query filter."""
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}."}
    return _account_call(_list_my_listings, site, batch_number, batch_size, query)


@mcp.tool()
def list_my_favorites(site: str = "marktplaats", batch_number: int = 1) -> dict[str, Any]:
    """List the user's favorited listings."""
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}."}
    return _account_call(_list_favorites, site, batch_number)


@mcp.tool()
def list_my_bids(site: str = "marktplaats") -> dict[str, Any]:
    """List items the user has placed bids on."""
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}."}
    return _account_call(_list_bid_favorites, site)


@mcp.tool()
def list_native_saved_searches(site: str = "marktplaats") -> dict[str, Any]:
    """List the user's saved searches stored on their marktplaats account.

    This is distinct from the on-disk saved_searches managed by save_search /
    list_saved_searches — those are local to this MCP server.
    """
    if site not in SITES:
        return {"error": f"Unknown site: {site!r}."}
    return _account_call(_list_native_saved_searches, site)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
