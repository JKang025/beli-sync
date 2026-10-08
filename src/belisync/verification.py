"""Contract verification: exercise every endpoint we depend on and report back.

Why this is its own module
--------------------------
Beli's API is reverse-engineered, so "does it still work?" is a recurring
question rather than a one-time setup step. The answer has to be available from
both the CLI (`belisync verify`) and a plain script, so the data gathering,
artifact writing and text rendering live here and both front ends share them.

Flow
----
    BeliClient
        -> VerificationReport   counts per category + field coverage
        -> written artifacts    data/beli_ranked.json, data/raw/*.json
        -> rendered lines       human-readable summary

`VerificationReport` deliberately holds the *numbers*, not the places: it is
small enough to log, and the places themselves go to disk.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .client import BeliClient, to_ranked_places
from .config import CATEGORY_LABELS
from .models import RankedPlace

# Raw dumps contain the account's full rating history, so the directory is
# owner-only even though the repo already gitignores it.
RAW_DUMP_DIR_MODE = 0o700


@dataclass(frozen=True)
class VerificationReport:
    """What one verification run learned about the live API.

    `rated_by_category` is keyed by Beli's three-letter code. `places` is the
    normalized export; it is carried so callers can write it without a second
    fetch, but the coverage properties are what actually drive decisions.
    """

    account_uuid: str
    profile_field_count: int
    rated_by_category: dict[str, int]
    bookmark_count: int
    places: list[RankedPlace] = field(repr=False)
    raw_by_category: dict[str, list[dict[str, Any]]] = field(repr=False)
    raw_bookmarks: list[dict[str, Any]] = field(repr=False)

    @property
    def total_rated(self) -> int:
        return len(self.places)

    @property
    def with_google_place_id(self) -> int:
        """How many rated places already carry a Google Place ID.

        This is the number that decides whether an entity-resolution stage is
        needed at all: Beli populates `place_id` upstream, so whatever is
        missing here is the entire matching problem.
        """
        return sum(1 for place in self.places if place.google_place_id)

    @property
    def with_coordinates(self) -> int:
        return sum(1 for place in self.places if place.latitude is not None)

    @property
    def needing_resolution(self) -> int:
        return self.total_rated - self.with_google_place_id

    def share(self, count: int) -> float:
        """`count` as a percentage of total rated places; 0.0 when empty."""
        if self.total_rated == 0:
            return 0.0
        return 100.0 * count / self.total_rated


def run_verification(client: BeliClient) -> VerificationReport:
    """Call every endpoint the pipeline depends on, in the order it depends on them.

    Ordered deliberately: the profile call proves auth before we spend ~5
    throttled ranking calls on a token that was never going to work.
    """
    profile: dict[str, Any] = client.logged_in_profile()
    raw_by_category: dict[str, list[dict[str, Any]]] = {
        category: client.raw_rankings(category) for category in CATEGORY_LABELS
    }
    raw_bookmarks: list[dict[str, Any]] = client.raw_bookmarks()
    places: list[RankedPlace] = to_ranked_places(raw_by_category)

    return VerificationReport(
        account_uuid=client.user_id,
        profile_field_count=len(profile),
        rated_by_category={
            category: len(rows) for category, rows in raw_by_category.items()
        },
        bookmark_count=len(raw_bookmarks),
        places=places,
        raw_by_category=raw_by_category,
        raw_bookmarks=raw_bookmarks,
    )


def write_artifacts(report: VerificationReport, out: Path, dump_raw: bool) -> list[Path]:
    """Write the normalized export and, optionally, the raw responses.

    Returns the paths written so the caller can report them. Raw dumps exist so
    a schema drift can be diagnosed from what Beli actually sent, rather than
    from what our models were willing to parse.
    """
    out.mkdir(parents=True, exist_ok=True)
    export_path: Path = out / "beli_ranked.json"
    _write_json(export_path, [place.model_dump() for place in report.places])
    written: list[Path] = [export_path]

    if dump_raw:
        raw_dir: Path = out / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        for category, rows in report.raw_by_category.items():
            _write_json(raw_dir / f"ranking_{category}.json", rows)
        _write_json(raw_dir / "bookmarks.json", report.raw_bookmarks)
        os.chmod(raw_dir, RAW_DUMP_DIR_MODE)
        written.append(raw_dir)

    return written


def _write_json(path: Path, payload: object) -> None:
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def render_report(report: VerificationReport) -> list[str]:
    """Format a report as plain lines, newest concern last."""
    lines: list[str] = [
        "Authentication",
        f"  auth ok — account uuid {report.account_uuid}",
        f"  /api/user/logged-in/ returned {report.profile_field_count} fields",
        "",
        "Rankings",
    ]
    for category, label in CATEGORY_LABELS.items():
        count: int = report.rated_by_category.get(category, 0)
        lines.append(f"  {category} ({label}): {count} rated")
    lines += [
        "",
        "Bookmarks",
        f"  /api/get-bookmark/: {report.bookmark_count} want-to-try",
        "",
        "Field coverage",
    ]

    if report.total_rated == 0:
        lines.append("  no rated places returned — nothing to measure")
        return lines

    lines += [
        f"  total rated places:      {report.total_rated}",
        f"  google_place_id present: {report.with_google_place_id}/{report.total_rated}"
        f" ({report.share(report.with_google_place_id):.1f}%)",
        f"  coordinates present:     {report.with_coordinates}/{report.total_rated}"
        f" ({report.share(report.with_coordinates):.1f}%)",
    ]
    if report.needing_resolution == 0:
        lines.append(
            "  every rated place carries a Google Place ID — no entity resolution needed"
        )
    else:
        lines.append(
            f"  {report.needing_resolution} place(s) need resolution to a Google Place ID"
        )
    return lines
