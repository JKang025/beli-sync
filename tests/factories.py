"""Builders for Beli-shaped payloads and a mocked Beli backend.

Shapes follow docs/beli-endpoints.md: rankings arrive as `{results: [...]}`,
bookmarks as `{"<Category Display Name>": [...]}`, and both embed the same
full business object.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any

import httpx
import respx

from belisync.config import API_HOST, CATEGORY_LABELS, ONBOARD_HOST

ACCOUNT_UUID = "11111111-2222-3333-4444-555555555555"

# The bookmark envelope uses display names that differ from CATEGORY_LABELS.
BOOKMARK_DISPLAY_NAMES = {
    "RES": "Restaurants",
    "COF": "Coffee & Tea",
    "DES": "Ice Cream & Dessert",
    "BAR": "Bars",
    "BAK": "Bakeries",
}


def _unsigned_jwt(claims: dict[str, Any]) -> str:
    payload: str = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


def make_access_token(user_id: str = ACCOUNT_UUID) -> str:
    """An unsigned JWT with a `user_id` claim; the client never verifies signatures."""
    return _unsigned_jwt({"user_id": user_id, "token_type": "access"})


def make_refresh_token(expires_in_seconds: int = 7 * 24 * 3600) -> str:
    return _unsigned_jwt({"token_type": "refresh", "exp": int(time.time()) + expires_in_seconds})


def business(
    beli_id: int,
    name: str,
    *,
    place_id: str | None = None,
    city: str = "New York",
    borough: str | None = "Brooklyn",
    neighborhood: str | None = "Carroll Gardens",
    cuisines: list[str] | None = None,
    status: str = "OPERATIONAL",
    lat: float = 40.6795,
    lng: float = -73.9992,
) -> dict[str, Any]:
    return {
        "id": beli_id,
        "name": name,
        "place_id": place_id if place_id is not None else f"ChIJ_{beli_id}",
        "status": status,
        "city": city,
        "borough": borough,
        "neighborhood": neighborhood,
        "country": "United States",
        "lat": lat,
        "lng": lng,
        "tz": "America/New_York",
        "cuisines": cuisines if cuisines is not None else ["Pizza"],
        "price": 2,
        "price_key": "$",
        "website": "https://example.com",
        "phone_number": "+17185550100",
        "quick_link": f"https://beliapp.co/b/{beli_id}",
        "has_res_links": False,
        "businesshours_set": [
            {"id": 1, "business": beli_id, "open_day": 1, "open_time": "17:00:00",
             "close_day": 1, "close_time": "22:00:00", "created_dt": "2024-01-01T00:00:00Z"},
        ],
        "businessdistinction_set": [],
        "external_place_key": None,
    }


def ranking_row(
    ranking_id: int, venue: dict[str, Any], category: str, score: float,
    *, rated: str = "2026-03-01T12:00:00Z", visited: str = "2026-02-28",
) -> dict[str, Any]:
    return {
        "id": ranking_id,
        "business": venue,
        "category": category,
        "score": score,
        "value": score / 3.5,
        "created_dt": rated,
        "latest_visit_date": visited,
        "visit_dates": None,
        "user": ACCOUNT_UUID,
    }


def bookmark_row(
    bookmark_id: int, venue: dict[str, Any], category: str, *, when: str = "2026-04-01T09:00:00Z"
) -> dict[str, Any]:
    return {"id": bookmark_id, "business": venue, "category": category,
            "start_dt": when, "user": ACCOUNT_UUID}


def mock_beli(
    rankings: dict[str, list[dict[str, Any]]] | None = None,
    bookmarks: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, respx.Route]:
    """Register every endpoint a sync touches. Call inside an active respx mock.

    Categories absent from the dicts return empty lists, as a real account
    with no dessert ratings would.
    """
    rankings, bookmarks = rankings or {}, bookmarks or {}
    routes: dict[str, respx.Route] = {
        "login": respx.post(f"{ONBOARD_HOST}/api/token/").mock(
            return_value=httpx.Response(
                200, json={"access": make_access_token(), "refresh": make_refresh_token()}
            )
        ),
        "refresh": respx.post(f"{ONBOARD_HOST}/api/token/refresh/").mock(
            return_value=httpx.Response(200, json={"access": make_access_token()})
        ),
    }
    for category in CATEGORY_LABELS:
        routes[f"ranking_{category}"] = respx.get(
            f"{API_HOST}/api/get-ranking/", params={"category": category}
        ).mock(return_value=httpx.Response(200, json={"results": rankings.get(category, [])}))
        routes[f"bookmark_{category}"] = respx.get(
            f"{API_HOST}/api/get-bookmark/", params={"category": category}
        ).mock(return_value=httpx.Response(
            200, json={BOOKMARK_DISPLAY_NAMES[category]: bookmarks.get(category, [])}
        ))
    return routes


def sample_account() -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """A small but realistic account: overlaps, a closure, varied places."""
    lucali = business(10, "Lucali", cuisines=["Pizza", "Italian"])
    cafe = business(20, "Devocion", cuisines=["Coffee", "Bakery"], neighborhood="Williamsburg")
    closed = business(30, "Old Haunt", cuisines=["Bar"], status="CLOSED_PERMANENTLY")
    far = business(40, "Sushi Far", cuisines=["Japanese", "Sushi"], city="Tokyo",
                   borough=None, neighborhood="Ginza", lat=35.6717, lng=139.7650)
    wanted = business(50, "Wanted Spot", cuisines=["Thai"], neighborhood="Park Slope",
                      lat=40.6710, lng=-73.9814)
    rankings = {
        "RES": [ranking_row(1, lucali, "RES", 9.4), ranking_row(2, far, "RES", 8.1),
                ranking_row(3, closed, "RES", 6.0)],
        "COF": [ranking_row(4, cafe, "COF", 8.8)],
        "BAK": [ranking_row(5, cafe, "BAK", 7.2)],
    }
    bookmarks = {"RES": [bookmark_row(100, wanted, "RES")]}
    return rankings, bookmarks
