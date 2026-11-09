"""Querying the local snapshot: load places, filter, sort, summarize.

Data model
----------
`Place` is the read-side view of one `places` row with its `ratings` and
`bookmarks` attached — the shape every query command works in. It is built
once per CLI call by `load_places` and never mutated; filters and sorts
produce new lists.

Why filtering happens in Python, not SQL: the snapshot is a few hundred
places, so loading it whole is instant, and composing optional filters as
plain predicates is far easier to read and test than assembling SQL strings.
SQL remains available for anything the flags do not cover, via `beli sql`.

Scores: the snapshot keeps Beli's exact float (e.g. 9.0422...), and every
filter and sort uses it. Output rounds to one decimal, the precision the Beli
app displays, so what an agent reports matches what the user sees.

"Relevant" ratings/bookmarks: when categories are given, only that
category's relationships count — `--category COF --min-score 8` means a
coffee rating of at least 8, not "any rating ≥ 8 on a place that also has a
coffee rating".
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from statistics import mean
from typing import Any, Final, Literal

from .store import haversine_km

StatusFilter = Literal["all", "rated", "bookmarked"]
SortKey = Literal["score", "rated", "bookmarked", "visited", "name", "distance"]
GroupKey = Literal["category", "city", "neighborhood", "cuisine", "country"]

DISPLAY_DECIMALS: Final = 1

SORT_KEYS: Final[tuple[str, ...]] = ("score", "rated", "bookmarked", "visited", "name", "distance")
GROUP_KEYS: Final[tuple[str, ...]] = ("category", "city", "neighborhood", "cuisine", "country")


@dataclass(frozen=True)
class Rating:
    category: str
    score: float
    rank: int
    rated_at: str | None
    last_visited: str | None


@dataclass(frozen=True)
class Bookmark:
    category: str
    bookmarked_at: str | None


@dataclass(frozen=True)
class Place:
    """One place with the account's ratings and bookmarks of it."""

    beli_id: int
    place_id: str | None
    name: str
    status: str | None
    is_closed: bool
    city: str | None
    neighborhood: str | None
    borough: str | None
    country: str | None
    latitude: float | None
    longitude: float | None
    timezone: str | None
    cuisines: tuple[str, ...]
    price: int | None
    price_symbol: str | None
    website: str | None
    phone: str | None
    beli_url: str | None
    has_reservations: bool | None
    hours: tuple[dict[str, Any], ...]
    distinctions: tuple[dict[str, Any], ...]
    ratings: tuple[Rating, ...]
    bookmarks: tuple[Bookmark, ...]


@dataclass(frozen=True)
class PlaceQuery:
    """Every filter `beli places` accepts. None / empty means "no constraint"."""

    status: StatusFilter = "all"
    categories: frozenset[str] = frozenset()
    city: str | None = None
    neighborhood: str | None = None
    cuisine: str | None = None
    search: str | None = None
    min_score: float | None = None
    max_score: float | None = None
    open_only: bool = False
    near: tuple[float, float] | None = None
    within_km: float | None = None
    sort: SortKey | None = None
    limit: int = 50


@dataclass(frozen=True)
class PlaceMatch:
    """A place that passed the filters, with the values its sort depends on."""

    place: Place
    relevant_ratings: tuple[Rating, ...]
    relevant_bookmarks: tuple[Bookmark, ...]
    distance_km: float | None = field(default=None)

    @property
    def best_score(self) -> float | None:
        return max((r.score for r in self.relevant_ratings), default=None)


# ---- loading ----------------------------------------------------------------


def load_places(connection: sqlite3.Connection) -> list[Place]:
    """Read the whole snapshot into `Place` objects, ordered by name."""
    ratings_by_place: dict[int, list[Rating]] = defaultdict(list)
    for row in connection.execute("SELECT * FROM ratings ORDER BY category, rank"):
        ratings_by_place[row["beli_id"]].append(
            Rating(row["category"], row["score"], row["rank"], row["rated_at"], row["last_visited"])
        )
    bookmarks_by_place: dict[int, list[Bookmark]] = defaultdict(list)
    for row in connection.execute("SELECT * FROM bookmarks ORDER BY category"):
        bookmarks_by_place[row["beli_id"]].append(Bookmark(row["category"], row["bookmarked_at"]))

    return [
        _place_from_row(row, ratings_by_place[row["beli_id"]], bookmarks_by_place[row["beli_id"]])
        for row in connection.execute("SELECT * FROM places ORDER BY name COLLATE NOCASE")
    ]


def _place_from_row(row: sqlite3.Row, ratings: list[Rating], bookmarks: list[Bookmark]) -> Place:
    return Place(
        beli_id=row["beli_id"],
        place_id=row["place_id"],
        name=row["name"],
        status=row["status"],
        is_closed=bool(row["is_closed"]),
        city=row["city"],
        neighborhood=row["neighborhood"],
        borough=row["borough"],
        country=row["country"],
        latitude=row["latitude"],
        longitude=row["longitude"],
        timezone=row["timezone"],
        cuisines=tuple(json.loads(row["cuisines"])),
        price=row["price"],
        price_symbol=row["price_symbol"],
        website=row["website"],
        phone=row["phone"],
        beli_url=row["beli_url"],
        has_reservations=None if row["has_reservations"] is None else bool(row["has_reservations"]),
        hours=tuple(json.loads(row["hours"])),
        distinctions=tuple(json.loads(row["distinctions"])),
        ratings=tuple(ratings),
        bookmarks=tuple(bookmarks),
    )


# ---- filtering and sorting --------------------------------------------------


def run_query(places: list[Place], query: PlaceQuery) -> tuple[list[PlaceMatch], int]:
    """Apply `query`; return (the page of matches, total matches before limit)."""
    candidates: list[PlaceMatch] = [_as_match(place, query) for place in places]
    predicates: list[Callable[[PlaceMatch], bool]] = _predicates(query)
    matches: list[PlaceMatch] = [m for m in candidates if all(p(m) for p in predicates)]
    ordered: list[PlaceMatch] = _sort(matches, query.sort or ("distance" if query.near else "score"))
    page: list[PlaceMatch] = ordered if query.limit == 0 else ordered[: query.limit]
    return page, len(matches)


def _as_match(place: Place, query: PlaceQuery) -> PlaceMatch:
    def relevant(category: str) -> bool:
        return not query.categories or category in query.categories

    distance: float | None = (
        haversine_km(place.latitude, place.longitude, *query.near) if query.near else None
    )
    return PlaceMatch(
        place=place,
        relevant_ratings=tuple(r for r in place.ratings if relevant(r.category)),
        relevant_bookmarks=tuple(b for b in place.bookmarks if relevant(b.category)),
        distance_km=None if distance is None else round(distance, 3),
    )


def _contains(haystack: Iterable[str | None], needle: str) -> bool:
    folded: str = needle.casefold()
    return any(value and folded in value.casefold() for value in haystack)


def _predicates(query: PlaceQuery) -> list[Callable[[PlaceMatch], bool]]:
    """One predicate per active filter; an inactive filter adds nothing."""
    predicates: list[Callable[[PlaceMatch], bool]] = []

    if query.status == "rated":
        predicates.append(lambda m: bool(m.relevant_ratings))
    elif query.status == "bookmarked":
        predicates.append(lambda m: bool(m.relevant_bookmarks))
    elif query.categories:
        predicates.append(lambda m: bool(m.relevant_ratings or m.relevant_bookmarks))

    if query.city:
        city = query.city
        predicates.append(lambda m: _contains((m.place.city, m.place.borough), city))
    if query.neighborhood:
        neighborhood = query.neighborhood
        predicates.append(lambda m: _contains((m.place.neighborhood,), neighborhood))
    if query.cuisine:
        cuisine = query.cuisine
        predicates.append(lambda m: _contains(m.place.cuisines, cuisine))
    if query.search:
        term = query.search
        predicates.append(
            lambda m: _contains(
                (m.place.name, m.place.neighborhood, m.place.city, m.place.borough, *m.place.cuisines),
                term,
            )
        )
    if query.min_score is not None:
        floor = query.min_score
        predicates.append(lambda m: m.best_score is not None and m.best_score >= floor)
    if query.max_score is not None:
        ceiling = query.max_score
        predicates.append(lambda m: m.best_score is not None and m.best_score <= ceiling)
    if query.open_only:
        predicates.append(lambda m: not m.place.is_closed)
    if query.within_km is not None:
        radius = query.within_km
        predicates.append(lambda m: m.distance_km is not None and m.distance_km <= radius)

    return predicates


def _sort(matches: list[PlaceMatch], sort: str) -> list[PlaceMatch]:
    """Sort with missing values always last, ties broken by name."""
    by_name: list[PlaceMatch] = sorted(matches, key=lambda m: m.place.name.casefold())
    if sort == "name":
        return by_name

    key_and_direction: dict[str, tuple[Callable[[PlaceMatch], Any], bool]] = {
        "score": (lambda m: m.best_score, True),
        "rated": (lambda m: max((r.rated_at for r in m.relevant_ratings if r.rated_at), default=None), True),
        "bookmarked": (lambda m: max((b.bookmarked_at for b in m.relevant_bookmarks if b.bookmarked_at), default=None), True),
        "visited": (lambda m: max((r.last_visited for r in m.relevant_ratings if r.last_visited), default=None), True),
        "distance": (lambda m: m.distance_km, False),
    }
    key, descending = key_and_direction[sort]
    present: list[PlaceMatch] = [m for m in by_name if key(m) is not None]
    missing: list[PlaceMatch] = [m for m in by_name if key(m) is None]
    return sorted(present, key=key, reverse=descending) + missing


# ---- lookup -----------------------------------------------------------------


def lookup_place(places: list[Place], query: str) -> list[Place]:
    """Find places by Google place_id, Beli id, exact name, then name substring.

    Tiers are tried in order and the first non-empty one wins, so an exact
    identifier never comes back mixed with fuzzy name matches.
    """
    needle: str = query.strip()
    folded: str = needle.casefold()
    tiers: list[Callable[[Place], bool]] = [
        lambda p: p.place_id == needle,
        lambda p: needle.isdigit() and p.beli_id == int(needle),
        lambda p: p.name.casefold() == folded,
        lambda p: folded in p.name.casefold(),
    ]
    for tier in tiers:
        found: list[Place] = [place for place in places if tier(place)]
        if found:
            return found
    return []


# ---- statistics -------------------------------------------------------------


def summarize(places: list[Place], group_by: GroupKey | None) -> dict[str, Any]:
    """Totals, per-category breakdown, and optionally a grouping."""
    all_ratings: list[Rating] = [r for p in places for r in p.ratings]
    all_bookmarks: list[Bookmark] = [b for p in places for b in p.bookmarks]
    categories: list[str] = sorted({r.category for r in all_ratings} | {b.category for b in all_bookmarks})

    summary: dict[str, Any] = {
        "places": len(places),
        "rated_places": sum(1 for p in places if p.ratings),
        "bookmarked_places": sum(1 for p in places if p.bookmarks),
        "ratings": len(all_ratings),
        "bookmarks": len(all_bookmarks),
        "average_score": _average(r.score for r in all_ratings),
        "closed_places": sum(1 for p in places if p.is_closed),
        "by_category": {
            category: {
                "ratings": sum(1 for r in all_ratings if r.category == category),
                "bookmarks": sum(1 for b in all_bookmarks if b.category == category),
                "average_score": _average(r.score for r in all_ratings if r.category == category),
            }
            for category in categories
        },
    }
    if group_by:
        summary["group_by"] = group_by
        summary["groups"] = _groups(places, group_by)
    return summary


def _average(scores: Iterable[float]) -> float | None:
    values: list[float] = list(scores)
    return round(mean(values), 2) if values else None


def _group_keys(place: Place, group_by: GroupKey) -> list[str]:
    """The group(s) a place belongs to; a place counts once per cuisine."""
    if group_by == "cuisine":
        return list(place.cuisines) or ["(none)"]
    if group_by == "category":
        return sorted({r.category for r in place.ratings} | {b.category for b in place.bookmarks})
    value: str | None = {"city": place.city, "neighborhood": place.neighborhood, "country": place.country}[group_by]
    return [value or "(none)"]


def _groups(places: list[Place], group_by: GroupKey) -> list[dict[str, Any]]:
    members: dict[str, list[Place]] = defaultdict(list)
    for place in places:
        for key in _group_keys(place, group_by):
            members[key].append(place)
    rows: list[dict[str, Any]] = [
        {
            "key": key,
            "places": len(group),
            "rated": sum(1 for p in group if p.ratings),
            "bookmarked": sum(1 for p in group if p.bookmarks),
            "average_score": _average(r.score for p in group for r in p.ratings),
        }
        for key, group in members.items()
    ]
    return sorted(rows, key=lambda row: (-row["places"], row["key"]))


# ---- output shapes ----------------------------------------------------------


def match_summary(match: PlaceMatch) -> dict[str, Any]:
    """Compact per-place row for list output. Hours are left to `beli place`."""
    place: Place = match.place
    summary: dict[str, Any] = {
        "beli_id": place.beli_id,
        "place_id": place.place_id,
        "name": place.name,
        "best_score": _display_score(match.best_score),
        "city": place.city,
        "neighborhood": place.neighborhood,
        "country": place.country,
        "cuisines": list(place.cuisines),
        "price": place.price,
        "status": place.status,
        "is_closed": place.is_closed,
        "latitude": place.latitude,
        "longitude": place.longitude,
        "ratings": [_rating_dict(r) for r in place.ratings],
        "bookmarks": [_bookmark_dict(b) for b in place.bookmarks],
        "distinctions": [d["name"] for d in place.distinctions],
    }
    if match.distance_km is not None:
        summary["distance_km"] = match.distance_km
    return summary


def place_detail(place: Place) -> dict[str, Any]:
    """Everything known about one place."""
    return {
        "beli_id": place.beli_id,
        "place_id": place.place_id,
        "name": place.name,
        "status": place.status,
        "is_closed": place.is_closed,
        "city": place.city,
        "neighborhood": place.neighborhood,
        "borough": place.borough,
        "country": place.country,
        "latitude": place.latitude,
        "longitude": place.longitude,
        "timezone": place.timezone,
        "cuisines": list(place.cuisines),
        "price": place.price,
        "price_symbol": place.price_symbol,
        "website": place.website,
        "phone": place.phone,
        "beli_url": place.beli_url,
        "has_reservations": place.has_reservations,
        "hours": list(place.hours),
        "distinctions": list(place.distinctions),
        "ratings": [_rating_dict(r) for r in place.ratings],
        "bookmarks": [_bookmark_dict(b) for b in place.bookmarks],
    }


def _display_score(score: float | None) -> float | None:
    return None if score is None else round(score, DISPLAY_DECIMALS)


def _rating_dict(rating: Rating) -> dict[str, Any]:
    return {
        "category": rating.category,
        "score": _display_score(rating.score),
        "rank": rating.rank,
        "rated_at": rating.rated_at,
        "last_visited": rating.last_visited,
    }


def _bookmark_dict(bookmark: Bookmark) -> dict[str, Any]:
    return {"category": bookmark.category, "bookmarked_at": bookmark.bookmarked_at}
