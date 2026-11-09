"""Pull the account's ratings and bookmarks from Beli into the local store.

Flow
----
    Beli (10 requests: rankings + bookmarks for each of 5 categories)
        -> raw dicts                    BeliClient.raw_rankings / raw_bookmarks
        -> RankingEntry / BookmarkEntry validated wire models
        -> Snapshot                     build_snapshot(): pure, no I/O
        -> beli.db                      store.write_database(): atomic swap

`build_snapshot` is a pure function of the raw responses so it can be tested
without a network. Everything with side effects — the lock, the session, the
requests, the file swap — lives in `run_sync` and `ensure_fresh`.

Concurrency: agents may run several CLI calls at once, and each is its own
process. Only sync talks to Beli, so a single exclusive file lock around it is
enough to stop parallel calls from bursting past Beli's throttle; queries
never take the lock.
"""

from __future__ import annotations

import fcntl
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Final

from .auth import write_tokens
from .client import BeliClient
from .config import CATEGORY_LABELS
from .errors import BeliContractError
from .models import Business, BookmarkEntry, RankingEntry, utc_timestamp, valid_coordinates
from .paths import StatePaths
from .session import open_session
from .store import (
    BookmarkRecord,
    PlaceRecord,
    RatingRecord,
    Snapshot,
    encode_json,
    read_meta,
    write_database,
)
from .transport import ThrottledTransport

# Ratings change when the user eats somewhere new, not by the minute. Twelve
# hours keeps agent queries effectively free while catching a day's new
# ratings by the next morning; `--refresh` covers "I just rated something".
MAX_SNAPSHOT_AGE: Final = timedelta(hours=12)

CLOSED_STATUSES: Final = frozenset({"CLOSED_PERMANENTLY", "CLOSED_TEMPORARILY"})


@dataclass(frozen=True)
class SyncResult:
    """What a completed sync wrote."""

    synced_at: str
    places: int
    ratings: int
    bookmarks: int
    seconds: float


# ---- pure conversion --------------------------------------------------------


def build_snapshot(
    raw_rankings: dict[str, list[dict[str, Any]]],
    raw_bookmarks: dict[str, list[dict[str, Any]]],
) -> Snapshot:
    """Convert raw Beli responses (keyed by category code) into store rows.

    A business seen in several rows (rated in two categories, or rated and
    bookmarked) becomes one `places` row; the first occurrence wins, which is
    safe because Beli returns the same business object in every payload.
    """
    rankings: list[RankingEntry] = [
        _validate(RankingEntry, row) for rows in raw_rankings.values() for row in rows
    ]
    bookmarks: list[BookmarkEntry] = [
        _validate(BookmarkEntry, row) for rows in raw_bookmarks.values() for row in rows
    ]

    businesses: dict[int, Business] = {}
    for entry in [*rankings, *bookmarks]:
        businesses.setdefault(entry.business.id, entry.business)

    return Snapshot(
        places=[_place_record(business) for business in businesses.values()],
        ratings=_rating_records(rankings),
        bookmarks=[_bookmark_record(entry) for entry in bookmarks],
    )


def _validate(model: type[RankingEntry] | type[BookmarkEntry], row: dict[str, Any]) -> Any:
    try:
        return model.model_validate(row)
    except ValueError as exc:
        raise BeliContractError(f"Unexpected {model.__name__} shape: {exc}") from exc


def _place_record(business: Business) -> PlaceRecord:
    latitude, longitude = valid_coordinates(business)
    hours: list[dict[str, Any]] = [
        {
            "open_day": interval.open_day,
            "open_time": interval.open_time,
            "close_day": interval.close_day,
            "close_time": interval.close_time,
        }
        for interval in business.businesshours_set
    ]
    distinctions: list[dict[str, Any]] = [
        {"name": d.display_name, "type": d.distinction_type, "year": d.year}
        for d in business.businessdistinction_set
    ]
    return PlaceRecord(
        beli_id=business.id,
        place_id=business.place_id or None,
        name=business.name,
        status=business.status or None,
        is_closed=(business.status or "") in CLOSED_STATUSES,
        city=business.city or None,
        neighborhood=business.neighborhood or None,
        borough=business.borough or None,
        country=business.country or None,
        latitude=latitude,
        longitude=longitude,
        timezone=business.tz or None,
        cuisines_json=encode_json(business.cuisines),
        price=business.price,
        price_symbol=business.price_key or None,
        website=business.website or None,
        phone=business.phone_number or None,
        beli_url=business.quick_link or None,
        has_reservations=business.has_res_links,
        hours_json=encode_json(hours),
        distinctions_json=encode_json(distinctions),
    )


def _rating_records(rankings: list[RankingEntry]) -> list[RatingRecord]:
    """Derive per-category rank by score; the stable sort keeps Beli's tie order."""
    records: list[RatingRecord] = []
    for category in sorted({entry.category for entry in rankings}):
        in_category: list[RankingEntry] = [e for e in rankings if e.category == category]
        by_score: list[RankingEntry] = sorted(in_category, key=lambda entry: -entry.score)
        records.extend(
            RatingRecord(
                ranking_id=entry.id,
                beli_id=entry.business.id,
                category=entry.category,
                score=entry.score,
                rank=position,
                beli_value=entry.value,
                rated_at=utc_timestamp(entry.created_dt),
                last_visited=entry.latest_visit_date or None,
            )
            for position, entry in enumerate(by_score, start=1)
        )
    return records


def _bookmark_record(entry: BookmarkEntry) -> BookmarkRecord:
    return BookmarkRecord(
        bookmark_id=entry.id,
        beli_id=entry.business.id,
        category=entry.category,
        bookmarked_at=utc_timestamp(entry.start_dt),
    )


# ---- side effects -----------------------------------------------------------


@contextmanager
def _sync_lock(paths: StatePaths) -> Iterator[None]:
    """Hold an exclusive lock for the duration of one sync, blocking until free."""
    with open(paths.sync_lock, "w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def _fetch_all(client: BeliClient) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    raw_rankings = {category: client.raw_rankings(category) for category in CATEGORY_LABELS}
    raw_bookmarks = {category: client.raw_bookmarks(category) for category in CATEGORY_LABELS}
    return raw_rankings, raw_bookmarks


def _sync_unlocked(paths: StatePaths) -> SyncResult:
    started: float = time.monotonic()
    with ThrottledTransport() as transport:
        client: BeliClient = open_session(transport, paths)
        raw_rankings, raw_bookmarks = _fetch_all(client)
        # The access token may have been refreshed mid-sync; keep it warm.
        write_tokens(paths.tokens, client.tokens)

    snapshot: Snapshot = build_snapshot(raw_rankings, raw_bookmarks)
    synced_at: str = datetime.now(timezone.utc).isoformat()
    write_database(
        paths.database,
        snapshot,
        {
            "synced_at": synced_at,
            "account_uuid": client.user_id,
            "places": str(len(snapshot.places)),
            "ratings": str(len(snapshot.ratings)),
            "bookmarks": str(len(snapshot.bookmarks)),
        },
    )
    return SyncResult(
        synced_at=synced_at,
        places=len(snapshot.places),
        ratings=len(snapshot.ratings),
        bookmarks=len(snapshot.bookmarks),
        seconds=round(time.monotonic() - started, 2),
    )


def run_sync(paths: StatePaths) -> SyncResult:
    """Sync unconditionally, serialized against any other sync."""
    with _sync_lock(paths):
        return _sync_unlocked(paths)


def snapshot_age(paths: StatePaths) -> timedelta | None:
    """How old the current snapshot is, or None if there is no usable one."""
    meta: dict[str, str] | None = read_meta(paths.database)
    if meta is None or "synced_at" not in meta:
        return None
    synced_at: datetime = datetime.fromisoformat(meta["synced_at"])
    return datetime.now(timezone.utc) - synced_at


def ensure_fresh(paths: StatePaths, force: bool = False) -> SyncResult | None:
    """Sync if the snapshot is missing, stale, or `force` is set.

    Returns None when no sync was needed. Freshness is re-checked after the
    lock is acquired: if several agent calls arrive together, the first syncs
    and the rest find a fresh snapshot instead of each syncing in turn.
    """
    if not force and _is_fresh(paths):
        return None
    with _sync_lock(paths):
        if not force and _is_fresh(paths):
            return None
        return _sync_unlocked(paths)


def _is_fresh(paths: StatePaths) -> bool:
    age: timedelta | None = snapshot_age(paths)
    return age is not None and age < MAX_SNAPSHOT_AGE
