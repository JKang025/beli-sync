"""Snapshot building, the SQLite store, and freshness-driven syncing."""

from __future__ import annotations

import json
import sqlite3
import stat
import time
from datetime import datetime, timedelta, timezone

import pytest
import respx

from belisync.auth import PasswordCredentials, TokenPair, write_tokens
from belisync.credentials import save_credentials
from belisync.errors import AuthRequiredError
from belisync.paths import state_paths
from belisync.store import SCHEMA_VERSION, Snapshot, connect_readonly, read_meta, write_database
from belisync.sync import build_snapshot, ensure_fresh, run_sync
from tests.factories import (
    business,
    make_access_token,
    make_refresh_token,
    mock_beli,
    ranking_row,
    sample_account,
)


def write_sample_database(synced_at: datetime) -> None:
    rankings, bookmarks = sample_account()
    write_database(
        state_paths().database,
        build_snapshot(rankings, bookmarks),
        {"synced_at": synced_at.isoformat(), "places": "5", "ratings": "5", "bookmarks": "1"},
    )


def store_tokens() -> None:
    write_tokens(
        state_paths().tokens,
        TokenPair(access=make_access_token(), refresh=make_refresh_token(), fetched_at=time.time()),
    )


# ---- build_snapshot (pure) ---------------------------------------------------


def test_a_place_rated_in_two_categories_is_one_place_with_two_ratings() -> None:
    rankings, bookmarks = sample_account()
    snapshot: Snapshot = build_snapshot(rankings, bookmarks)

    cafe_ratings = [r for r in snapshot.ratings if r.beli_id == 20]
    assert sorted(r.category for r in cafe_ratings) == ["BAK", "COF"]
    assert [p.beli_id for p in snapshot.places].count(20) == 1
    assert len(snapshot.places) == 5


def test_rank_is_derived_by_score_within_each_category() -> None:
    rankings, _ = sample_account()
    snapshot = build_snapshot(rankings, {})
    res_ranks = {r.beli_id: r.rank for r in snapshot.ratings if r.category == "RES"}
    assert res_ranks == {10: 1, 40: 2, 30: 3}


def test_closed_status_sets_is_closed() -> None:
    rankings, _ = sample_account()
    snapshot = build_snapshot(rankings, {})
    closed = {p.beli_id: p.is_closed for p in snapshot.places}
    assert closed[30] is True
    assert closed[10] is False


def test_out_of_range_coordinates_are_dropped_not_clamped() -> None:
    venue = business(1, "Bad Coords", lat=999.0)
    snapshot = build_snapshot({"RES": [ranking_row(1, venue, "RES", 8.0)]}, {})
    assert snapshot.places[0].latitude is None
    assert snapshot.places[0].longitude is None


def test_hours_and_distinctions_drop_beli_internals() -> None:
    venue = business(1, "Awarded")
    venue["businessdistinction_set"] = [{
        "id": 9, "business": 1, "display_name": "Best Pizza 2025", "distinction_type": "LIST",
        "year": 2025, "background_color": "#fff", "text_color": "#000", "icon": "x",
        "start_dt": None, "end_dt": None,
    }]
    place = build_snapshot({"RES": [ranking_row(1, venue, "RES", 9.0)]}, {}).places[0]

    assert json.loads(place.distinctions_json) == [{"name": "Best Pizza 2025", "type": "LIST", "year": 2025}]
    assert set(json.loads(place.hours_json)[0]) == {"open_day", "open_time", "close_day", "close_time"}


def test_bookmark_dates_are_normalized_to_utc() -> None:
    _, bookmarks = sample_account()
    snapshot = build_snapshot({}, bookmarks)
    assert snapshot.bookmarks[0].bookmarked_at == "2026-04-01T09:00:00+00:00"


# ---- store -------------------------------------------------------------------


def test_database_records_schema_version_and_is_owner_only() -> None:
    write_sample_database(datetime.now(timezone.utc))
    database = state_paths().database

    meta = read_meta(database)
    assert meta is not None
    assert meta["schema_version"] == SCHEMA_VERSION
    assert stat.S_IMODE(database.stat().st_mode) == 0o600


def test_database_from_another_schema_version_reads_as_absent() -> None:
    write_sample_database(datetime.now(timezone.utc))
    database = state_paths().database
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE sync_meta SET value = '0' WHERE key = 'schema_version'")
    assert read_meta(database) is None


def test_read_connection_refuses_writes() -> None:
    write_sample_database(datetime.now(timezone.utc))
    connection = connect_readonly(state_paths().database)
    with pytest.raises(sqlite3.OperationalError):
        connection.execute("DELETE FROM places")


def test_distance_function_is_available_in_sql() -> None:
    write_sample_database(datetime.now(timezone.utc))
    connection = connect_readonly(state_paths().database)
    (distance,) = connection.execute(
        "SELECT distance_km(latitude, longitude, 35.6717, 139.7650) FROM places WHERE beli_id = 40"
    ).fetchone()
    assert distance == pytest.approx(0.0, abs=0.01)


# ---- syncing -----------------------------------------------------------------


@respx.mock
def test_fresh_snapshot_does_not_touch_the_network() -> None:
    """respx with no routes fails any request, so passing proves zero calls."""
    write_sample_database(datetime.now(timezone.utc))
    assert ensure_fresh(state_paths()) is None


@respx.mock
def test_stale_snapshot_is_resynced() -> None:
    write_sample_database(datetime.now(timezone.utc) - timedelta(days=2))
    store_tokens()
    rankings, bookmarks = sample_account()
    mock_beli(rankings, bookmarks)

    result = ensure_fresh(state_paths())
    assert result is not None
    assert (result.places, result.ratings, result.bookmarks) == (5, 5, 1)


@respx.mock
def test_expired_session_renews_from_the_keychain_password() -> None:
    """No tokens on disk, but a saved password: the sync logs in by itself."""
    paths = state_paths()
    save_credentials(paths, PasswordCredentials(password="pw", email="me@example.com"))
    routes = mock_beli(*sample_account())

    run_sync(paths)

    assert routes["login"].call_count == 1
    assert paths.tokens.exists()


@respx.mock
def test_no_tokens_and_no_saved_password_requires_the_user() -> None:
    with pytest.raises(AuthRequiredError, match="beli auth login"):
        run_sync(state_paths())


def test_an_opening_interval_with_no_listed_close_is_accepted() -> None:
    """Live data: 25 of 4,107 intervals have null close_day/close_time."""
    venue = business(1, "Open Late")
    venue["businesshours_set"].append(
        {"id": 2, "business": 1, "open_day": 5, "open_time": "18:00:00",
         "close_day": None, "close_time": None, "created_dt": "2024-01-01T00:00:00Z"}
    )
    place = build_snapshot({"RES": [ranking_row(1, venue, "RES", 8.0)]}, {}).places[0]
    hours = json.loads(place.hours_json)
    assert hours[1] == {"open_day": 5, "open_time": "18:00:00", "close_day": None, "close_time": None}
