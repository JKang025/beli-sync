"""End-to-end CLI behaviour: the JSON contract an agent relies on.

Each test drives `beli` the way an agent would — arguments in, JSON envelope
and exit code out — against a mocked Beli backend, an isolated state dir and
an in-memory keychain (see conftest.py).
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner, Result

from belisync.auth import TokenPair, write_tokens
from belisync.cli import app
from belisync.config import API_HOST
from belisync.credentials import KEYRING_SERVICE
from belisync.paths import state_paths
from belisync.store import TABLE_DOCS, write_database
from belisync.sync import build_snapshot
from tests.conftest import MemoryKeyring
from tests.factories import make_access_token, make_refresh_token, mock_beli, sample_account

runner = CliRunner()


def beli(*args: str) -> Result:
    return runner.invoke(app, list(args))


def ok_envelope(result: Result) -> dict[str, Any]:
    assert result.exit_code == 0, result.stderr
    envelope: dict[str, Any] = json.loads(result.stdout)
    assert envelope["ok"] is True
    return envelope


def error_envelope(result: Result, exit_code: int) -> dict[str, Any]:
    assert result.exit_code == exit_code, (result.stdout, result.stderr)
    envelope: dict[str, Any] = json.loads(result.stderr)
    assert envelope["ok"] is False
    return envelope["error"]


def store_tokens() -> None:
    write_tokens(
        state_paths().tokens,
        TokenPair(access=make_access_token(), refresh=make_refresh_token(), fetched_at=time.time()),
    )


def write_snapshot(age: timedelta) -> None:
    rankings, bookmarks = sample_account()
    synced_at = (datetime.now(timezone.utc) - age).isoformat()
    write_database(
        state_paths().database, build_snapshot(rankings, bookmarks),
        {"synced_at": synced_at, "places": "5", "ratings": "5", "bookmarks": "1"},
    )


# ---- zero-setup querying -----------------------------------------------------


@respx.mock
def test_first_query_syncs_automatically_then_answers() -> None:
    store_tokens()
    mock_beli(*sample_account())

    envelope = ok_envelope(beli("places", "--status", "rated", "--limit", "2"))

    assert envelope["command"] == "places"
    assert envelope["meta"]["synced_now"] is True
    assert envelope["meta"]["total"] == 4
    assert [p["name"] for p in envelope["data"]] == ["Lucali", "Devocion"]


@respx.mock
def test_fresh_snapshot_answers_with_no_network_calls() -> None:
    write_snapshot(timedelta(minutes=5))  # respx has no routes: any request would fail
    envelope = ok_envelope(beli("places", "--cuisine", "sushi"))
    assert envelope["meta"]["synced_now"] is False
    assert [p["name"] for p in envelope["data"]] == ["Sushi Far"]


@respx.mock
def test_failed_auto_sync_answers_from_the_old_snapshot_with_a_warning() -> None:
    """Stale data beats no data; the agent is told exactly what happened."""
    write_snapshot(timedelta(days=3))
    store_tokens()
    respx.post(url__regex=r".*/api/token/refresh/").mock(return_value=httpx.Response(503))

    envelope = ok_envelope(beli("places"))

    assert envelope["meta"]["synced_now"] is False
    assert envelope["meta"]["snapshot_age_hours"] > 70
    assert "Automatic sync failed (unavailable)" in envelope["meta"]["warnings"][0]
    assert len(envelope["data"]) == 5


@respx.mock
def test_no_login_and_no_snapshot_exits_auth_required() -> None:
    error = error_envelope(beli("places"), exit_code=3)
    assert error["type"] == "auth_required"
    assert "beli auth login" in error["hint"]


# ---- individual commands -----------------------------------------------------


def test_place_returns_full_detail_including_hours() -> None:
    write_snapshot(timedelta(minutes=1))
    envelope = ok_envelope(beli("place", "lucali"))
    assert envelope["data"]["place_id"] == "ChIJ_10"
    assert envelope["data"]["hours"][0]["open_time"] == "17:00:00"
    assert envelope["data"]["ratings"][0]["score"] == 9.4


def test_ambiguous_place_lists_candidates_and_exits_not_found() -> None:
    write_snapshot(timedelta(minutes=1))
    error = error_envelope(beli("place", "a"), exit_code=6)
    assert error["type"] == "ambiguous"
    assert {c["name"] for c in error["details"]["candidates"]} >= {"Lucali", "Old Haunt"}


def test_unknown_category_is_a_usage_error() -> None:
    write_snapshot(timedelta(minutes=1))
    error = error_envelope(beli("places", "--category", "PIZZA"), exit_code=2)
    assert "Unknown category" in error["message"]


def test_within_without_near_is_a_usage_error() -> None:
    error = error_envelope(beli("places", "--within", "2"), exit_code=2)
    assert "--within needs --near" in error["message"]


def test_sql_reads_and_has_distance_function() -> None:
    write_snapshot(timedelta(minutes=1))
    envelope = ok_envelope(beli(
        "sql",
        "SELECT name, round(distance_km(latitude, longitude, 40.6795, -73.9992), 1) AS km "
        "FROM place_summary WHERE is_bookmarked",
    ))
    assert envelope["data"]["columns"] == ["name", "km"]
    assert envelope["data"]["rows"] == [{"name": "Wanted Spot", "km": 1.8}]


def test_sql_cannot_modify_the_snapshot() -> None:
    write_snapshot(timedelta(minutes=1))
    error = error_envelope(beli("sql", "DELETE FROM places"), exit_code=2)
    assert error["type"] == "sql_error"
    assert "readonly" in error["message"].lower()


def test_stats_groups_by_city() -> None:
    write_snapshot(timedelta(minutes=1))
    envelope = ok_envelope(beli("stats", "--by", "city"))
    assert envelope["data"]["ratings"] == 5
    assert {g["key"] for g in envelope["data"]["groups"]} == {"New York", "Tokyo"}


def test_csv_export_requires_out_and_writes_one_row_per_place(tmp_path: Any) -> None:
    write_snapshot(timedelta(minutes=1))
    error_envelope(beli("export", "--format", "csv"), exit_code=2)

    destination = tmp_path / "places.csv"
    envelope = ok_envelope(beli("export", "--format", "csv", "--out", str(destination)))
    lines = destination.read_text().splitlines()
    assert envelope["data"]["places"] == 5
    assert len(lines) == 6  # header + 5 places
    assert "BAK; COF" in destination.read_text() or "COF; BAK" in destination.read_text()


def test_schema_documents_every_command_and_every_column() -> None:
    """If a column is added to the DDL, it must be documented for agents."""
    write_snapshot(timedelta(minutes=1))
    schema = ok_envelope(beli("schema"))["data"]

    commands = {c["command"] for c in schema["commands"]}
    assert {"beli places", "beli place", "beli sql", "beli auth login"} <= commands
    assert set(schema["exit_codes"]) == {"0", "1", "2", "3", "4", "5", "6"}

    connection = sqlite3.connect(state_paths().database)
    for table in ("places", "ratings", "bookmarks", "sync_meta"):
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        documented = set(TABLE_DOCS[table]) - {"_"}
        assert columns == documented, f"{table}: undocumented {columns - documented}"


# ---- auth --------------------------------------------------------------------


@respx.mock
def test_login_saves_the_password_to_the_keychain_and_syncs(
    monkeypatch: pytest.MonkeyPatch, memory_keyring: MemoryKeyring
) -> None:
    monkeypatch.setenv("BELI_EMAIL", "me@example.com")
    monkeypatch.setenv("BELI_PASSWORD", "hunter2")
    mock_beli(*sample_account())

    envelope = ok_envelope(beli("auth", "login"))

    assert envelope["data"]["password_saved"] is True
    assert envelope["data"]["sync"]["ratings"] == 5
    assert memory_keyring.entries[(KEYRING_SERVICE, "me@example.com")] == "hunter2"
    assert "hunter2" not in state_paths().tokens.read_text()
    assert "hunter2" not in state_paths().account.read_text()


@respx.mock
def test_rejected_login_exits_auth_required_with_a_throttle_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BELI_EMAIL", "me@example.com")
    monkeypatch.setenv("BELI_PASSWORD", "wrong")
    respx.post(url__regex=r".*/api/token/$").mock(
        return_value=httpx.Response(401, json={"detail": "No active account found with the given credentials"})
    )
    error = error_envelope(beli("auth", "login"), exit_code=3)
    assert error["type"] == "login_rejected"
    assert "throttles" in error["hint"]


@respx.mock
def test_status_reports_login_and_snapshot_without_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BELI_EMAIL", "me@example.com")
    monkeypatch.setenv("BELI_PASSWORD", "hunter2")
    mock_beli(*sample_account())
    ok_envelope(beli("auth", "login"))

    respx.reset()  # from here on, any request would fail the test
    status = ok_envelope(beli("status"))["data"]
    assert status["auth"]["identifier"] == "me@example.com"
    assert status["auth"]["can_reauthenticate"] is True
    assert status["auth"]["session_expires_at"] is not None
    assert status["snapshot"]["places"] == 5


def test_logout_forgets_the_keychain_entry_and_keeps_the_snapshot(
    memory_keyring: MemoryKeyring,
) -> None:
    write_snapshot(timedelta(minutes=1))
    memory_keyring.set_password(KEYRING_SERVICE, "me@example.com", "pw")
    state_paths().account.write_text('{"identifier": "me@example.com", "kind": "email"}')

    ok_envelope(beli("auth", "logout"))

    assert memory_keyring.entries == {}
    assert state_paths().database.exists()


@respx.mock
def test_bookmark_request_uses_both_required_parameters() -> None:
    store_tokens()
    routes = mock_beli(*sample_account())
    ok_envelope(beli("sync"))
    sent = routes["bookmark_RES"].calls[0].request.url.params
    assert set(sent) == {"user", "category"}
    assert str(routes["bookmark_RES"].calls[0].request.url).startswith(API_HOST)
