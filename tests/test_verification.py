"""Verification report: coverage arithmetic and artifact writing."""

from __future__ import annotations

import json
import stat
from pathlib import Path

from belisync.models import RankedPlace
from belisync.verification import VerificationReport, render_report, write_artifacts


def ranked_place(name: str, rank: int, place_id: str | None, latitude: float | None) -> RankedPlace:
    return RankedPlace(
        ranking_id=rank,
        business_id=rank * 10,
        category="RES",
        category_label="Restaurants",
        rank=rank,
        name=name,
        score=9.0,
        google_place_id=place_id,
        latitude=latitude,
        longitude=-74.0 if latitude is not None else None,
        city="New York",
        country="US",
        neighborhood="",
        cuisines=[],
        price=None,
        status="OPERATIONAL",
        beli_url="",
        website="",
        rated_at=None,
    )


def report_for(places: list[RankedPlace]) -> VerificationReport:
    return VerificationReport(
        account_uuid="uuid-1",
        profile_field_count=12,
        rated_by_category={"RES": len(places)},
        bookmark_count=3,
        places=places,
        raw_by_category={"RES": [{"id": 1}]},
        raw_bookmarks=[{"id": 2}],
    )


def test_coverage_counts_split_resolved_from_unresolved() -> None:
    report = report_for(
        [
            ranked_place("Has ID", 1, "ChIJ_a", 40.7),
            ranked_place("Also has ID", 2, "ChIJ_b", None),
            ranked_place("No ID", 3, None, 40.8),
        ]
    )
    assert report.total_rated == 3
    assert report.with_google_place_id == 2
    assert report.with_coordinates == 2
    assert report.needing_resolution == 1
    # Rounded the way the report renders percentages.
    assert round(report.share(report.with_google_place_id), 1) == 66.7


def test_share_rounds_as_rendered() -> None:
    report = report_for([ranked_place("A", 1, "ChIJ_a", 40.7)])
    assert round(report.share(report.with_google_place_id), 1) == 100.0


def test_empty_account_reports_zero_rather_than_dividing_by_zero() -> None:
    report = report_for([])
    assert report.total_rated == 0
    assert report.share(0) == 0.0
    assert "nothing to measure" in "\n".join(render_report(report))


def test_full_coverage_is_called_out_explicitly() -> None:
    """The 'no resolution needed' line is the project's key decision signal."""
    report = report_for([ranked_place("A", 1, "ChIJ_a", 40.7)])
    rendered: str = "\n".join(render_report(report))
    assert "no entity resolution needed" in rendered


def test_partial_coverage_reports_the_remainder() -> None:
    report = report_for([ranked_place("A", 1, "ChIJ_a", 40.7), ranked_place("B", 2, None, None)])
    rendered: str = "\n".join(render_report(report))
    assert "1 place(s) need resolution" in rendered


def test_artifacts_write_export_and_private_raw_dumps(tmp_path: Path) -> None:
    report = report_for([ranked_place("A", 1, "ChIJ_a", 40.7)])
    written: list[Path] = write_artifacts(report, tmp_path, dump_raw=True)

    export_path, raw_dir = written
    exported: list[dict[str, object]] = json.loads(export_path.read_text())
    assert exported[0]["google_place_id"] == "ChIJ_a"
    assert (raw_dir / "ranking_RES.json").is_file()
    assert (raw_dir / "bookmarks.json").is_file()
    # Raw dumps are the full rating history; the directory must be owner-only.
    assert stat.S_IMODE(raw_dir.stat().st_mode) == 0o700


def test_raw_dumps_can_be_skipped(tmp_path: Path) -> None:
    report = report_for([ranked_place("A", 1, "ChIJ_a", 40.7)])
    written: list[Path] = write_artifacts(report, tmp_path, dump_raw=False)
    assert len(written) == 1
    assert not (tmp_path / "raw").exists()
