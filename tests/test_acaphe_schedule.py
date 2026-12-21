"""The Acaphe worker's market-hours schedule (fetch/scraper/acaphe_schedule.py).

Pure function of a frozen instant: no clock, no network. Each regime is
pinned in UTC so a zoneinfo or DST mistake shows up as a wrong hour:
winter (GMT/EST), summer (BST/EDT), and the weeks where New York has moved
and London has not (spring) or London has moved back and New York has not
(autumn). Holidays come from the ported ICE calendar (fetch/scraper/ice_calendar.py).
"""
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "fetch"))

from scraper import acaphe_schedule as s
from scraper import ice_calendar as cal


def utc(*a):
    return datetime(*a, tzinfo=UTC)


def hm(dt):
    return dt.strftime("%H:%M") if dt else None


def plan_hours(d):
    p = s.day_plan(d)
    return hm(p.vn_read), hm(p.open), hm(p.close), hm(p.close_read)


# ── the day plan in UTC, per DST regime ──────────────────────────────────────

@pytest.mark.parametrize("d", [date(2027, 1, 11) + timedelta(days=i) for i in range(5)])
def test_january_week_is_winter_hours(d):
    # London GMT (09:00 = 09:00 UTC), New York EST (04:15 = 09:15, 13:30 = 18:30).
    assert plan_hours(d) == ("04:00", "09:00", "18:30", "19:00")


@pytest.mark.parametrize("d", [date(2026, 7, 13) + timedelta(days=i) for i in range(5)])
def test_july_week_is_summer_hours(d):
    # London BST (09:00 = 08:00 UTC), New York EDT (04:15 = 08:15, 13:30 = 17:30).
    assert plan_hours(d) == ("04:00", "08:00", "17:30", "18:00")


def test_spring_transition_new_york_moves_first():
    # US DST starts Sun 14 Mar 2027, UK Sun 28 Mar 2027.
    assert plan_hours(date(2027, 3, 12)) == ("04:00", "09:00", "18:30", "19:00")   # Fri, both winter
    assert plan_hours(date(2027, 3, 15)) == ("04:00", "08:15", "17:30", "18:00")   # Mon, NY EDT, London GMT
    assert plan_hours(date(2027, 3, 30)) == ("04:00", "08:00", "17:30", "18:00")   # Tue, both summer
    assert plan_hours(date(2027, 3, 29)) == ("04:00", "08:15", "17:30", "18:00")   # Easter Monday: London shut


def test_autumn_transition_london_moves_first():
    # UK back to GMT Sun 25 Oct 2026, US to EST Sun 1 Nov 2026.
    assert plan_hours(date(2026, 10, 23)) == ("04:00", "08:00", "17:30", "18:00")   # Fri, both summer
    assert plan_hours(date(2026, 10, 26)) == ("04:00", "08:15", "17:30", "18:00")   # Mon, London GMT, NY EDT
    assert plan_hours(date(2026, 11, 2)) == ("04:00", "09:00", "18:30", "19:00")    # Mon, both winter


# ── weekends and holidays ────────────────────────────────────────────────────

def test_saturday_has_the_vn_reads_only_and_sunday_nothing():
    sat = s.day_plan(date(2027, 1, 16))
    assert plan_hours(date(2027, 1, 16)) == ("04:00", None, None, None)
    assert hm(sat.vn_recheck) == "07:00"
    assert plan_hours(date(2027, 1, 17)) == (None, None, None, None)
    assert s.day_plan(date(2027, 1, 17)).vn_recheck is None


def test_both_exchanges_shut_is_a_silent_day():
    # Positive control: the calendar does know these days.
    assert not cal.is_business_day(date(2026, 12, 25), "us")
    assert not cal.is_business_day(date(2026, 12, 25), "eu")
    assert plan_hours(date(2026, 12, 25)) == (None, None, None, None)      # Christmas
    assert plan_hours(date(2027, 3, 26)) == (None, None, None, None)       # Good Friday


def test_one_exchange_shut_keeps_the_other_hours():
    # Mon 28 Dec 2026: UK substitute holiday, New York open -> arabica hours only.
    assert plan_hours(date(2026, 12, 28)) == ("04:00", "09:15", "18:30", "19:00")
    # Mon 18 Jan 2027: Martin Luther King Day, London open -> robusta 09:00-17:30.
    assert plan_hours(date(2027, 1, 18)) == ("04:00", "09:00", "17:30", "18:00")


# ── phase_at at each boundary ────────────────────────────────────────────────

def test_boundaries_of_an_ordinary_winter_day():
    d = "2027-01-12"
    done = set()
    p = s.phase_at(utc(2027, 1, 12, 3, 59, 59), done)
    assert p.mode == "sleeping" and p.next_wake == utc(2027, 1, 12, 4) and p.next_event == "vn_read"
    p = s.phase_at(utc(2027, 1, 12, 4), done)
    assert p.mode == "vn_read" and p.key == f"{d}:vn_read"
    done.add(p.key)
    # Positive control: without the worker's "today's quote is in" mark,
    # the 14:00 VN (07:00 UTC) recheck is due.
    p = s.phase_at(utc(2027, 1, 12, 4, 0, 30), done)
    assert p.mode == "sleeping" and p.next_wake == utc(2027, 1, 12, 7) and p.next_event == "vn_recheck"
    assert s.phase_at(utc(2027, 1, 12, 7), done).mode == "vn_recheck"
    done.add(f"{d}:vn_recheck")
    p = s.phase_at(utc(2027, 1, 12, 4, 0, 30), done)
    assert p.mode == "sleeping" and p.next_wake == utc(2027, 1, 12, 9) and p.next_event == "open"
    assert s.phase_at(utc(2027, 1, 12, 9), done).mode == "active"
    assert s.phase_at(utc(2027, 1, 12, 18, 29, 59), done).mode == "active"
    p = s.phase_at(utc(2027, 1, 12, 18, 30), done)
    assert p.mode == "sleeping" and p.next_wake == utc(2027, 1, 12, 19) and p.next_event == "close_read"
    p = s.phase_at(utc(2027, 1, 12, 19), done)
    assert p.mode == "close_read" and p.key == f"{d}:close_read"
    done.add(p.key)
    p = s.phase_at(utc(2027, 1, 12, 19, 0, 30), done)
    assert p.mode == "sleeping" and p.next_wake == utc(2027, 1, 13, 4)


def test_friday_close_read_then_saturday_vn_read_then_silent_until_monday():
    done = {"2027-01-15:close_read"}
    p = s.phase_at(utc(2027, 1, 15, 19, 1), done)
    assert p.mode == "sleeping" and p.next_wake == utc(2027, 1, 16, 4) and p.next_event == "vn_read"
    assert s.phase_at(utc(2027, 1, 16, 4), done).mode == "vn_read"
    done |= {"2027-01-16:vn_read", "2027-01-16:vn_recheck"}
    p = s.phase_at(utc(2027, 1, 16, 4, 1), done)
    assert p.mode == "sleeping" and p.next_wake == utc(2027, 1, 18, 4) and p.next_event == "vn_read"


def test_pending_read_survives_until_grace_then_is_given_up():
    assert s.phase_at(utc(2027, 1, 12, 19, 59, 59), set(), grace_s=3600).mode == "close_read"
    p = s.phase_at(utc(2027, 1, 12, 20, 0), set(), grace_s=3600)
    assert p.mode == "sleeping" and p.next_wake == utc(2027, 1, 13, 4)


def test_vn_recheck_never_runs_into_the_open():
    # 14:00 VN + 1 h grace = 08:00 UTC, the earliest open of the year (summer).
    for d in (date(2026, 7, 14), date(2027, 1, 12), date(2027, 3, 16), date(2026, 10, 27)):
        p = s.day_plan(d)
        assert p.vn_recheck + timedelta(hours=1) <= p.open, d


def test_christmas_is_skipped():
    p = s.phase_at(utc(2026, 12, 24, 19, 30), {"2026-12-24:close_read"})
    # Fri 25 shut on both sides: the next event is Saturday's VN read.
    assert p.next_wake == utc(2026, 12, 26, 4) and p.next_event == "vn_read"
    # Mon 28 London shut, New York open.
    p = s.phase_at(utc(2026, 12, 26, 8, 0), {"2026-12-24:close_read"})
    assert p.next_wake == utc(2026, 12, 28, 4) and p.next_event == "vn_read"
