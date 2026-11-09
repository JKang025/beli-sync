"""Data models for Beli's wire format.

Flow of one place through the package
-------------------------------------
    raw JSON dict                 one row of /api/get-ranking/ or /api/get-bookmark/
        -> RankingEntry           a rating: (business, category, score, dates)
        -> BookmarkEntry          a want-to-try: (business, category, date)
             both carry a Business, the venue itself
        -> store.py rows          places / ratings / bookmarks tables (our shape)

These models mirror what Beli sends and are deliberately tolerant: they accept
unknown extra fields, because the API is unofficial and gains fields without
warning, and keeping them means a schema change surfaces in raw dumps instead
of being silently dropped. Our own stable contract is the SQLite schema in
`store.py`; the conversion happens in `sync.py`, one hop from here.

Field meanings below were established by the live probe recorded in
docs/beli-endpoints.md.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

_BELI_SHAPED = ConfigDict(extra="allow", populate_by_name=True)


class BusinessHours(BaseModel):
    """One opening interval. Day numbering (which day is 0) is unverified,
    so the CLI passes these through rather than interpreting them.

    The close side is nullable: about 0.6% of live intervals have no close
    day or time (an opening with no listed end, e.g. 24-hour venues), while
    the open side was never null across 4,107 intervals.
    """

    model_config = _BELI_SHAPED

    open_day: int
    open_time: str
    close_day: int | None = None
    close_time: str | None = None


class Distinction(BaseModel):
    """An award or list placement Beli shows on a venue (e.g. a "best of"
    list for a given year). Display styling fields are ignored."""

    model_config = _BELI_SHAPED

    display_name: str
    distinction_type: str | None = None
    year: int | None = None
    start_dt: str | None = None
    end_dt: str | None = None


class Business(BaseModel):
    """A venue as Beli models it, identical in ranking and bookmark payloads.

    `place_id` is a Google Place ID, present on every venue in the live probe;
    it is the primary key of the local store. It stays nullable here because
    nothing in the contract guarantees it, and `sync.py` decides what to do
    with a venue that lacks one.
    """

    model_config = _BELI_SHAPED

    id: int
    name: str
    place_id: str | None = None
    status: str | None = None

    lat: float | None = None
    lng: float | None = None
    tz: str | None = None

    city: str | None = None
    country: str | None = None
    neighborhood: str | None = None
    borough: str | None = None

    cuisines: list[str] = Field(default_factory=list)
    price: int | None = None
    price_key: str | None = None
    website: str | None = None
    phone_number: str | None = None
    has_res_links: bool | None = None

    # Beli's own deep link for the venue, useful for spot-checking by eye.
    quick_link: str | None = None

    businesshours_set: list[BusinessHours] = Field(default_factory=list)
    businessdistinction_set: list[Distinction] = Field(default_factory=list)


class RankingEntry(BaseModel):
    """One rating: a (business, category) pair with a score.

    `score` is the 0-10 rating shown in the app. `value` is Beli's internal
    ranking value; it sorts identically to `score` within a category.
    `created_dt` is when the rating was made, while `latest_visit_date` is the
    last visit the user logged — the two differ for about half of all rows,
    so they must not be conflated.
    """

    model_config = _BELI_SHAPED

    id: int
    business: Business
    category: str
    score: float
    value: float | None = None
    created_dt: str | None = None
    latest_visit_date: str | None = None


class BookmarkEntry(BaseModel):
    """One want-to-try bookmark. `start_dt` is when it was bookmarked."""

    model_config = _BELI_SHAPED

    id: int
    business: Business
    category: str
    start_dt: str | None = None


class ResultsPage(BaseModel):
    """One page of a Django REST Framework list endpoint.

    /api/get-ranking/ returns `{results: [...]}` with every row inlined and no
    `count` or `next`. The full DRF envelope is still accepted so that
    pagination, if Beli ever turns it on, is followed rather than truncated.
    """

    model_config = _BELI_SHAPED

    results: list[dict[str, Any]]
    count: int | None = None
    next: str | None = None
    previous: str | None = None


def valid_coordinates(business: Business) -> tuple[float | None, float | None]:
    """Return the venue's coordinates, or (None, None) if they are unusable.

    Out-of-range values are discarded rather than clamped: a clamped
    coordinate would put the venue somewhere it is not, which a distance
    query would then silently trust.
    """
    latitude, longitude = business.lat, business.lng
    if latitude is None or longitude is None:
        return None, None
    if not (-90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0):
        return None, None
    return latitude, longitude


def utc_timestamp(raw: str | None) -> str | None:
    """Normalize one of Beli's ISO timestamps to UTC ISO-8601, or None."""
    if not raw:
        return None
    try:
        parsed: datetime = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat()
