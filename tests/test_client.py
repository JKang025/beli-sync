"""Client behaviour: auth lifecycle, pagination safety, and normalization."""

from __future__ import annotations

import time
from typing import Any

import httpx
import pytest
import respx

from belisync.auth import PasswordCredentials, TokenPair
from belisync.client import BeliClient, to_ranked_places
from belisync.config import API_HOST, ONBOARD_HOST
from belisync.errors import BeliContractError
from belisync.models import RankedPlace
from belisync.transport import ThrottledTransport
from tests.conftest import make_access_token


def business_row(
    ranking_id: int,
    business_id: int,
    name: str,
    score: float,
    place_id: str | None = "ChIJ_example",
) -> dict[str, Any]:
    """One /api/get-ranking/ result row, shaped as Beli returns it."""
    return {
        "id": ranking_id,
        "category": "RES",
        "score": score,
        "created_dt": "2026-03-01T12:00:00Z",
        "business": {
            "id": business_id,
            "name": name,
            "place_id": place_id,
            "status": "OPERATIONAL",
            "lat": 40.7,
            "lng": -74.0,
            "city": "New York",
            "country": "US",
            "neighborhood": "Carroll Gardens",
            "cuisines": ["Pizza"],
            "price": 2,
            "price_key": "$",
            "website": "https://example.com",
            "quick_link": "https://beliapp.com/b/123",
        },
    }


def fresh_client(transport: ThrottledTransport, user_id: str = "uuid-1") -> BeliClient:
    tokens = TokenPair(access=make_access_token(user_id), refresh="r", fetched_at=time.time())
    return BeliClient(transport, tokens=tokens)


@respx.mock
def test_login_posts_to_the_onboarding_host() -> None:
    """Auth lives on a different host than reads; sending it to the API host 404s."""
    route = respx.post(f"{ONBOARD_HOST}/api/token/").mock(
        return_value=httpx.Response(200, json={"access": make_access_token("u"), "refresh": "r"})
    )
    with ThrottledTransport() as transport:
        client = BeliClient(transport)
        minted: TokenPair = client.login(PasswordCredentials(password="p", email="e@x.com"))

    assert route.called
    assert minted.user_id == "u"


@respx.mock
def test_near_expiry_access_token_is_refreshed_before_the_call() -> None:
    refresh_route = respx.post(f"{ONBOARD_HOST}/api/token/refresh/").mock(
        return_value=httpx.Response(200, json={"access": make_access_token("uuid-1")})
    )
    respx.get(f"{API_HOST}/api/get-bookmark/").mock(
        return_value=httpx.Response(200, json={"results": []})
    )
    with ThrottledTransport() as transport:
        stale = TokenPair(access=make_access_token("uuid-1"), refresh="r", fetched_at=0.0)
        BeliClient(transport, tokens=stale).raw_bookmarks()

    assert refresh_route.called


@respx.mock
def test_unexpected_401_triggers_exactly_one_refresh_and_retry() -> None:
    bookmark_route = respx.get(f"{API_HOST}/api/get-bookmark/").mock(
        side_effect=[
            httpx.Response(401, json={"detail": "expired"}),
            httpx.Response(200, json={"results": [{"id": 1}]}),
        ]
    )
    refresh_route = respx.post(f"{ONBOARD_HOST}/api/token/refresh/").mock(
        return_value=httpx.Response(200, json={"access": make_access_token("uuid-1")})
    )
    with ThrottledTransport() as transport:
        bookmarks = fresh_client(transport).raw_bookmarks()

    assert len(bookmarks) == 1
    assert refresh_route.call_count == 1
    assert bookmark_route.call_count == 2


@respx.mock
def test_rankings_follow_pagination_across_pages() -> None:
    second_page_url = f"{API_HOST}/api/get-ranking/?user=uuid-1&category=RES&page=2"
    respx.get(f"{API_HOST}/api/get-ranking/", params={"page": "2"}).mock(
        return_value=httpx.Response(
            200, json={"count": 2, "next": None, "results": [business_row(2, 20, "B", 8.0)]}
        )
    )
    respx.get(f"{API_HOST}/api/get-ranking/").mock(
        return_value=httpx.Response(
            200,
            json={"count": 2, "next": second_page_url, "results": [business_row(1, 10, "A", 9.0)]},
        )
    )
    with ThrottledTransport() as transport:
        rows = fresh_client(transport).raw_rankings("RES")

    assert [row["id"] for row in rows] == [1, 2]


@respx.mock
def test_short_read_against_declared_count_is_an_error() -> None:
    """A silently truncated page would look like deleted ratings downstream."""
    respx.get(f"{API_HOST}/api/get-ranking/").mock(
        return_value=httpx.Response(
            200, json={"count": 50, "next": None, "results": [business_row(1, 10, "A", 9.0)]}
        )
    )
    with ThrottledTransport() as transport, pytest.raises(BeliContractError, match="expected 50"):
        fresh_client(transport).raw_rankings("RES")


@respx.mock
def test_envelope_without_count_is_treated_as_a_single_page() -> None:
    """Some endpoints return `{results: [...]}` alone with everything inlined."""
    respx.get(f"{API_HOST}/api/get-ranking/").mock(
        return_value=httpx.Response(200, json={"results": [business_row(1, 10, "A", 9.0)]})
    )
    with ThrottledTransport() as transport:
        rows = fresh_client(transport).raw_rankings("RES")

    assert len(rows) == 1


@respx.mock
def test_pagination_url_on_another_host_is_refused() -> None:
    """The `next` URL is server-supplied, so it must not redirect our token."""
    respx.get(f"{API_HOST}/api/get-ranking/").mock(
        return_value=httpx.Response(
            200,
            json={
                "count": 2,
                "next": "https://evil.example.com/api/get-ranking/",
                "results": [business_row(1, 10, "A", 9.0)],
            },
        )
    )
    with ThrottledTransport() as transport, pytest.raises(BeliContractError, match="left the API host"):
        fresh_client(transport).raw_rankings("RES")


def test_normalization_ranks_by_score_within_category() -> None:
    raw = {
        "RES": [
            business_row(1, 10, "Lower", 7.5),
            business_row(2, 20, "Higher", 9.8),
            business_row(3, 30, "Middle", 8.1),
        ]
    }
    places: list[RankedPlace] = to_ranked_places(raw)

    assert [(place.rank, place.name) for place in places] == [
        (1, "Higher"),
        (2, "Middle"),
        (3, "Lower"),
    ]
    assert places[0].category_label == "Restaurants"


def test_normalization_preserves_place_id_and_drops_bad_coordinates() -> None:
    with_id = business_row(1, 10, "Has ID", 9.0, place_id="ChIJ_real")
    without_id = business_row(2, 20, "No ID", 8.0, place_id=None)
    without_id["business"]["lat"] = 999.0  # out of range: must not survive

    places: list[RankedPlace] = to_ranked_places({"RES": [with_id, without_id]})
    by_name = {place.name: place for place in places}

    assert by_name["Has ID"].google_place_id == "ChIJ_real"
    assert by_name["Has ID"].latitude == 40.7
    assert by_name["No ID"].google_place_id is None
    assert by_name["No ID"].latitude is None


def test_unexpected_ranking_row_shape_is_an_error() -> None:
    with pytest.raises(BeliContractError):
        to_ranked_places({"RES": [{"id": 1, "category": "RES"}]})


@respx.mock
def test_bad_request_does_not_trigger_a_token_refresh() -> None:
    """Refreshing cannot fix wrong parameters, so a 400 must not spend a refresh."""
    respx.get(f"{API_HOST}/api/get-bookmark/").mock(
        return_value=httpx.Response(400, text="No identifier")
    )
    refresh_route = respx.post(f"{ONBOARD_HOST}/api/token/refresh/").mock(
        return_value=httpx.Response(200, json={"access": make_access_token("uuid-1")})
    )
    from belisync.errors import BeliBadRequestError

    with ThrottledTransport() as transport, pytest.raises(BeliBadRequestError):
        fresh_client(transport).raw_bookmarks()

    assert refresh_route.call_count == 0
