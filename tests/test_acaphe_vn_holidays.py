"""Vietnamese public holidays are silence, not a stale feed (619 register #454).

The stale-VN alert counted only Saturday/Sunday as legitimate silence, so the
five weekdays of Tet turned the worker red after 26 hours although the VN
physical market simply does not publish then.

Positive control: against the code before this change,
`test_tet_2027_does_not_count_towards_staleness` counts 145 weekday hours and
`_vn_absent_alert` returns "error"; `test_in_window_tick_during_tet_is_quiet`
returns "warning".
"""
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "fetch"))

from scraper import acaphe_poller as ap
from scraper import vn_holidays as vh


def _snap(saved_at: str) -> dict:
    return {"bmt_bid": "85000-85500", "saved_at": saved_at}


def test_table_holds_weekdays_only_and_known_dates():
    assert all(d.weekday() < 5 for d in vh.VN_PUBLIC_HOLIDAYS)
    # Tet 2026 (1st day of the lunar year: Tue 17 Feb) and 2027 (break 4-10 Feb).
    assert vh.is_vn_holiday(date(2026, 2, 17))
    assert [d.day for d in vh.VN_PUBLIC_HOLIDAYS if d.year == 2027 and d.month == 2] == [4, 5, 8, 9, 10]
    assert not vh.is_vn_holiday(date(2027, 2, 11))
    assert not vh.is_vn_holiday(date(2026, 12, 22))
    # Culture Day is a public holiday but acaphe published on 2026-11-24.
    assert not vh.is_vn_holiday(date(2026, 11, 24))


def test_table_still_covers_the_next_60_days():
    """Goes red 60 days before the table runs out: add next year's schedule."""
    assert vh.COVERED_THROUGH >= date.today() + timedelta(days=60)


def test_past_the_table_only_fixed_days_are_known():
    after = vh.COVERED_THROUGH + timedelta(days=1)
    assert vh.is_vn_holiday(date(after.year + 1, 9, 2))
    assert not vh.is_vn_holiday(date(after.year + 1, 2, 3))


def test_weekday_hours_skip_tet():
    wed = datetime(2027, 2, 3, 4, 0, tzinfo=UTC)
    thu_after = datetime(2027, 2, 11, 5, 0, tzinfo=UTC)
    # 20 h of Wed 3 Feb + 5 h of Thu 11 Feb; 4-10 Feb are Tet or weekend.
    assert ap._weekday_hours_between(wed, thu_after) == 25.0


def test_tet_2027_does_not_count_towards_staleness(capsys):
    now = datetime(2027, 2, 11, 5, 0, tzinfo=UTC)   # first business day after Tet
    verdict = ap._vn_absent_alert(_snap("2027-02-03T04:00:00Z"), now)
    assert verdict == "warning"                      # in window, 25 h < 26 h
    assert "::error::" not in capsys.readouterr().out


def test_in_window_tick_during_tet_is_quiet(capsys):
    now = datetime(2027, 2, 9, 4, 0, tzinfo=UTC)    # Tuesday of Tet, 11:00 ICT
    assert ap._vn_absent_alert(_snap("2027-02-03T04:00:00Z"), now) == "quiet"
    assert capsys.readouterr().out == ""


def test_a_feed_dead_before_tet_still_fails_on_the_first_day_after():
    saved = "2027-01-27T04:00:00Z"                   # a week before Tet
    during = datetime(2027, 2, 9, 4, 0, tzinfo=UTC)
    after = datetime(2027, 2, 11, 1, 0, tzinfo=UTC)
    # During Tet the stale snapshot is reported, never failed (as on a weekend)...
    assert ap._vn_absent_alert(_snap(saved), during) == "warning"
    # ...and the first business day after fails again.
    assert ap._vn_absent_alert(_snap(saved), after) == "error"


def test_ordinary_weekday_unchanged():
    """A non-holiday weekday still fails past 26 h (no laxer alert)."""
    now = datetime(2026, 12, 22, 5, 0, tzinfo=UTC)  # Tuesday, not a holiday
    assert ap._vn_absent_alert(_snap("2026-12-21T02:00:00Z"), now) == "error"
