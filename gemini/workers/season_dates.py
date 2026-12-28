"""Which season a dated record belongs to.

A season is named by its year by default ("2026"), and data used to be filed
under the year of its date. That splits a winter crop (sown in October,
harvested in May) across two seasons. A season whose start and end dates
cover a real range (more than one day: a season made without dates gets
today for both) claims every date inside it; otherwise the date's year is the
season, as before.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable, Optional


def _day(v: Any) -> Optional[date]:
    if v is None:
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def season_span(season: Any) -> Optional[tuple[date, date]]:
    """A season's (start, end) when it was given a real range, else None."""
    get = season.get if isinstance(season, dict) else lambda k: getattr(season, k, None)
    start, end = _day(get("season_start_date")), _day(get("season_end_date"))
    if start is None or end is None or (end - start).days < 1:
        return None
    return start, end


def season_for_date(seasons: Iterable[Any], when: Any, fallback: Optional[str] = None) -> Optional[str]:
    """The name of the season covering `when` (the narrowest when several
    do); else `fallback`, or the date's year."""
    seasons = list(seasons or [])
    d = _day(when)
    # A path that names an existing season other than a bare year (the season the
    # person picked at upload) keeps it: only a bare year maps to a covering season.
    if fallback and not (len(fallback) == 4 and fallback.isdigit()):
        names = {(s.get("season_name") if isinstance(s, dict) else getattr(s, "season_name", None))
                 for s in seasons or []}
        if fallback in names:
            return fallback
    best: Optional[tuple[int, str]] = None
    if d is not None:
        for s in seasons or []:
            span = season_span(s)
            if span is None or not (span[0] <= d <= span[1]):
                continue
            name = s.get("season_name") if isinstance(s, dict) else getattr(s, "season_name", None)
            if not name:
                continue
            width = (span[1] - span[0]).days
            if best is None or width < best[0]:
                best = (width, name)
    if best is not None:
        return best[1]
    if fallback:
        return fallback
    return str(when)[:4] if when else None
