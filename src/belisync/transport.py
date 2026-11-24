"""Throttled HTTP transport for Beli's backend.

This layer owns three concerns that every call needs and no caller should have
to remember: the browser-shaped headers Beli demands, the minimum spacing
between requests, and the mapping from HTTP status to our error types.

It deliberately does NOT own authentication — the bearer token is passed in per
request, so token refresh stays in one place (`BeliClient`) instead of being
split across layers.
"""

from __future__ import annotations

import time
from typing import Any, Final

import httpx

from .config import (
    BROWSER_USER_AGENT,
    MIN_REQUEST_SPACING_SECONDS,
    REQUIRED_ORIGIN,
)
from .errors import (
    BeliAuthError,
    BeliBadRequestError,
    BeliContractError,
    BeliForbiddenError,
    BeliThrottledError,
    BeliUnreachableError,
)

REQUEST_TIMEOUT_SECONDS: Final = 30.0
# Longest bare-text error body we are willing to echo into an exception.
PLAIN_TEXT_ERROR_CAP: Final = 120


def browser_headers(bearer_token: str | None = None) -> dict[str, str]:
    """The header set Beli requires on every request.

    Origin and User-Agent are both mandatory: omit either and the backend
    answers 403 regardless of how valid the bearer token is. The login host
    also checks Origin's value; see REQUIRED_ORIGIN.
    """
    headers: dict[str, str] = {
        "Accept": "application/json",
        "Origin": REQUIRED_ORIGIN,
        "Referer": f"{REQUIRED_ORIGIN}/",
        "User-Agent": BROWSER_USER_AGENT,
    }
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    return headers


class ThrottledTransport:
    """An httpx client that paces itself and translates Beli's error codes.

    Mutable state is deliberate and scoped to one field: `_last_request_at`,
    the monotonic timestamp used to space successive calls. Everything else
    about a request is derived from its arguments.
    """

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client: httpx.Client = client or httpx.Client(
            timeout=REQUEST_TIMEOUT_SECONDS,
            # Beli's hosts should never redirect us; a redirect would mean we
            # are talking to something other than the API we think we are.
            follow_redirects=False,
        )
        self._last_request_at: float = 0.0

    def __enter__(self) -> ThrottledTransport:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _wait_for_slot(self) -> None:
        """Sleep just long enough to keep requests MIN_REQUEST_SPACING apart."""
        elapsed: float = time.monotonic() - self._last_request_at
        remaining: float = MIN_REQUEST_SPACING_SECONDS - elapsed
        if remaining > 0:
            time.sleep(remaining)
        self._last_request_at = time.monotonic()

    def request_json(
        self,
        method: str,
        url: str,
        *,
        bearer_token: str | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Issue one throttled request and return its decoded JSON object."""
        self._wait_for_slot()
        try:
            response: httpx.Response = self._client.request(
                method,
                url,
                headers=browser_headers(bearer_token),
                params=params,
                json=json_body,
            )
        except httpx.TransportError as exc:
            raise BeliUnreachableError(
                f"Could not reach Beli ({type(exc).__name__}). Check the network connection."
            ) from exc
        return _decode_or_raise(response)


def _server_detail(response: httpx.Response) -> str:
    """Extract only the generic `detail`/`code` error strings from a body.

    Response bodies are otherwise never surfaced: a read endpoint's body holds
    the user's own restaurant data and an auth endpoint's could echo account
    details, neither of which belongs in a traceback. These two keys are the
    exception because Django SimpleJWT populates them with fixed, non-identifying
    strings ("No active account found with the given credentials"), and knowing
    which one came back is the difference between a wrong password and an
    identifier the backend does not recognise. Length is capped so an
    unexpected body cannot dump itself into the message.
    """
    try:
        body: Any = response.json()
    except ValueError:
        # Some Beli errors are bare text ("No identifier"). A short plain-text
        # error body is a message, not data, so it is shown; anything longer
        # than the cap is withheld rather than truncated mid-content.
        text: str = response.text.strip()
        return f" Beli said: {text!r}" if 0 < len(text) <= PLAIN_TEXT_ERROR_CAP else ""
    if not isinstance(body, dict):
        return ""
    fields: list[str] = [
        f"{key}={body[key]!r}"
        for key in ("detail", "code")
        if isinstance(body.get(key), str)
    ]
    return (" Beli said: " + ", ".join(fields)[:200]) if fields else ""


def _decode_or_raise(response: httpx.Response) -> dict[str, Any]:
    """Map a response to JSON, or to the error type its status implies."""
    status: int = response.status_code
    if status == 401:
        raise BeliAuthError(
            f"HTTP 401: credentials or refresh token rejected.{_server_detail(response)}"
        )
    if status == 400:
        raise BeliBadRequestError(
            f"HTTP 400: Beli rejected the request's parameters.{_server_detail(response)}"
        )
    if status == 403:
        raise BeliForbiddenError(
            "HTTP 403: Beli refused the request. This normally means the Origin "
            "or User-Agent header was missing or did not look like a browser."
            f"{_server_detail(response)}"
        )
    if status == 429:
        raise BeliThrottledError("HTTP 429: rate-limited. Wait before retrying.")
    if status == 503:
        raise BeliThrottledError(
            "HTTP 503: endpoint temporarily unavailable. /api/followers/ and "
            "/api/average-score/ are known to do this intermittently."
        )
    if status >= 300:
        raise BeliContractError(
            f"HTTP {status}: unexpected status; Beli's unofficial API may have changed."
        )
    try:
        decoded: Any = response.json()
    except ValueError as exc:
        raise BeliContractError("Response body was not valid JSON") from exc
    if not isinstance(decoded, dict):
        raise BeliContractError(
            f"Expected a JSON object at the top level, got {type(decoded).__name__}"
        )
    return decoded
