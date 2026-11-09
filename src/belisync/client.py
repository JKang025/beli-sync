"""The Beli read client: authentication lifecycle plus the endpoints we use.

Token lifecycle owned here
--------------------------
`BeliClient` holds the one piece of genuinely mutable state in this package —
the current `TokenPair` — because token refresh has to be coordinated with
every outgoing call and splitting it across layers makes the retry logic
ambiguous. The rules it enforces:

  * refresh pre-emptively when the access token is near its 20-minute TTL,
  * on an unexpected 401, refresh once and retry the call exactly once,
  * never loop: a second 401 is raised, because looping on bad credentials is
    how accounts get throttled.

Password login is a separate, explicit call. The normal path is refresh-only,
so a weekly `login` is enough for daily unattended runs.
"""

from __future__ import annotations

from typing import Any, Final
from urllib.parse import urlsplit

from .auth import PasswordCredentials, TokenPair, token_pair_from_response
from .config import API_HOST, CATEGORY_LABELS, ONBOARD_HOST
from .errors import BeliAuthError, BeliContractError
from .models import (
    Business,
    RankedPlace,
    RankingEntry,
    ResultsPage,
    coordinates_if_valid,
    normalized_rated_at,
)
from .transport import ThrottledTransport

LOGIN_PATH: Final = "/api/token/"
REFRESH_PATH: Final = "/api/token/refresh/"
LOGGED_IN_PATH: Final = "/api/user/logged-in/"
RANKING_PATH: Final = "/api/get-ranking/"
BOOKMARK_PATH: Final = "/api/get-bookmark/"

MAX_PAGES_PER_CATEGORY: Final = 200


class BeliClient:
    """Authenticated read access to one Beli account."""

    def __init__(self, transport: ThrottledTransport, tokens: TokenPair | None = None) -> None:
        self._transport: ThrottledTransport = transport
        self._tokens: TokenPair | None = tokens

    @property
    def tokens(self) -> TokenPair:
        if self._tokens is None:
            raise BeliAuthError("Not authenticated: log in or supply a stored token pair")
        return self._tokens

    @property
    def user_id(self) -> str:
        """The account UUID, from the access token's claims."""
        return self.tokens.user_id

    # ---- authentication -------------------------------------------------

    def login(self, credentials: PasswordCredentials) -> TokenPair:
        """Exchange a password for a fresh token pair. Used once per ~7 days."""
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

    def logged_in_profile(self) -> dict[str, Any]:
        """The account's own profile. Raw dict — we only use it to prove auth works."""
        return self._get(ONBOARD_HOST + LOGGED_IN_PATH)

    def raw_rankings(self, category: str) -> list[dict[str, Any]]:
        """Every ranking row for one category, following pagination if present.

        Returns raw dicts rather than models so callers can dump exactly what
        Beli sent — essential when the contract is reverse-engineered and a
        schema drift needs diagnosing.
        """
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
        # from the export and look like the user had deleted them.
        if expected_total is not None and len(collected) != expected_total:
            raise BeliContractError(
                f"Category {category}: got {len(collected)} rows, expected {expected_total}"
            )
        return collected

    def raw_bookmarks(self) -> list[dict[str, Any]]:
        """The want-to-try list.

        Currently broken against the live API: both references document this
        as parameterless, but a bare GET returns 400 "No identifier", and
        `?user=<uuid>` returns 405. The right identifier is still unknown, and
        the sync does not depend on bookmarks, so callers treat failure here as
        non-fatal.
        """
        page: ResultsPage = _parse_page(self._get(API_HOST + BOOKMARK_PATH))
        return list(page.results)

    def all_raw_rankings(self) -> dict[str, list[dict[str, Any]]]:
        """Raw ranking rows for every known category, keyed by category code."""
        return {category: self.raw_rankings(category) for category in CATEGORY_LABELS}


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


def to_ranked_places(raw_by_category: dict[str, list[dict[str, Any]]]) -> list[RankedPlace]:
    """Flatten raw ranking rows into our own validated, category-ranked shape.

    Ranking is derived here rather than trusted from Beli: rows are sorted by
    score descending within each category, and the sort is stable so Beli's
    own tie ordering survives.
    """
    ranked: list[RankedPlace] = []
    for category, rows in raw_by_category.items():
        entries: list[RankingEntry] = [_parse_entry(row) for row in rows]
        by_score: list[RankingEntry] = sorted(entries, key=lambda entry: -entry.score)
        ranked.extend(
            _to_ranked_place(entry, category, position)
            for position, entry in enumerate(by_score, start=1)
        )
    return ranked


def _parse_entry(row: dict[str, Any]) -> RankingEntry:
    try:
        return RankingEntry.model_validate(row)
    except ValueError as exc:
        raise BeliContractError(f"Unexpected ranking row shape: {exc}") from exc


def _to_ranked_place(entry: RankingEntry, category: str, rank: int) -> RankedPlace:
    business: Business = entry.business
    latitude, longitude = coordinates_if_valid(business)
    return RankedPlace(
        ranking_id=entry.id,
        business_id=business.id,
        category=category,
        category_label=CATEGORY_LABELS.get(category, category),
        rank=rank,
        name=business.name,
        score=entry.score,
        google_place_id=business.place_id or None,
        latitude=latitude,
        longitude=longitude,
        city=business.city or "",
        country=business.country or "",
        neighborhood=business.neighborhood or business.borough or "",
        cuisines=business.cuisines,
        price=business.price,
        status=business.status or "",
        beli_url=business.quick_link or "",
        website=business.website or "",
        rated_at=normalized_rated_at(entry.created_dt),
    )
