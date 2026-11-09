"""The Beli read client: token lifecycle plus the two endpoints the CLI needs.

Token lifecycle owned here
--------------------------
`BeliClient` holds the one piece of genuinely mutable state in this package —
the current `TokenPair` — because token refresh has to be coordinated with
every outgoing call, and splitting it across layers makes the retry logic
ambiguous. The rules it enforces:

  * refresh pre-emptively when the access token is near its 20-minute TTL,
  * on an unexpected 401, refresh once and retry the call exactly once,
  * never loop: a second 401 is raised, because looping on bad credentials is
    how accounts get throttled.

Password login is a separate, explicit call; deciding *when* to fall back to
it (e.g. after the 7-day refresh token dies) belongs to `session.py`.

Reads return raw dicts rather than models so the sync layer can validate
them in one place and so raw shapes stay inspectable when Beli drifts.
"""

from __future__ import annotations

from typing import Any, Final
from urllib.parse import urlsplit

from .auth import PasswordCredentials, TokenPair, token_pair_from_response
from .config import API_HOST, ONBOARD_HOST
from .errors import BeliAuthError, BeliContractError
from .models import ResultsPage
from .transport import ThrottledTransport

LOGIN_PATH: Final = "/api/token/"
REFRESH_PATH: Final = "/api/token/refresh/"
RANKING_PATH: Final = "/api/get-ranking/"
BOOKMARK_PATH: Final = "/api/get-bookmark/"

# A guard, not an expectation: get-ranking currently returns everything in
# one response, so more than a handful of pages would mean a pagination loop.
MAX_PAGES_PER_CATEGORY: Final = 200


class BeliClient:
    """Authenticated read access to one Beli account."""

    def __init__(self, transport: ThrottledTransport, tokens: TokenPair | None = None) -> None:
        self._transport: ThrottledTransport = transport
        self._tokens: TokenPair | None = tokens

    @property
    def tokens(self) -> TokenPair:
        if self._tokens is None:
            raise BeliAuthError("Not authenticated: no token pair loaded")
        return self._tokens

    @property
    def user_id(self) -> str:
        """The account UUID, from the access token's claims."""
        return self.tokens.user_id

    # ---- authentication -------------------------------------------------

    def login(self, credentials: PasswordCredentials) -> TokenPair:
        """Exchange a password for a fresh token pair."""
        response: dict[str, Any] = self._transport.request_json(
            "POST", ONBOARD_HOST + LOGIN_PATH, json_body=credentials.to_login_body()
        )
        minted: TokenPair = token_pair_from_response(response, fallback_refresh=None)
        self._tokens = minted
        return minted

    def refresh(self) -> TokenPair:
        """Mint a new access token from the stored refresh token.

        Beli does not rotate the refresh token, so the existing one is carried
        forward rather than expected back in the response.
        """
        current: TokenPair = self.tokens
        response: dict[str, Any] = self._transport.request_json(
            "POST", ONBOARD_HOST + REFRESH_PATH, json_body={"refresh": current.refresh}
        )
        renewed: TokenPair = token_pair_from_response(response, fallback_refresh=current.refresh)
        self._tokens = renewed
        return renewed

    def _access_token(self) -> str:
        """Return a usable access token, refreshing first if it is near expiry."""
        if self.tokens.is_access_probably_expired:
            return self.refresh().access
        return self.tokens.access

    def _get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET with one refresh-and-retry on an unexpected 401."""
        try:
            return self._transport.request_json(
                "GET", url, bearer_token=self._access_token(), params=params
            )
        except BeliAuthError:
            retry_token: str = self.refresh().access
            return self._transport.request_json(
                "GET", url, bearer_token=retry_token, params=params
            )

    # ---- reads ----------------------------------------------------------

    def raw_rankings(self, category: str) -> list[dict[str, Any]]:
        """Every ranking row for one category, following pagination if present."""
        first_url: str = API_HOST + RANKING_PATH
        page: ResultsPage = _parse_page(
            self._get(first_url, params={"user": self.user_id, "category": category})
        )
        collected: list[dict[str, Any]] = list(page.results)
        expected_total: int | None = page.count
        next_url: str | None = page.next
        seen_urls: set[str] = {first_url}

        while next_url and len(seen_urls) < MAX_PAGES_PER_CATEGORY:
            _assert_same_origin(next_url, API_HOST)
            if next_url in seen_urls:
                raise BeliContractError("Pagination looped on the same URL")
            seen_urls.add(next_url)
            page = _parse_page(self._get(next_url))
            collected.extend(page.results)
            next_url = page.next

        # A short read is worse than an error: it would silently drop ratings
        # from the store and look like the user had deleted them.
        if expected_total is not None and len(collected) != expected_total:
            raise BeliContractError(
                f"Category {category}: got {len(collected)} rows, expected {expected_total}"
            )
        return collected

    def raw_bookmarks(self, category: str) -> list[dict[str, Any]]:
        """Every want-to-try bookmark for one category.

        Needs both `user` and `category` — a bare GET answers 400 "No
        identifier" and `user` alone answers 405, despite both community
        references documenting it as parameterless. The response is not a DRF
        envelope but `{"<Category Display Name>": [...]}`, with a display name
        ("Ice Cream & Dessert") that differs from the ranking labels, so the
        single key is unwrapped without being matched against anything.
        """
        payload: dict[str, Any] = self._get(
            API_HOST + BOOKMARK_PATH, params={"user": self.user_id, "category": category}
        )
        if len(payload) != 1:
            raise BeliContractError(
                f"Bookmarks for {category}: expected one category key, got {len(payload)}"
            )
        (items,) = payload.values()
        if not isinstance(items, list):
            raise BeliContractError(f"Bookmarks for {category}: category value is not a list")
        return items


def _parse_page(payload: dict[str, Any]) -> ResultsPage:
    try:
        return ResultsPage.model_validate(payload)
    except ValueError as exc:
        raise BeliContractError(f"Unexpected list response shape: {exc}") from exc


def _assert_same_origin(url: str, expected_host: str) -> None:
    """Refuse to follow a pagination URL off Beli's API host.

    The `next` URL is server-supplied, so it is treated as untrusted input:
    following it blindly would let a changed or compromised response redirect
    our bearer token to another origin.
    """
    candidate, expected = urlsplit(url), urlsplit(expected_host)
    if candidate.scheme != "https" or candidate.netloc != expected.netloc:
        raise BeliContractError(f"Pagination URL left the API host: {candidate.netloc}")
