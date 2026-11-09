"""The `beli` command: query your own Beli ratings and bookmarks.

Built to be called by an agent with no setup: every command prints one JSON
envelope (see `output.py`), state lives in one fixed per-user directory (see
`paths.py`), query commands sync from Beli on their own when the local
snapshot is missing or stale (see `sync.py`), and an expired session is
renewed from the keychain password (see `session.py`).

The only command that needs a human is `beli auth login`, once.
"""

from __future__ import annotations

import csv
import functools
import getpass
import json
import os
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from datetime import timedelta
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Final, TypeVar

import typer

from .auth import (
    CredentialConfigError,
    PasswordCredentials,
    TokenPair,
    credentials_from_env,
    normalize_e164,
    read_tokens,
    write_tokens,
)
from .client import BeliClient
from .config import CATEGORY_LABELS
from .credentials import (
    CredentialStoreError,
    forget_credentials,
    load_credentials,
    save_credentials,
    stored_identifier,
)
from .env import load_env_file
from .errors import BeliAuthError, BeliError
from .output import CliFailure, ExitCode, emit, emit_failure, failure_from
from .paths import StatePaths, state_paths
from .queries import (
    Place,
    PlaceQuery,
    load_places,
    lookup_place,
    match_summary,
    place_detail,
    run_query,
    summarize,
)
from .schema_info import describe
from .store import connect_readonly, read_meta
from .sync import MAX_SNAPSHOT_AGE, SyncResult, ensure_fresh, run_sync, snapshot_age
from .transport import ThrottledTransport

SQL_ROW_CAP: Final = 1000
AMBIGUOUS_CANDIDATE_CAP: Final = 25

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Query your own Beli ratings and bookmarks. Every command prints JSON. "
         "Start with `beli schema`.",
)
auth_app = typer.Typer(no_args_is_help=True, help="Manage the saved Beli login.")
app.add_typer(auth_app, name="auth")


class Status(str, Enum):
    all = "all"
    rated = "rated"
    bookmarked = "bookmarked"


class Sort(str, Enum):
    score = "score"
    rated = "rated"
    bookmarked = "bookmarked"
    visited = "visited"
    name = "name"
    distance = "distance"


class GroupBy(str, Enum):
    category = "category"
    city = "city"
    neighborhood = "neighborhood"
    cuisine = "cuisine"
    country = "country"


class ExportFormat(str, Enum):
    json = "json"
    csv = "csv"


RefreshOption = Annotated[
    bool, typer.Option("--refresh", help="Sync from Beli first, even if the snapshot is fresh.")
]

F = TypeVar("F", bound=Callable[..., Any])


def agent_command(name: str) -> Callable[[F], F]:
    """Route every exception from a command into the JSON failure contract.

    `functools.wraps` keeps the original signature visible to typer, which
    builds the command's options from it.
    """

    def decorate(function: F) -> F:
        @functools.wraps(function)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return function(*args, **kwargs)
            except (SystemExit, KeyboardInterrupt, typer.Exit):
                raise
            except Exception as exc:  # noqa: BLE001 — the contract is "always JSON"
                emit_failure(name, failure_from(exc))

        return wrapper  # type: ignore[return-value]

    return decorate


# ---- snapshot access --------------------------------------------------------


def _hours(age: timedelta) -> float:
    return round(age.total_seconds() / 3600, 2)


def _open_snapshot(refresh: bool) -> tuple[sqlite3.Connection, dict[str, Any]]:
    """Make sure a snapshot exists (syncing if needed) and open it read-only.

    A failed automatic sync is not fatal when an older snapshot exists: the
    command answers from it and says so in `meta.warnings`, because stale
    ratings are far more useful to an agent than no ratings.
    """
    paths: StatePaths = state_paths()
    warnings: list[str] = []
    synced_now: bool = False
    try:
        synced_now = ensure_fresh(paths, force=refresh) is not None
    except (BeliError, CredentialStoreError) as exc:
        if read_meta(paths.database) is None:
            raise
        failure: CliFailure = failure_from(exc)
        warnings.append(
            f"Automatic sync failed ({failure.error_type}): {failure.message} "
            f"Answering from the previous snapshot. {failure.hint or ''}".strip()
        )

    database_meta: dict[str, str] | None = read_meta(paths.database)
    age: timedelta | None = snapshot_age(paths)
    if database_meta is None or age is None:
        raise CliFailure("no_snapshot", "No local snapshot could be created.", ExitCode.UNEXPECTED)
    meta: dict[str, Any] = {
        "synced_at": database_meta["synced_at"],
        "snapshot_age_hours": _hours(age),
        "synced_now": synced_now,
        "warnings": warnings,
    }
    return connect_readonly(paths.database), meta


def _load_snapshot_places(refresh: bool) -> tuple[list[Place], dict[str, Any]]:
    connection, meta = _open_snapshot(refresh)
    with closing(connection):
        return load_places(connection), meta


# ---- query commands ---------------------------------------------------------


def _parse_near(near: str | None) -> tuple[float, float] | None:
    if near is None:
        return None
    try:
        latitude_text, longitude_text = near.split(",")
        latitude, longitude = float(latitude_text), float(longitude_text)
    except ValueError:
        raise CliFailure(
            "usage", f"--near must be LAT,LNG (e.g. 40.6782,-73.9442), got {near!r}", ExitCode.USAGE
        ) from None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise CliFailure("usage", f"--near is out of range: {near!r}", ExitCode.USAGE)
    return latitude, longitude


def _parse_categories(categories: list[str] | None) -> frozenset[str]:
    codes: frozenset[str] = frozenset(code.upper() for code in categories or [])
    unknown: frozenset[str] = codes - CATEGORY_LABELS.keys()
    if unknown:
        raise CliFailure(
            "usage",
            f"Unknown category {sorted(unknown)}. Use one of {sorted(CATEGORY_LABELS)}.",
            ExitCode.USAGE,
        )
    return codes


@app.command("places")
@agent_command("places")
def places_command(
    status: Annotated[Status, typer.Option(help="Rated, bookmarked, or both.")] = Status.all,
    category: Annotated[
        list[str] | None,
        typer.Option("--category", "-c", help="RES, COF, DES, BAR or BAK. Repeatable."),
    ] = None,
    city: Annotated[str | None, typer.Option(help="City or borough contains this text.")] = None,
    neighborhood: Annotated[str | None, typer.Option(help="Neighborhood contains this text.")] = None,
    cuisine: Annotated[str | None, typer.Option(help="Any cuisine contains this text.")] = None,
    search: Annotated[
        str | None, typer.Option(help="Name, cuisine, neighborhood or city contains this text.")
    ] = None,
    min_score: Annotated[float | None, typer.Option(min=0, max=10, help="Minimum score.")] = None,
    max_score: Annotated[float | None, typer.Option(min=0, max=10, help="Maximum score.")] = None,
    open_only: Annotated[bool, typer.Option("--open-only", help="Exclude closed places.")] = False,
    near: Annotated[
        str | None, typer.Option(help="LAT,LNG; adds distance_km and sorts by it.")
    ] = None,
    within: Annotated[
        float | None, typer.Option(min=0, help="Kilometres from --near. Requires --near.")
    ] = None,
    sort: Annotated[
        Sort | None, typer.Option(help="Default: distance with --near, else score.")
    ] = None,
    limit: Annotated[int, typer.Option(min=0, help="Maximum places returned; 0 = all.")] = 50,
    refresh: RefreshOption = False,
) -> None:
    """Find places matching filters. Scores/sorts use only the --category ratings if given."""
    location: tuple[float, float] | None = _parse_near(near)
    if within is not None and location is None:
        raise CliFailure("usage", "--within needs --near.", ExitCode.USAGE)
    if sort is Sort.distance and location is None:
        raise CliFailure("usage", "--sort distance needs --near.", ExitCode.USAGE)

    query = PlaceQuery(
        status=status.value,
        categories=_parse_categories(category),
        city=city,
        neighborhood=neighborhood,
        cuisine=cuisine,
        search=search,
        min_score=min_score,
        max_score=max_score,
        open_only=open_only,
        near=location,
        within_km=within,
        sort=sort.value if sort else None,
        limit=limit,
    )
    all_places, meta = _load_snapshot_places(refresh)
    page, total = run_query(all_places, query)
    emit("places", [match_summary(match) for match in page], {**meta, "count": len(page), "total": total})


@app.command("place")
@agent_command("place")
def place_command(
    query: Annotated[str, typer.Argument(help="Google place_id, Beli id, or name.")],
    refresh: RefreshOption = False,
) -> None:
    """Everything about one place: details, hours, distinctions, ratings, bookmarks."""
    all_places, meta = _load_snapshot_places(refresh)
    found: list[Place] = lookup_place(all_places, query)
    if not found:
        raise CliFailure(
            "not_found", f"No place matches {query!r}.", ExitCode.NOT_FOUND,
            hint="Try `beli places --search <term>`.",
        )
    if len(found) > 1:
        candidates: list[dict[str, Any]] = [
            {"beli_id": p.beli_id, "place_id": p.place_id, "name": p.name,
             "city": p.city, "neighborhood": p.neighborhood}
            for p in found[:AMBIGUOUS_CANDIDATE_CAP]
        ]
        raise CliFailure(
            "ambiguous", f"{len(found)} places match {query!r}.", ExitCode.NOT_FOUND,
            hint="Repeat with a beli_id or place_id from details.candidates.",
            details={"total": len(found), "candidates": candidates},
        )
    emit("place", place_detail(found[0]), meta)


@app.command("stats")
@agent_command("stats")
def stats_command(
    by: Annotated[GroupBy | None, typer.Option(help="Also break the totals down by this.")] = None,
    refresh: RefreshOption = False,
) -> None:
    """Totals and average scores, overall and per category, optionally grouped."""
    all_places, meta = _load_snapshot_places(refresh)
    emit("stats", summarize(all_places, by.value if by else None), meta)


@app.command("export")
@agent_command("export")
def export_command(
    format_: Annotated[
        ExportFormat, typer.Option("--format", help="json or csv. csv requires --out.")
    ] = ExportFormat.json,
    out: Annotated[Path | None, typer.Option(help="Write to this file instead of stdout.")] = None,
    refresh: RefreshOption = False,
) -> None:
    """Every place in full, for handing to another tool."""
    if format_ is ExportFormat.csv and out is None:
        raise CliFailure("usage", "--format csv needs --out PATH.", ExitCode.USAGE)
    all_places, meta = _load_snapshot_places(refresh)
    details: list[dict[str, Any]] = [place_detail(place) for place in all_places]
    if out is None:
        emit("export", details, {**meta, "count": len(details)})
        return

    if format_ is ExportFormat.csv:
        _write_csv(out, all_places)
    else:
        out.write_text(json.dumps(details, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    emit("export", {"path": str(out.resolve()), "format": format_.value, "places": len(details)}, meta)


def _write_csv(destination: Path, all_places: list[Place]) -> None:
    """One row per place; multi-valued fields are joined with '; '."""
    columns: list[str] = [
        "beli_id", "place_id", "name", "best_score", "rated_categories", "bookmarked_categories",
        "last_visited", "city", "neighborhood", "country", "latitude", "longitude", "cuisines",
        "price", "status", "is_closed", "website", "phone", "beli_url", "distinctions",
    ]
    with destination.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for place in all_places:
            writer.writerow({
                "beli_id": place.beli_id,
                "place_id": place.place_id,
                "name": place.name,
                "best_score": max((r.score for r in place.ratings), default=""),
                "rated_categories": "; ".join(r.category for r in place.ratings),
                "bookmarked_categories": "; ".join(b.category for b in place.bookmarks),
                "last_visited": max((r.last_visited for r in place.ratings if r.last_visited), default=""),
                "city": place.city or "",
                "neighborhood": place.neighborhood or "",
                "country": place.country or "",
                "latitude": "" if place.latitude is None else place.latitude,
                "longitude": "" if place.longitude is None else place.longitude,
                "cuisines": "; ".join(place.cuisines),
                "price": "" if place.price is None else place.price,
                "status": place.status or "",
                "is_closed": int(place.is_closed),
                "website": place.website or "",
                "phone": place.phone or "",
                "beli_url": place.beli_url or "",
                "distinctions": "; ".join(d["name"] for d in place.distinctions),
            })


@app.command("sql")
@agent_command("sql")
def sql_command(
    statement: Annotated[str, typer.Argument(help="One read-only SQL statement.")],
    refresh: RefreshOption = False,
) -> None:
    """Run read-only SQL against the snapshot. `beli schema` lists tables and columns."""
    connection, meta = _open_snapshot(refresh)
    with closing(connection):
        try:
            cursor: sqlite3.Cursor = connection.execute(statement)
            columns: list[str] = [column[0] for column in cursor.description or []]
            fetched: list[sqlite3.Row] = cursor.fetchmany(SQL_ROW_CAP + 1)
        except sqlite3.Error as exc:
            raise CliFailure(
                "sql_error", f"{type(exc).__name__}: {exc}", ExitCode.USAGE,
                hint="The snapshot is read-only and takes one statement. "
                     "Run `beli schema` for tables and columns.",
            ) from None
    rows: list[dict[str, Any]] = [dict(zip(columns, tuple(row))) for row in fetched[:SQL_ROW_CAP]]
    truncated: bool = len(fetched) > SQL_ROW_CAP
    emit("sql", {"columns": columns, "rows": rows}, {**meta, "row_count": len(rows), "truncated": truncated})


# ---- orientation and maintenance -------------------------------------------


@app.command("schema")
@agent_command("schema")
def schema_command() -> None:
    """Describe every command, table, column and exit code. Needs no network."""
    emit("schema", describe(typer.main.get_command(app)))


@app.command("status")
@agent_command("status")
def status_command() -> None:
    """Login and snapshot state. Needs no network."""
    paths: StatePaths = state_paths()
    tokens: TokenPair | None = read_tokens(paths.tokens)
    try:
        password_saved: bool = load_credentials(paths) is not None
        keychain_error: str | None = None
    except CredentialStoreError as exc:
        password_saved, keychain_error = False, str(exc)

    expires_at = tokens.refresh_expires_at if tokens else None
    database_meta: dict[str, str] | None = read_meta(paths.database)
    age: timedelta | None = snapshot_age(paths)
    snapshot: dict[str, Any] | None = None
    if database_meta is not None and age is not None:
        snapshot = {
            "path": str(paths.database),
            "synced_at": database_meta["synced_at"],
            "age_hours": _hours(age),
            "fresh": age < MAX_SNAPSHOT_AGE,
            "places": int(database_meta["places"]),
            "ratings": int(database_meta["ratings"]),
            "bookmarks": int(database_meta["bookmarks"]),
        }
    emit("status", {
        "state_dir": str(paths.root),
        "auth": {
            "identifier": stored_identifier(paths),
            "password_saved": password_saved,
            "keychain_error": keychain_error,
            "session_expires_at": expires_at.isoformat() if expires_at else None,
            "can_reauthenticate": password_saved,
        },
        "snapshot": snapshot,
    })


@app.command("sync")
@agent_command("sync")
def sync_command() -> None:
    """Pull ratings and bookmarks from Beli now (about 10 requests, a few seconds)."""
    result: SyncResult = run_sync(state_paths())
    emit("sync", asdict(result))


# ---- auth -------------------------------------------------------------------


def _prompt_identifier() -> str:
    if not sys.stdin.isatty():
        raise CliFailure(
            "usage",
            "No credentials given and no terminal to prompt from.",
            ExitCode.USAGE,
            hint="Pass --email/--phone with BELI_PASSWORD set, or run interactively.",
        )
    return typer.prompt("Beli email or phone (+country code)", err=True).strip()


def _login_credentials(email: str | None, phone: str | None) -> PasswordCredentials:
    """Resolve credentials from flags, then the environment / .env, then a prompt.

    A `.env` in the current directory is read here and only here: it is a
    convenience for the one-time setup, not something later commands depend on.
    """
    load_env_file()
    if not email and not phone:
        try:
            from_env: PasswordCredentials | None = credentials_from_env()
        except CredentialConfigError as exc:
            raise CliFailure("usage", str(exc), ExitCode.USAGE) from None
        if from_env is not None:
            return from_env

    identifier: str = phone or email or _prompt_identifier()
    password: str = _password_from_env_or_prompt()
    if identifier.startswith("+") or phone:
        normalized: str | None = normalize_e164(identifier)
        if normalized is None:
            raise CliFailure(
                "usage", "Phone must be E.164, e.g. +14155551234.", ExitCode.USAGE
            )
        return PasswordCredentials(password=password, phone_no=normalized)
    return PasswordCredentials(password=password, email=identifier)


def _password_from_env_or_prompt() -> str:
    from_env: str | None = os.environ.get("BELI_PASSWORD")
    if from_env:
        return from_env
    if not sys.stdin.isatty():
        raise CliFailure("usage", "BELI_PASSWORD is not set and there is no terminal.", ExitCode.USAGE)
    password: str = getpass.getpass("Beli password (stored in the macOS Keychain): ")
    if not password:
        raise CliFailure("usage", "Password cannot be empty.", ExitCode.USAGE)
    return password


@auth_app.command("login")
@agent_command("auth login")
def auth_login_command(
    email: Annotated[str | None, typer.Option(help="Beli account email.")] = None,
    phone: Annotated[str | None, typer.Option(help="Beli account phone, E.164.")] = None,
) -> None:
    """Log in once: saves the password to the keychain, then runs a first sync."""
    credentials: PasswordCredentials = _login_credentials(email, phone)
    with ThrottledTransport() as transport:
        client = BeliClient(transport)
        try:
            client.login(credentials)
        except BeliAuthError as exc:
            raise CliFailure(
                "login_rejected", str(exc), ExitCode.AUTH_REQUIRED,
                hint="Check the email/phone and password. Beli throttles repeated logins, "
                     "so wait a minute between attempts.",
            ) from None

    paths: StatePaths = state_paths()
    write_tokens(paths.tokens, client.tokens)
    warnings: list[str] = []
    try:
        identifier: str = save_credentials(paths, credentials)
        password_saved = True
    except CredentialStoreError as exc:
        identifier = credentials.phone_no or credentials.email or ""
        password_saved = False
        warnings.append(f"{exc} The session works for 7 days but will not renew itself.")

    result: SyncResult = run_sync(paths)
    expires_at = client.tokens.refresh_expires_at
    emit("auth login", {
        "identifier": identifier,
        "password_saved": password_saved,
        "session_expires_at": expires_at.isoformat() if expires_at else None,
        "sync": asdict(result),
    }, {"warnings": warnings})


@auth_app.command("logout")
@agent_command("auth logout")
def auth_logout_command() -> None:
    """Forget the saved password and session. The local snapshot is kept."""
    paths: StatePaths = state_paths()
    forget_credentials(paths)
    paths.tokens.unlink(missing_ok=True)
    emit("auth logout", {"logged_out": True, "snapshot_kept": str(paths.database)})


if __name__ == "__main__":
    app()
