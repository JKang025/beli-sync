"""Data models for Beli's ranking data, and the normalized form we export.

Flow of a single rated restaurant through this module
-----------------------------------------------------
    raw JSON dict          (one element of `results` from /api/get-ranking/)
        -> RankingEntry    validated, still Beli-shaped and nested
        -> RankedPlace     flattened, typed, category-ranked — our own contract

`RankingEntry` and `Business` mirror Beli's wire format and are allowed to
carry unknown extra fields, because the API is unofficial and gains fields
without warning; keeping them means a schema change shows up in our raw dumps
instead of being silently dropped. `RankedPlace` is the opposite: a closed,
stable shape that downstream consumers (the Google Maps web agent) depend on.
The boundary between "their shape" and "our shape" is deliberately one hop.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

_BELI_SHAPED = ConfigDict(extra="allow", populate_by_name=True)


class Business(BaseModel):
    """A venue as Beli models it.

    The field that matters most for this project is `place_id`: Beli stores a
    Google Place ID per venue, which means the Beli -> Google identity is often
    already resolved upstream and does not need to be inferred. It is nullable,
    so coverage has to be measured rather than assumed.
    """

    model_config = _BELI_SHAPED

    id: int
    name: str
    place_id: str | None = None
    status: str | None = None

    # Coordinates are present on most venues but are not guaranteed valid;
    # `RankedPlace` is where they get range-checked.
    lat: float | None = None
    lng: float | None = None

    city: str | None = None
    country: str | None = None
    neighborhood: str | None = None
    borough: str | None = None

    cuisines: list[str] = Field(default_factory=list)
    price: int | None = None
    price_key: str | None = None
    website: str | None = None

    # Beli's own deep link for the venue, useful for spot-checking a match by eye.
    quick_link: str | None = None


class RankingEntry(BaseModel):
    """One rating the account has made: a (business, category) pair with a score.

    `score` is Beli's 0-10 rating. `created_dt` is when the *ranking* was
    created, which is not the same as when the venue was visited or when the
    business record was created — using the wrong one silently reorders history.
    """

    model_config = _BELI_SHAPED

    id: int
    business: Business
    category: str
    score: float
    created_dt: str | None = None


class ResultsPage(BaseModel):
    """One page of a list endpoint.

    Beli's list endpoints are Django REST Framework shaped, but inconsistently:
    some return the full `{count, next, previous, results}` envelope and some
    return `{results: [...]}` alone with every row inlined. Both references we
    cross-checked disagree on which, so `count` and `next` are optional and the
    client treats their absence as "this was the only page".
    """

    model_config = _BELI_SHAPED

    results: list[dict[str, Any]]
    count: int | None = None
    next: str | None = None
    previous: str | None = None


class RankedPlace(BaseModel):
    """A rated venue in our own flattened, validated shape.

    This is the hand-off artifact consumed by the separate Google Maps web
    agent: one row per (venue, category), carrying everything needed to find
    the place and nothing that identifies the account or its visit history.
    A venue rated in two categories appears twice with the same
    `google_place_id`, so consumers keying by place must dedupe.

    `rank` is derived, not fetched — Beli returns scores, and position within a
    category is computed by sorting. `google_place_id` being non-None is the
    signal that this row needs no entity resolution at all.
    """

    model_config = ConfigDict(extra="forbid")

    ranking_id: int
    business_id: int
    category: str
    category_label: str
    rank: int
    name: str
    score: float
    google_place_id: str | None
    latitude: float | None
    longitude: float | None
    city: str
    country: str
    neighborhood: str
    cuisines: list[str]
    price: int | None
    status: str
    beli_url: str
    website: str
    rated_at: str | None


def coordinates_if_valid(business: Business) -> tuple[float | None, float | None]:
    """Return the venue's coordinates, or (None, None) if they are unusable.

    Out-of-range values are discarded rather than clamped: a bad coordinate
    used as a Places API location bias would silently match the wrong venue,
    whereas a missing one just means we fall back to name-and-city matching.
    """
    latitude, longitude = business.lat, business.lng
    if latitude is None or longitude is None:
        return None, None
    if not (-90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0):
        return None, None
    return latitude, longitude


def normalized_rated_at(created_dt: str | None) -> str | None:
    """Normalize Beli's ranking timestamp to a UTC ISO-8601 string."""
    if not created_dt:
        return None
    try:
        parsed: datetime = datetime.fromisoformat(created_dt.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat()
