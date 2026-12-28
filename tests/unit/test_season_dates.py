from gemini.season_dates import season_for_date, season_span


def s(name, start, end):
    return {"season_name": name, "season_start_date": start, "season_end_date": end}


def test_a_winter_season_claims_dates_in_both_years():
    seasons = [s("2025-26 wheat", "2025-10-01", "2026-06-30"), s("2026", "2026-01-01", "2026-01-01")]
    assert season_for_date(seasons, "2025-11-15") == "2025-26 wheat"
    assert season_for_date(seasons, "2026-04-02") == "2025-26 wheat"


def test_a_season_without_a_range_leaves_the_year():
    # made with no dates: start = end = the day it was made
    assert season_span(s("2026", "2026-12-23", "2026-12-23")) is None
    assert season_for_date([s("2026", "2026-12-23", "2026-12-23")], "2026-08-10") == "2026"
    assert season_for_date([], "2026-08-10", fallback="2026") == "2026"


def test_the_narrowest_covering_season_wins():
    seasons = [s("2026", "2026-01-01", "2026-12-31"), s("2026 summer", "2026-05-01", "2026-10-31")]
    assert season_for_date(seasons, "2026-07-01") == "2026 summer"
    assert season_for_date(seasons, "2026-02-01") == "2026"


def test_a_named_path_season_is_kept_over_a_covering_one():
    seasons = [
        {"season_name": "2025", "season_start_date": "2025-01-01", "season_end_date": "2025-12-31"},
        {"season_name": "2025-26 wheat"},
    ]
    assert season_for_date(seasons, "2025-11-10", "2025-26 wheat") == "2025-26 wheat"
    # A bare year still maps to the season covering the date.
    wheat = [{"season_name": "2025-26 wheat", "season_start_date": "2025-10-01", "season_end_date": "2026-06-30"}]
    assert season_for_date(wheat, "2026-04-02", "2026") == "2025-26 wheat"
