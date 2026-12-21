"""ICE coffee exchange holiday calendars (ICE Futures U.S. and ICE Futures Europe).

PORTED TO 620 from 619's `backend/contract_dates.py` (the holiday-calendar
section only: EXTRA_CLOSURES / EXTRA_SESSIONS, the rule-based calendars and
`is_business_day`). The rules are 619's, verified there against ICE's
published expiry table and the exchange's daily totals; keep the two in step.
If 619's calendar changes (a new ad-hoc closure), change this one too.

Used by `acaphe_schedule.py` to keep the Acaphe worker silent on full
exchange holidays. Early closes (24 and 31 December, the Friday after
Thanksgiving) are not modelled: on those days the worker polls to the normal
close, which only costs requests on an already-quiet market.
"""
from __future__ import annotations

from datetime import date, timedelta

Market = str  # "us" (ICE Futures U.S.) | "eu" (ICE Futures Europe)

# Ad-hoc closures beyond the recurring rules (619: confirmed against
# market_activity_history.json, read 2026-09-21).
EXTRA_CLOSURES: dict[Market, set[date]] = {
    "us": set(),
    "eu": {
        date(2020, 5, 8),     # VE Day 75th - the Early May bank holiday was moved here
        date(2021, 12, 24),   # Christmas Eve (Fri) - ICE Europe shut, UK substitute was Mon 27
        date(2022, 6, 2),     # Platinum Jubilee (moved Spring bank holiday)
        date(2022, 6, 3),     # Platinum Jubilee (additional bank holiday)
        date(2022, 9, 19),    # State funeral of Elizabeth II
        date(2023, 5, 8),     # Coronation of Charles III
    },
}

# Days the recurring rule closes but the exchange TRADED (moved bank holidays).
EXTRA_SESSIONS: dict[Market, set[date]] = {
    "us": set(),
    "eu": {date(2020, 5, 4), date(2022, 5, 30)},
}


def _easter(y: int) -> date:
    """Easter Sunday, Gregorian (Meeus/Jones/Butcher)."""
    a, b, c = y % 19, y // 100, y % 100
    d, e, f = b // 4, b % 4, (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7  # noqa: E741
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(y, month, day)


def _nth_weekday(y: int, m: int, weekday: int, n: int) -> date:
    """weekday: Mon=0...Sun=6. n=1 first, n=-1 last."""
    if n > 0:
        first = date(y, m, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    nxt = date(y + (m == 12), (m % 12) + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed_us(d: date) -> date:
    """US observance: Saturday -> Friday before, Sunday -> Monday after."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _uk_substitute(d: date, taken: set[date]) -> date:
    """UK substitute day: a weekend holiday moves to the next free weekday."""
    while d.weekday() >= 5 or d in taken:
        d += timedelta(days=1)
    return d


def _new_year_us(y: int) -> set[date]:
    """ICE U.S. closure for 1 January: Sunday -> Monday 2 Jan; Saturday -> none
    (the exchange trades the Friday before, unlike the federal rule)."""
    ny = date(y, 1, 1)
    if ny.weekday() == 6:
        return {date(y, 1, 2)}
    if ny.weekday() == 5:
        return set()
    return {ny}


def ice_us_holidays(y: int) -> set[date]:
    """ICE Futures U.S. softs closures. The Friday after Thanksgiving is an
    early close, not a closure."""
    e = _easter(y)
    days = {
        _nth_weekday(y, 1, 0, 3),           # Martin Luther King Jr. Day
        _nth_weekday(y, 2, 0, 3),           # Presidents' Day
        e - timedelta(days=2),              # Good Friday
        _nth_weekday(y, 5, 0, -1),          # Memorial Day
        *({_observed_us(date(y, 6, 19))} if y >= 2022 else set()),  # Juneteenth (ICE from 2022)
        _observed_us(date(y, 7, 4)),        # Independence Day
        _nth_weekday(y, 9, 0, 1),           # Labor Day
        _nth_weekday(y, 11, 3, 4),          # Thanksgiving
        _observed_us(date(y, 12, 25)),      # Christmas
    } | _new_year_us(y)
    return (days | EXTRA_CLOSURES["us"]) - EXTRA_SESSIONS["us"]


def ice_eu_holidays(y: int) -> set[date]:
    """ICE Futures Europe softs closures: England & Wales bank holidays with
    the substitute-day rule (Christmas and Boxing Day resolved together)."""
    e = _easter(y)
    taken: set[date] = set()
    taken.add(_uk_substitute(date(y, 1, 1), taken))     # New Year's Day
    taken |= {
        e - timedelta(days=2),                          # Good Friday
        e + timedelta(days=1),                          # Easter Monday
        _nth_weekday(y, 5, 0, 1),                       # Early May bank holiday
        _nth_weekday(y, 5, 0, -1),                      # Spring bank holiday
        _nth_weekday(y, 8, 0, -1),                      # Summer bank holiday
    }
    xmas = date(y, 12, 25)
    taken.add(_uk_substitute(xmas, taken))              # Christmas Day
    # Christmas on a Saturday: ICE trades the Tuesday (one substitute day, not
    # two) - 619 reconciles this against RMF28's FND of 28 Dec 2027.
    if xmas.weekday() != 5:
        taken.add(_uk_substitute(date(y, 12, 26), taken))   # Boxing Day
    return (taken | EXTRA_CLOSURES["eu"]) - EXTRA_SESSIONS["eu"]


_HOL_CACHE: dict[tuple[Market, int], set[date]] = {}


def holidays(market: Market, year: int) -> set[date]:
    key = (market, year)
    if key not in _HOL_CACHE:
        _HOL_CACHE[key] = ice_us_holidays(year) if market == "us" else ice_eu_holidays(year)
    return _HOL_CACHE[key]


def is_business_day(d: date, market: Market = "us") -> bool:
    return d.weekday() < 5 and d not in holidays(market, d.year)
