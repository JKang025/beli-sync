"""The local SQLite snapshot: schema, atomic rebuild, and read-only access.

Data model
----------
One Beli business is one row in `places`. The account's relationships to it
hang off that row:

    places (beli_id PK) ──< ratings    one per (place, category) rated
                        └─< bookmarks  one per (place, category) bookmarked

A place can be rated in several categories (a cafe rated as both coffee and
bakery), bookmarked, or both, so relationships live in their own tables rather
than as columns. `place_summary` is a convenience view flattening the common
questions (is it rated? bookmarked? best score?) for ad-hoc SQL.

`places` is keyed by Beli's own business id, not the Google `place_id`: this
is a store of Beli data, and nothing guarantees Beli never maps two businesses
to one Google place. `place_id` is indexed for lookup but not unique.

Lifecycle
---------
The database is a disposable cache of what Beli returned. Every sync builds a
complete new database in a temporary file and atomically renames it over the
old one. That gives three properties for free: no schema migrations (a new
schema version just rebuilds), deletions on Beli disappear locally, and a
reader never observes a half-written database. Readers open it read-only.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final

# Bump whenever DDL below changes. A database with any other version is
# treated as absent, which makes the next query rebuild it via sync.
SCHEMA_VERSION: Final = "1"

DDL: Final = """
CREATE TABLE places (
    beli_id          INTEGER PRIMARY KEY,
    place_id         TEXT,
    name             TEXT NOT NULL,
    status           TEXT,
    is_closed        INTEGER NOT NULL,
    city             TEXT,
    neighborhood     TEXT,
    borough          TEXT,
    country          TEXT,
    latitude         REAL,
    longitude        REAL,
    timezone         TEXT,
    cuisines         TEXT NOT NULL,
    price            INTEGER,
    price_symbol     TEXT,
    website          TEXT,
    phone            TEXT,
    beli_url         TEXT,
    has_reservations INTEGER,
    hours            TEXT NOT NULL,
    distinctions     TEXT NOT NULL
);
CREATE INDEX places_place_id ON places (place_id);

CREATE TABLE ratings (
    ranking_id   INTEGER PRIMARY KEY,
    beli_id      INTEGER NOT NULL REFERENCES places (beli_id),
    category     TEXT NOT NULL,
    score        REAL NOT NULL,
    rank         INTEGER NOT NULL,
    beli_value   REAL,
    rated_at     TEXT,
    last_visited TEXT,
    UNIQUE (beli_id, category)
);

CREATE TABLE bookmarks (
    bookmark_id   INTEGER PRIMARY KEY,
    beli_id       INTEGER NOT NULL REFERENCES places (beli_id),
    category      TEXT NOT NULL,
    bookmarked_at TEXT,
    UNIQUE (beli_id, category)
);

CREATE TABLE sync_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE VIEW place_summary AS
SELECT
    p.*,
    EXISTS (SELECT 1 FROM ratings r WHERE r.beli_id = p.beli_id)   AS is_rated,
    EXISTS (SELECT 1 FROM bookmarks b WHERE b.beli_id = p.beli_id) AS is_bookmarked,
    (SELECT MAX(r.score) FROM ratings r WHERE r.beli_id = p.beli_id) AS best_score
FROM places p;
"""

# Human/agent-facing documentation for `beli schema`. Kept beside the DDL so
# the two are edited together; tests assert every column is documented.
TABLE_DOCS: Final[dict[str, dict[str, str]]] = {
    "places": {
        "_": "One row per Beli business that is rated or bookmarked.",
        "beli_id": "Beli's business id (primary key).",
        "place_id": "Google Place ID (ChIJ...). Present for every place in practice.",
        "name": "Venue name.",
        "status": "OPERATIONAL, CLOSED_PERMANENTLY, CLOSED_TEMPORARILY, PENDING_BASIC, or NULL.",
        "is_closed": "1 if status is CLOSED_PERMANENTLY or CLOSED_TEMPORARILY, else 0.",
        "city": "City name.",
        "neighborhood": "Neighborhood, when Beli has one.",
        "borough": "Borough, when Beli has one (e.g. NYC boroughs).",
        "country": "Country name, e.g. 'United States'.",
        "latitude": "WGS84 latitude, NULL if missing or out of range.",
        "longitude": "WGS84 longitude, NULL if missing or out of range.",
        "timezone": "IANA timezone of the venue, e.g. 'America/New_York'.",
        "cuisines": "JSON array of cuisine names. Query with json_each(cuisines).",
        "price": "Price tier as an integer (1 = cheapest), or NULL.",
        "price_symbol": "Currency symbol Beli shows for the tier, e.g. '$'.",
        "website": "Venue website URL.",
        "phone": "Venue phone number.",
        "beli_url": "Beli deep link for the venue.",
        "has_reservations": "1 if Beli lists reservation links for the venue.",
        "hours": "JSON array of {open_day, open_time, close_day, close_time}. "
                 "close_day/close_time may be null (no listed closing). "
                 "Day numbering is unverified; do not assume 0 = Sunday.",
        "distinctions": "JSON array of {name, type, year}: awards and list placements.",
    },
    "ratings": {
        "_": "One row per (place, category) the account has rated.",
        "ranking_id": "Beli's id for the rating (primary key).",
        "beli_id": "The rated place (places.beli_id).",
        "category": "RES restaurant, COF coffee & tea, DES dessert, BAR bar, BAK bakery.",
        "score": "The 0-10 rating, unrounded (the app and CLI output show one decimal).",
        "rank": "Position within the category by score, 1 = highest.",
        "beli_value": "Beli's internal ranking value; sorts identically to score.",
        "rated_at": "When the rating was created (UTC ISO-8601).",
        "last_visited": "Most recent visit date the user logged (YYYY-MM-DD). "
                        "Differs from rated_at for about half of ratings.",
    },
    "bookmarks": {
        "_": "One row per (place, category) on the want-to-try list.",
        "bookmark_id": "Beli's id for the bookmark (primary key).",
        "beli_id": "The bookmarked place (places.beli_id).",
        "category": "RES, COF, DES, BAR or BAK, as for ratings.",
        "bookmarked_at": "When it was bookmarked (UTC ISO-8601).",
    },
    "sync_meta": {
        "_": "Key/value facts about the snapshot: synced_at, schema_version, counts.",
        "key": "Fact name.",
        "value": "Fact value, as text.",
    },
    "place_summary": {
        "_": "View: every places column plus the three below. Best starting point for SQL.",
        "is_rated": "1 if the place has at least one rating.",
        "is_bookmarked": "1 if the place is bookmarked in any category.",
        "best_score": "Highest score across the place's ratings, NULL if unrated.",
    },
}


@dataclass(frozen=True)
class PlaceRecord:
    """One `places` row, ready to insert. JSON columns are already encoded."""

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
    cuisines_json: str
    price: int | None
    price_symbol: str | None
    website: str | None
    phone: str | None
    beli_url: str | None
    has_reservations: bool | None
    hours_json: str
    distinctions_json: str


@dataclass(frozen=True)
class RatingRecord:
    """One `ratings` row."""

    ranking_id: int
    beli_id: int
    category: str
    score: float
    rank: int
    beli_value: float | None
    rated_at: str | None
    last_visited: str | None


@dataclass(frozen=True)
class BookmarkRecord:
    """One `bookmarks` row."""

    bookmark_id: int
    beli_id: int
    category: str
    bookmarked_at: str | None


@dataclass(frozen=True)
class Snapshot:
    """Everything one sync produced, as rows for each table."""

    places: list[PlaceRecord]
    ratings: list[RatingRecord]
    bookmarks: list[BookmarkRecord]


def write_database(destination: Path, snapshot: Snapshot, meta: dict[str, str]) -> None:
    """Build a complete database in a temp file, then atomically replace `destination`.

    `meta` lands in `sync_meta`; `schema_version` is added here so callers
    cannot forget it.
    """
    handle, temporary_name = tempfile.mkstemp(
        prefix=".beli-", suffix=".db", dir=destination.parent
    )
    os.close(handle)
    temporary_path = Path(temporary_name)
    try:
        connection = sqlite3.connect(temporary_path)
        try:
            connection.executescript(DDL)
            _insert_snapshot(connection, snapshot, {**meta, "schema_version": SCHEMA_VERSION})
            connection.commit()
        finally:
            connection.close()
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, destination)
    finally:
        temporary_path.unlink(missing_ok=True)


def _insert_snapshot(
    connection: sqlite3.Connection, snapshot: Snapshot, meta: dict[str, str]
) -> None:
    connection.executemany(
        "INSERT INTO places VALUES (" + ", ".join("?" * 21) + ")",
        [
            (
                p.beli_id, p.place_id, p.name, p.status, int(p.is_closed), p.city,
                p.neighborhood, p.borough, p.country, p.latitude, p.longitude,
                p.timezone, p.cuisines_json, p.price, p.price_symbol, p.website,
                p.phone, p.beli_url,
                None if p.has_reservations is None else int(p.has_reservations),
                p.hours_json, p.distinctions_json,
            )
            for p in snapshot.places
        ],
    )
    connection.executemany(
        "INSERT INTO ratings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (r.ranking_id, r.beli_id, r.category, r.score, r.rank, r.beli_value,
             r.rated_at, r.last_visited)
            for r in snapshot.ratings
        ],
    )
    connection.executemany(
        "INSERT INTO bookmarks VALUES (?, ?, ?, ?)",
        [(b.bookmark_id, b.beli_id, b.category, b.bookmarked_at) for b in snapshot.bookmarks],
    )
    connection.executemany("INSERT INTO sync_meta VALUES (?, ?)", sorted(meta.items()))


def haversine_km(lat1: float | None, lng1: float | None, lat2: float | None, lng2: float | None) -> float | None:
    """Great-circle distance in km, or None if any coordinate is missing.

    Registered as the SQL function `distance_km` on every read connection, so
    agents can use it in `beli sql` as well as the CLI using it in Python.
    """
    if None in (lat1, lng1, lat2, lng2):
        return None
    earth_radius_km: float = 6371.0088
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi: float = math.radians(lat2 - lat1)
    delta_lambda: float = math.radians(lng2 - lng1)
    half_chord: float = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )
    return 2 * earth_radius_km * math.asin(math.sqrt(half_chord))


def connect_readonly(database: Path) -> sqlite3.Connection:
    """Open the snapshot read-only, with Row access and `distance_km` registered.

    Read-only is enforced twice — by the `mode=ro` URI and `query_only` — so
    that `beli sql` cannot modify the snapshot whatever statement it is given.
    """
    connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    connection.create_function("distance_km", 4, haversine_km, deterministic=True)
    return connection


def read_meta(database: Path) -> dict[str, str] | None:
    """The snapshot's `sync_meta`, or None if the database is absent or stale-schema.

    A database written under another schema version is reported as absent so
    the caller rebuilds it rather than querying columns that do not exist.
    """
    if not database.exists():
        return None
    try:
        connection = connect_readonly(database)
        try:
            rows = connection.execute("SELECT key, value FROM sync_meta").fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        return None
    meta: dict[str, str] = {row["key"]: row["value"] for row in rows}
    if meta.get("schema_version") != SCHEMA_VERSION:
        return None
    return meta


def encode_json(value: object) -> str:
    """Compact, stable JSON for JSON-valued columns."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
