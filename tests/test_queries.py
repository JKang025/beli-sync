"""Filtering, sorting, lookup and statistics over a loaded snapshot."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from belisync.paths import state_paths
from belisync.queries import (
    Place,
    PlaceQuery,
    load_places,
    lookup_place,
    run_query,
    summarize,
)
from belisync.store import connect_readonly, write_database
from belisync.sync import build_snapshot
from tests.factories import sample_account

CARROLL_GARDENS = (40.6795, -73.9992)


@pytest.fixture
def places() -> list[Place]:
    rankings, bookmarks = sample_account()
    database = state_paths().database
    write_database(
        database, build_snapshot(rankings, bookmarks),
        {"synced_at": datetime.now(timezone.utc).isoformat(), "places": "5", "ratings": "5", "bookmarks": "1"},
    )
    return load_places(connect_readonly(database))


def names(places_query: PlaceQuery, places: list[Place]) -> list[str]:
    page, _ = run_query(places, places_query)
    return [match.place.name for match in page]


def test_default_query_returns_everything_sorted_by_score_unrated_last(places: list[Place]) -> None:
    assert names(PlaceQuery(), places) == ["Lucali", "Devocion", "Sushi Far", "Old Haunt", "Wanted Spot"]


def test_status_filters_split_rated_from_bookmarked(places: list[Place]) -> None:
    assert names(PlaceQuery(status="bookmarked"), places) == ["Wanted Spot"]
    assert "Wanted Spot" not in names(PlaceQuery(status="rated"), places)


def test_score_filter_uses_only_the_requested_category(places: list[Place]) -> None:
    """Devocion is COF 8.8 and BAK 7.2: a BAK >= 8 query must not match it."""
    assert names(PlaceQuery(categories=frozenset({"BAK"}), min_score=8), places) == []
    assert names(PlaceQuery(categories=frozenset({"COF"}), min_score=8), places) == ["Devocion"]


def test_city_matches_borough_too(places: list[Place]) -> None:
    assert "Lucali" in names(PlaceQuery(city="brooklyn"), places)
    assert names(PlaceQuery(city="tokyo"), places) == ["Sushi Far"]


def test_cuisine_and_search_are_case_insensitive_substrings(places: list[Place]) -> None:
    assert names(PlaceQuery(cuisine="sush"), places) == ["Sushi Far"]
    assert set(names(PlaceQuery(search="pizza"), places)) == {"Lucali"}
    assert set(names(PlaceQuery(search="ginza"), places)) == {"Sushi Far"}


def test_open_only_excludes_closed_places(places: list[Place]) -> None:
    assert "Old Haunt" not in names(PlaceQuery(open_only=True), places)


def test_near_sorts_by_distance_and_within_filters(places: list[Place]) -> None:
    nearby = names(PlaceQuery(near=CARROLL_GARDENS, within_km=5), places)
    assert "Sushi Far" not in nearby
    assert nearby[-1] == "Wanted Spot"  # ~1.8 km away vs 0 km for the others

    page, _ = run_query(places, PlaceQuery(near=CARROLL_GARDENS))
    assert page[0].distance_km == pytest.approx(0.0, abs=0.01)
    assert page[-1].place.name == "Sushi Far"


def test_limit_caps_the_page_but_total_counts_every_match(places: list[Place]) -> None:
    page, total = run_query(places, PlaceQuery(limit=2))
    assert len(page) == 2
    assert total == 5
    all_page, _ = run_query(places, PlaceQuery(limit=0))
    assert len(all_page) == 5


def test_lookup_prefers_exact_identifiers_over_name_matches(places: list[Place]) -> None:
    assert [p.name for p in lookup_place(places, "ChIJ_10")] == ["Lucali"]
    assert [p.name for p in lookup_place(places, "40")] == ["Sushi Far"]
    assert [p.name for p in lookup_place(places, "lucali")] == ["Lucali"]


def test_lookup_by_substring_can_be_ambiguous(places: list[Place]) -> None:
    """'a' appears in several names; the caller decides how to report that."""
    assert len(lookup_place(places, "a")) > 1
    assert lookup_place(places, "no such place") == []


def test_summary_counts_and_cuisine_groups(places: list[Place]) -> None:
    summary = summarize(places, "cuisine")

    assert (summary["places"], summary["ratings"], summary["bookmarks"]) == (5, 5, 1)
    assert summary["closed_places"] == 1
    assert summary["by_category"]["COF"] == {"ratings": 1, "bookmarks": 0, "average_score": 8.8}
    pizza = next(group for group in summary["groups"] if group["key"] == "Pizza")
    assert pizza["rated"] == 1


def test_output_rounds_scores_but_filters_use_exact_values() -> None:
    """8.96 displays as 9.0 like the app, yet `--min-score 9` must exclude it."""
    from belisync.queries import match_summary
    from tests.factories import business, ranking_row

    rankings = {"RES": [ranking_row(1, business(1, "Nearly Nine"), "RES", 8.96)]}
    database = state_paths().database
    write_database(database, build_snapshot(rankings, {}),
                   {"synced_at": datetime.now(timezone.utc).isoformat(),
                    "places": "1", "ratings": "1", "bookmarks": "0"})
    loaded = load_places(connect_readonly(database))

    page, _ = run_query(loaded, PlaceQuery())
    summary = match_summary(page[0])
    assert summary["best_score"] == 9.0
    assert summary["ratings"][0]["score"] == 9.0
    assert run_query(loaded, PlaceQuery(min_score=9))[1] == 0
