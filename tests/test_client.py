"""Client behaviour: auth lifecycle, pagination safety, and the bookmark contract."""

from __future__ import annotations

import time

import httpx
import pytest
import respx

from belisync.auth import PasswordCredentials, TokenPair
from belisync.client import BeliClient
from belisync.config import API_HOST, ONBOARD_HOST
from belisync.errors import BeliBadRequestError, BeliContractError
from belisync.transport import ThrottledTransport
from tests.factories import ACCOUNT_UUID, business, make_access_token, ranking_row


def fresh_client(transport: ThrottledTransport) -> BeliClient:
    tokens = TokenPair(access=make_access_token(), refresh="r", fetched_at=time.time())
    return BeliClient(transport, tokens=tokens)


@respx.mock
def test_login_posts_to_the_onboarding_host() -> None:
    """Auth lives on a different host than reads; sending it to the API host 404s."""
    route = respx.post(f"{ONBOARD_HOST}/api/token/").mock(
        return_value=httpx.Response(200, json={"access": make_access_token("u"), "refresh": "r"})
    )
    with ThrottledTransport() as transport:
        minted: TokenPair = BeliClient(transport).login(
            PasswordCredentials(password="p", email="e@x.com")
        )
    assert route.called
    assert minted.user_id == "u"


@respx.mock
def test_near_expiry_access_token_is_refreshed_before_the_call() -> None:
    refresh_route = respx.post(f"{ONBOARD_HOST}/api/token/refresh/").mock(
        return_value=httpx.Response(200, json={"access": make_access_token()})
    )
    respx.get(f"{API_HOST}/api/get-ranking/").mock(
        return_value=httpx.Response(200, json={"results": []})
    )
    with ThrottledTransport() as transport:
        stale = TokenPair(access=make_access_token(), refresh="r", fetched_at=0.0)
        BeliClient(transport, tokens=stale).raw_rankings("RES")
    assert refresh_route.called


@respx.mock
def test_unexpected_401_triggers_exactly_one_refresh_and_retry() -> None:
    ranking_route = respx.get(f"{API_HOST}/api/get-ranking/").mock(
        side_effect=[
            httpx.Response(401, json={"detail": "expired"}),
            httpx.Response(200, json={"results": []}),
        ]
    )
    refresh_route = respx.post(f"{ONBOARD_HOST}/api/token/refresh/").mock(
        return_value=httpx.Response(200, json={"access": make_access_token()})
    )
    with ThrottledTransport() as transport:
        fresh_client(transport).raw_rankings("RES")
    assert refresh_route.call_count == 1
    assert ranking_route.call_count == 2


@respx.mock
def test_bad_request_does_not_trigger_a_token_refresh() -> None:
    """Refreshing cannot fix wrong parameters, so a 400 must not spend a refresh."""
    respx.get(f"{API_HOST}/api/get-ranking/").mock(
        return_value=httpx.Response(400, text="No identifier")
    )
    refresh_route = respx.post(f"{ONBOARD_HOST}/api/token/refresh/").mock(
        return_value=httpx.Response(200, json={"access": make_access_token()})
    )
    with ThrottledTransport() as transport, pytest.raises(BeliBadRequestError):
        fresh_client(transport).raw_rankings("RES")
    assert refresh_route.call_count == 0


@respx.mock
def test_rankings_follow_pagination_across_pages() -> None:
    venue = business(10, "A")
    second_page = f"{API_HOST}/api/get-ranking/?user={ACCOUNT_UUID}&category=RES&page=2"
    respx.get(f"{API_HOST}/api/get-ranking/", params={"page": "2"}).mock(
        return_value=httpx.Response(
            200, json={"count": 2, "next": None, "results": [ranking_row(2, venue, "RES", 8.0)]}
        )
    )
    respx.get(f"{API_HOST}/api/get-ranking/").mock(
        return_value=httpx.Response(
            200, json={"count": 2, "next": second_page, "results": [ranking_row(1, venue, "RES", 9.0)]}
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
            200, json={"count": 50, "next": None, "results": [ranking_row(1, business(1, "A"), "RES", 9.0)]}
        )
    )
    with ThrottledTransport() as transport, pytest.raises(BeliContractError, match="expected 50"):
        fresh_client(transport).raw_rankings("RES")


@respx.mock
def test_pagination_url_on_another_host_is_refused() -> None:
    """The `next` URL is server-supplied, so it must not redirect our token."""
    respx.get(f"{API_HOST}/api/get-ranking/").mock(
        return_value=httpx.Response(
            200,
            json={"count": 2, "next": "https://evil.example.com/api/get-ranking/",
                  "results": [ranking_row(1, business(1, "A"), "RES", 9.0)]},
        )
    )
    with ThrottledTransport() as transport, pytest.raises(BeliContractError, match="left the API host"):
        fresh_client(transport).raw_rankings("RES")


@respx.mock
def test_bookmarks_send_user_and_category_and_unwrap_display_name_key() -> None:
    """Live contract: both params required, envelope keyed by a display name."""
    route = respx.get(f"{API_HOST}/api/get-bookmark/").mock(
        return_value=httpx.Response(200, json={"Ice Cream & Dessert": [{"id": 7}]})
    )
    with ThrottledTransport() as transport:
        items = fresh_client(transport).raw_bookmarks("DES")

    assert items == [{"id": 7}]
    sent = route.calls[0].request.url.params
    assert sent["user"] == ACCOUNT_UUID
    assert sent["category"] == "DES"


@respx.mock
def test_bookmark_envelope_with_several_keys_is_a_contract_error() -> None:
    respx.get(f"{API_HOST}/api/get-bookmark/").mock(
        return_value=httpx.Response(200, json={"Restaurants": [], "Bars": []})
    )
    with ThrottledTransport() as transport, pytest.raises(BeliContractError, match="one category key"):
        fresh_client(transport).raw_bookmarks("RES")
