"""When the Acaphe worker may talk to acaphe.com (owner decision 2026-12-21).

Per exchange business day D (ICE U.S. and/or ICE Futures Europe open, per
`ice_calendar`), all times exchange-local and resolved through zoneinfo, so
both DST regimes and the weeks where London and New York disagree are exact:

  vn_read     11:00 Asia/Ho_Chi_Minh on D - ONE read for the Vietnam local
              prices (FOB, BMT/HCM) acaphe publishes in the VN morning;
  active      from the earlier open (robusta 09:00 Europe/London, arabica
              04:15 America/New_York) to the later close (arabica 13:30
              New York; robusta 17:30 London only matters when New York is
              shut) - polled every ACAPHE_POLL_INTERVAL_S;
  vn_recheck  14:00 Asia/Ho_Chi_Minh, ONLY when the 11:00 read still showed
              an older day's VN quote (the worker marks it done otherwise).
              Why: in 619's acaphe_quotes_archive (48 weekday quotes,
              2026-08..12, read at ~15:30 VN) the day's last VN update was
              at or before 11:00 VN 20 times, 14:00 37 times, 15:00 47 times,
              and Monday reads often still showed Saturday's quote;
  close_read  ONE read 30 min after that close (14:00 New York normally), so
              the closing price and the day's full prints are captured;
  sleeping    everything else: no request to acaphe at all, no login.

Saturday has the two VN reads only (acaphe publishes Saturday VN quotes;
added 2026-12-21). Sunday, and a weekday with both exchanges shut
(Christmas, Good Friday...), have no event at all. A day with one exchange
shut keeps the other's hours.

In UTC on an ordinary day: vn_read 04:00 (vn_recheck 07:00 if needed); active 09:00-18:30 and close_read
19:00 in winter; active 08:00-17:30 and close_read 18:00 in summer; active
from 08:15 in the weeks New York is on EDT and London still on GMT.

A scheduled read is pending from its time until it succeeds or
`grace_s` has passed (retries follow the worker's normal backoff), so a
failed fetch or a re-login does not lose it, and a restart inside the grace
does not repeat a read already done (the worker persists the done keys).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from scraper import ice_calendar as cal

NEW_YORK = ZoneInfo("America/New_York")
LONDON = ZoneInfo("Europe/London")
HO_CHI_MINH = ZoneInfo("Asia/Ho_Chi_Minh")

KC_OPEN, KC_CLOSE = (4, 15), (13, 30)      # ICE U.S. coffee "C", New York
RC_OPEN, RC_CLOSE = (9, 0), (17, 30)       # ICE Futures Europe robusta, London
VN_READ = (11, 0)                          # Ho Chi Minh City
VN_RECHECK = (14, 0)                       # only if the 11:00 read still showed an older day
CLOSE_READ_DELAY = timedelta(minutes=30)

SLEEPING, ACTIVE, CLOSE_READ, VN_READ_MODE = "sleeping", "active", "close_read", "vn_read"
VN_RECHECK_MODE = "vn_recheck"


def _utc(d: date, tz: ZoneInfo, hm: tuple[int, int]) -> datetime:
    return datetime(d.year, d.month, d.day, hm[0], hm[1], tzinfo=tz).astimezone(UTC)


@dataclass(frozen=True)
class DayPlan:
    day: date
    vn_read: datetime | None = None
    open: datetime | None = None
    close: datetime | None = None
    close_read: datetime | None = None
    vn_recheck: datetime | None = None


def day_plan(d: date) -> DayPlan:
    if d.weekday() == 5:
        # Saturday: acaphe publishes Saturday VN quotes (the VN market trades),
        # so the VN reads run; no futures polling, no close read.
        return DayPlan(d, vn_read=_utc(d, HO_CHI_MINH, VN_READ), vn_recheck=_utc(d, HO_CHI_MINH, VN_RECHECK))
    us, eu = cal.is_business_day(d, "us"), cal.is_business_day(d, "eu")
    if not (us or eu):
        return DayPlan(d)
    opens = ([_utc(d, NEW_YORK, KC_OPEN)] if us else []) + ([_utc(d, LONDON, RC_OPEN)] if eu else [])
    closes = ([_utc(d, NEW_YORK, KC_CLOSE)] if us else []) + ([_utc(d, LONDON, RC_CLOSE)] if eu else [])
    close = max(closes)
    return DayPlan(d, _utc(d, HO_CHI_MINH, VN_READ), min(opens), close, close + CLOSE_READ_DELAY,
                   _utc(d, HO_CHI_MINH, VN_RECHECK))


@dataclass(frozen=True)
class Phase:
    mode: str                          # active | close_read | vn_read | sleeping
    key: str | None = None             # scheduled read id, "YYYY-MM-DD:close_read"
    until: datetime | None = None      # end of the active window / deadline of a pending read
    next_wake: datetime | None = None  # sleeping only
    next_event: str | None = None      # sleeping only: open | close_read | vn_read


def read_key(d: date, kind: str) -> str:
    return f"{d.isoformat()}:{kind}"


def phase_at(now: datetime, done: set[str] | frozenset[str] = frozenset(), grace_s: float = 3600.0,
             horizon_days: int = 21) -> Phase:
    """What the worker should be doing at `now` (aware datetime), given the
    scheduled reads already done."""
    now = now.astimezone(UTC)
    grace = timedelta(seconds=grace_s)
    upcoming: list[tuple[datetime, str]] = []
    for off in range(-1, horizon_days):
        p = day_plan(now.date() + timedelta(days=off))
        for kind, t in ((VN_READ_MODE, p.vn_read), (VN_RECHECK_MODE, p.vn_recheck), (CLOSE_READ, p.close_read)):
            key = read_key(p.day, kind)
            if t is None or key in done:
                continue
            if t <= now < t + grace:
                return Phase(kind, key=key, until=t + grace)
            if t > now:
                upcoming.append((t, kind))
        if p.open is None:
            continue
        if p.open <= now < p.close:
            return Phase(ACTIVE, until=p.close)
        if p.open > now:
            upcoming.append((p.open, "open"))
    t, event = min(upcoming)
    return Phase(SLEEPING, next_wake=t, next_event=event)
