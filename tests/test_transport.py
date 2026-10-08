"""Transport-layer behaviour: required headers and status-to-error mapping."""

from __future__ import annotations

import httpx
import pytest
import respx

from belisync.config import API_HOST, REQUIRED_ORIGIN
from belisync.errors import (
    BeliAuthError,
    BeliContractError,
    BeliForbiddenError,
    BeliThrottledError,
)
from belisync.transport import ThrottledTransport, browser_headers


def test_browser_headers_carry_the_two_mandatory_fields() -> None:
    headers: dict[str, str] = browser_headers()
    assert headers["Origin"] == REQUIRED_ORIGIN
    assert "Mozilla/5.0" in headers["User-Agent"]
    assert "Authorization" not in headers


def test_bearer_token_is_attached_when_supplied() -> None:
    headers: dict[str, str] = browser_headers("abc123")
    assert headers["Authorization"] == "Bearer abc123"


@respx.mock
def test_request_sends_origin_and_user_agent() -> None:
    route = respx.get(f"{API_HOST}/api/get-bookmark/").mock(
        return_value=httpx.Response(200, json={"results": []})
    )
    with ThrottledTransport() as transport:
        transport.request_json("GET", f"{API_HOST}/api/get-bookmark/", bearer_token="t")

    sent: httpx.Request = route.calls[0].request
    assert sent.headers["origin"] == REQUIRED_ORIGIN
    assert sent.headers["user-agent"].startswith("Mozilla/5.0")


@respx.mock
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, BeliAuthError),
        (400, BeliAuthError),
        (403, BeliForbiddenError),
        (429, BeliThrottledError),
        (503, BeliThrottledError),
        (500, BeliContractError),
    ],
)
def test_status_codes_map_to_distinct_errors(status: int, expected: type[Exception]) -> None:
    respx.get(f"{API_HOST}/api/get-bookmark/").mock(return_value=httpx.Response(status))
    with ThrottledTransport() as transport, pytest.raises(expected):
        transport.request_json("GET", f"{API_HOST}/api/get-bookmark/", bearer_token="t")


@respx.mock
def test_non_object_json_is_a_contract_error() -> None:
    respx.get(f"{API_HOST}/api/get-bookmark/").mock(
        return_value=httpx.Response(200, json=[1, 2, 3])
    )
    with ThrottledTransport() as transport, pytest.raises(BeliContractError):
        transport.request_json("GET", f"{API_HOST}/api/get-bookmark/", bearer_token="t")
