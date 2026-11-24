"""Transport-layer behaviour: required headers and status-to-error mapping."""

from __future__ import annotations

import httpx
import pytest
import respx

from belisync.config import API_HOST, REQUIRED_ORIGIN
from belisync.errors import (
    BeliAuthError,
    BeliBadRequestError,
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
        (400, BeliBadRequestError),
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


@respx.mock
def test_auth_error_surfaces_belis_own_detail_string() -> None:
    """SimpleJWT's `detail` distinguishes a bad password from an unknown identifier."""
    respx.post(f"{API_HOST}/api/token/").mock(
        return_value=httpx.Response(
            401,
            json={"detail": "No active account found with the given credentials", "code": "x"},
        )
    )
    with ThrottledTransport() as transport:
        with pytest.raises(BeliAuthError, match="No active account found"):
            transport.request_json("POST", f"{API_HOST}/api/token/", json_body={})


@respx.mock
def test_auth_error_does_not_leak_other_body_fields() -> None:
    """Only `detail` and `code` are surfaced; anything else stays out of the message."""
    respx.post(f"{API_HOST}/api/token/").mock(
        return_value=httpx.Response(
            401, json={"detail": "nope", "email": "someone@example.com", "phone": "+1555"}
        )
    )
    with ThrottledTransport() as transport:
        with pytest.raises(BeliAuthError) as caught:
            transport.request_json("POST", f"{API_HOST}/api/token/", json_body={})

    message: str = str(caught.value)
    assert "nope" in message
    assert "someone@example.com" not in message
    assert "+1555" not in message


@respx.mock
def test_bad_request_is_not_an_auth_error() -> None:
    """A 400 means wrong parameters; treating it as auth sent us hunting passwords."""
    respx.get(f"{API_HOST}/api/get-bookmark/").mock(
        return_value=httpx.Response(400, text="No identifier")
    )
    with ThrottledTransport() as transport:
        with pytest.raises(BeliBadRequestError) as caught:
            transport.request_json("GET", f"{API_HOST}/api/get-bookmark/", bearer_token="t")

    assert not isinstance(caught.value, BeliAuthError)
    assert "No identifier" in str(caught.value)


@respx.mock
def test_long_plain_text_error_body_is_withheld() -> None:
    """A long non-JSON body might be content rather than a message; keep it out."""
    respx.get(f"{API_HOST}/api/get-bookmark/").mock(
        return_value=httpx.Response(400, text="x" * 500)
    )
    with ThrottledTransport() as transport:
        with pytest.raises(BeliBadRequestError) as caught:
            transport.request_json("GET", f"{API_HOST}/api/get-bookmark/", bearer_token="t")

    assert "xxxx" not in str(caught.value)


@respx.mock
def test_forbidden_error_surfaces_belis_own_detail_string() -> None:
    respx.get(f"{API_HOST}/api/get-bookmark/").mock(
        return_value=httpx.Response(403, json={"detail": "Blocked client version"})
    )
    with ThrottledTransport() as transport, pytest.raises(BeliForbiddenError) as excinfo:
        transport.request_json("GET", f"{API_HOST}/api/get-bookmark/")
    assert "Blocked client version" in str(excinfo.value)
