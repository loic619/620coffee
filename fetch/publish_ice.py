#!/usr/bin/env python3
"""Fetch ICE certified stocks and publish the current window.

620 runs 619's parsers unmodified (see PORTING.md), with `merge=False` so the
result contains only the days this run actually fetched — never accumulated
history. The result is then pruned to the raw-field allow-list and written to
data/ice/ alongside a .status sidecar.

    python fetch/publish_ice.py --days 3          # daily, both markets
    python fetch/publish_ice.py --days 30         # weekly catch-up
    python fetch/publish_ice.py --days 3 --dry-run
    python fetch/publish_ice.py --days 3 --market arabica     # one pass only
    python fetch/publish_ice.py --days 3 --market robusta --budget-min 125

The fetch runs as two passes, ARABICA FIRST, each publishing its own market as
soon as it is fetched. The robusta pass carries a wall-clock budget: its tier-2
sweep stops cleanly when the budget says so, and the pass still publishes what
it has. Run 44052146050 (2026-11-17) is why: one late robusta release walked
the whole 1,810-candidate sweep, the job hit its 150-minute timeout, and the
cancel discarded arabica's three good snapshots along with everything else.

Inside that budget the robusta pass sweeps every window day with no recorded
publish second, newest first — not only the window's last day, which is all
orchestrate.run() sweeps on its own. 2026-12-01 was missed under that rule: no
run ever had it as its last day. See "Interior gaps" below.

Nothing here accumulates. Nothing here derives. History and derivation are
619's, and stay 619's.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "fetch"))

from allowlist import SPECS, prune  # noqa: E402

# Keys under which a dated record may appear. ICE reports use several names for
# "the day this record is about"; a record carrying none of them is kept, since
# guessing it is old would silently drop data.
DATE_KEYS = ("date", "report_date", "month_end", "month", "cut_off_date")

CATALOG = ROOT / "catalog.json"
STAGE = ROOT / "_stage"
OUT = ROOT / "data" / "ice"
MARKETS = ("certified_stocks_arabica", "certified_stocks_robusta")

# Hard rail. 620 publishes a fetch window, never a history: the widest planned
# run is the weekly --days 30 catch-up, so anything approaching a year of
# snapshots means the fetch merged against history or was misconfigured.
# Refusing to write is the safe failure — a public repo cannot un-publish.
MAX_SNAPSHOTS = int(os.environ.get("ICE_MAX_SNAPSHOTS", "60"))


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _record_date(record) -> str | None:
    if not isinstance(record, dict):
        return None
    for key in DATE_KEYS:
        value = record.get(key)
        if isinstance(value, str) and len(value) >= 7:
            return value[:10]
    return None


def trim_to_window(doc: dict, cutoff: str) -> tuple[dict, dict]:
    """Drop dated records older than `cutoff` from every nested list.

    The orchestrator's own structures — recent_activity.*, monthly.* — carry
    accumulated history: a three-snapshot run was observed holding 152 tender
    records reaching back fifteen months. History is 619's, so publishing it
    would breach the architecture even though every field in it is raw.

    This is deliberately belt-and-braces with the fetch window itself. The
    fetch should already return only the window; this guarantees it.
    """
    removed: dict[str, int] = {}

    def walk(value, path=""):
        if isinstance(value, list):
            kept = []
            for item in value:
                stamp = _record_date(item)
                if stamp is not None and stamp < cutoff:
                    removed[path] = removed.get(path, 0) + 1
                    continue
                kept.append(walk(item, path))
            return kept
        if isinstance(value, dict):
            return {k: walk(v, f"{path}.{k}" if path else k) for k, v in value.items()}
        return value

    return walk(doc), removed


# ── Records newer than the window end are held back, not published ──────────
#
# A payload's window end is its newest stock-report snapshot. The per-day
# sources (gradings, grading overview, tenders, iss/recv) are fetched for every
# window day whether or not that day's stock report was found, so a day whose
# report is still missing leaves records dated AFTER the window end. 619's sync
# refuses the whole payload on any such record, and check_payload_window.py
# refuses it here first: run 48053258040 (2026-12-08) lost its whole robusta
# window to 2026-12-07's gradings and grading overview, because 2026-12-07's
# stock report had not been found and the window ended 2026-12-04.
#
# Widening the window end to the newest record instead would publish a window
# claiming coverage of a day that has no snapshot, and 619 keys its coverage on
# that end. Holding the records back loses nothing: 620's stage starts empty, so
# every run re-fetches the per-day sources of every window day, and the held
# records are published by the first run whose window end reaches their date.
# Counted in the status sidecar, never silent.
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def hold_back_after(doc: dict, end: str) -> tuple[dict, dict]:
    """Drop dated records later than `end` (the newest snapshot date) from every
    nested list. Same walk as trim_to_window, upper bound instead of lower; only
    full ISO dates count, as in check_payload_window.py."""
    held: dict[str, int] = {}

    def walk(value, path=""):
        if isinstance(value, list):
            kept = []
            for item in value:
                stamp = _record_date(item)
                if stamp is not None and _ISO_DATE.match(stamp) and stamp > end:
                    held[path] = held.get(path, 0) + 1
                    continue
                kept.append(walk(item, path))
            return kept
        if isinstance(value, dict):
            return {k: walk(v, f"{path}.{k}" if path else k) for k, v in value.items()}
        return value

    return walk(doc), held


# A monthly report carries two dates of its own: `month_end`, the date ICE names
# the file by (Robusta_Coffee_Age_Allowance_YYYYMMDD.xlsx), and `report_date`,
# the date cell in the workbook's header that the shared parser reads. Over the
# 31 months 619 holds (2024-04 to 2026-10) they agree to within one day — the
# header gives the calendar month-end where the file is dated the last business
# day (2026-10-30 file, 2026-10-31 header). A weekend month-end lets the file
# date move up to two days either side, so five days covers every legitimate
# pairing and is far short of a slipped month.
#
# Robusta_Coffee_Age_Allowance_20261130.xlsx (created 2026-12-02) printed
# 2026-12-30 in that header cell — a month after its own file date and four
# weeks after it was published. Published as is (first in the 2026-12-03 00:34Z
# window), it made 619's sync refuse the whole robusta window — a record past
# the window end — on every run since, and had it gone through it would have
# stretched the cohort ageing
# that reads `max(month_end, report_date)` by a month. A header date that
# contradicts the file's own name is a typo in the header, so the file date is
# published in its place and the substitution is recorded in the status sidecar
# — never silently.
REPORT_DATE_MAX_SKEW_DAYS = 5


def reconcile_report_dates(doc: dict) -> tuple[dict, list[dict]]:
    """Replace a monthly report's header date that contradicts its file date.

    Applies to every `monthly.*` record carrying both `month_end` and
    `report_date`, and to the `report_date` of the sheets nested in it (the
    age-allowance `valid` and `transition` tables read the same header cell).
    Returns the document and one entry per corrected record.
    """
    corrections: list[dict] = []
    for section, records in (doc.get("monthly") or {}).items():
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            file_date, header = record.get("month_end"), record.get("report_date")
            if not (isinstance(file_date, str) and isinstance(header, str)):
                continue
            try:
                skew = (date.fromisoformat(header[:10]) - date.fromisoformat(file_date[:10])).days
            except ValueError:
                continue
            if abs(skew) <= REPORT_DATE_MAX_SKEW_DAYS:
                continue
            record["report_date"] = file_date
            for sheet in record.values():
                if isinstance(sheet, dict) and sheet.get("report_date") == header:
                    sheet["report_date"] = file_date
            corrections.append({"path": f"monthly.{section}", "month_end": file_date,
                                "header_report_date": header, "published_report_date": file_date})
    return doc, corrections


def _record_telemetry(orchestrate, out: dict) -> None:
    """Write ice_run_stats.json and print the request picture.

    orchestrate.py records its own telemetry from `__main__` only, and 620
    imports `run()` as a library — so nothing here was writing the stats file
    and the workflow's telemetry artifact came up empty. Observed on run
    34219640496: "No files were found with the provided path". Do what 619's
    CLI does, from this wrapper, so orchestrate.py stays byte-identical.

    Never fatal. This runs after a successful fetch and must not be the thing
    that loses it.
    """
    stats = orchestrate._RUN_STATS
    try:
        orchestrate._record_run_stats(
            outcome=("aborted_429" if stats["aborted_by_429"]
                     else "aborted_403" if stats["aborted_by_403"]
                     else "completed"),
            sweep_day=out.get("_sweep_day"),
        )
    except Exception as e:  # noqa: BLE001
        print(f"[fetch]   run telemetry not recorded: {e}")

    # Same two lines 619 prints, so a run's economics can be read off the log
    # without downloading the artifact — and compared line for line with 619's.
    print(f"WAIT: publicdocs {stats['wait_publicdocs_s']/60:.1f} min · "
          f"marketdata {stats['wait_marketdata_s']/60:.1f} min · "
          f"retry-after {sum(stats['retry_after_waits'])/60:.1f} min "
          f"over {stats['requests']} requests")
    print(f"RATE: {stats['http_429']} x 429 · "
          f"{stats['http_403']} x 403 · "
          f"{len(stats['retry_after_waits'])} Retry-After waits "
          f"({round(sum(stats['retry_after_waits']))}s total) · "
          f"{stats['throttle_bumps']} throttle bumps · "
          f"{stats['sweep_gets']} sweep GETs · "
          f"{stats['http_404']} x 404 · "
          f"{stats['ok_200']} x 200")


# ── Passes, one market each ──────────────────────────────────────────────────
#
# orchestrate.run() fetches both markets and writes both at the very end, so a
# run that dies anywhere in the robusta half loses arabica too. orchestrate.py
# stays byte-identical to 619 (PORTING.md), so the split is done from here: the
# same run() is called once per market, with the OTHER market's pull functions
# replaced by no-request stubs for the duration of the call. run() looks those
# functions up as module globals at call time, so swapping the attribute is
# enough, and every one is restored on the way out.

PASSES = ("arabica", "robusta")
MARKET_OF_PASS = {"arabica": "certified_stocks_arabica", "robusta": "certified_stocks_robusta"}

# Every network-touching pull run() makes, by the market it belongs to.
_ARABICA_PULLS = ("pull_arabica_xls", "pull_arabica_ageing")
_ROBUSTA_DAILY_PULLS = ("pull_gradings", "pull_grading_appeals", "pull_iss_recv_daily",
                        "pull_tenders", "pull_grading_overview", "pull_infested_warrant")
_ROBUSTA_MONTHLY_PULLS = ("pull_iss_recv_monthly", "pull_age_allowance")
_ROBUSTA_PULLS = ("pull_stock_report",) + _ROBUSTA_DAILY_PULLS + _ROBUSTA_MONTHLY_PULLS
# The two that return a list of (url, parsed); every other pull returns a pair.
_LIST_PULLS = frozenset({"pull_gradings", "pull_grading_appeals"})


def _empty_result(name: str):
    return [] if name in _LIST_PULLS else (None, None)


def _stub(name: str):
    def stub(*_args, **_kwargs):
        return _empty_result(name)
    stub.__name__ = f"{name}__stubbed"
    return stub


@contextmanager
def _patched(module, **attrs):
    """Set module attributes for the duration of a block, then restore them."""
    saved = {k: getattr(module, k) for k in attrs}
    try:
        for k, v in attrs.items():
            setattr(module, k, v)
        yield
    finally:
        for k, v in saved.items():
            setattr(module, k, v)


# ── The robusta budget ───────────────────────────────────────────────────────
#
# Wall-clock, measured from the start of the robusta pass. Two deadlines:
#
#   sweep deadline  total − reserve. Past it, the tier-2 sweep stops at its next
#                   candidate and no further stock-report search is started.
#   hard deadline   total. Past it, per-day and monthly robusta pulls return
#                   empty without a request, so run() reaches its write.
#
# The reserve is what has to happen AFTER the sweep: the per-day sources for
# every window day (620's stage is fresh each run, so every window day is a
# "gap" to orchestrate) plus the monthly walk-back. Measured shape: a day is
# ~8 GETs at the 8 s marketdata throttle (~64 s); the monthly walk-back is up to
# 30 GETs. Rounded up so a slow day still fits.
PER_DAY_RESERVE_S = 80
MONTHLY_RESERVE_S = 300
DEFAULT_ROBUSTA_BUDGET_MIN = float(os.environ.get("ICE_ROBUSTA_BUDGET_MIN", "125"))


class SweepBudgetExhausted(Exception):
    """Raised inside the tier-2 sweep when the sweep deadline has passed.

    Never escapes the pull_stock_report wrapper. It is an exception rather than
    a generator that simply stops, because a sweep loop that runs out of
    candidates sets `sweep_exhausted` and announces a LATE RELEASE — a claim
    about where ICE put the file, which a budget stop does not support.
    """


class Budget:
    def __init__(self, total_s: float, reserve_s: float, clock=time.monotonic):
        self.clock = clock
        self.start = clock()
        self.total_s = total_s
        self.reserve_s = min(reserve_s, total_s)
        self.sweep_deadline = self.start + total_s - self.reserve_s
        self.hard_deadline = self.start + total_s
        self.sweep_cut: dict | None = None
        self.skipped: Counter = Counter()

    def sweep_over(self) -> bool:
        return self.clock() >= self.sweep_deadline

    def hard_over(self) -> bool:
        return self.clock() >= self.hard_deadline

    def elapsed_min(self) -> float:
        return (self.clock() - self.start) / 60

    def summary(self) -> dict:
        return {
            "total_min": round(self.total_s / 60, 1),
            "reserve_min": round(self.reserve_s / 60, 1),
            "elapsed_min": round(self.elapsed_min(), 1),
            "sweep_cut": self.sweep_cut,
            "skipped_pulls": dict(sorted(self.skipped.items())),
        }


def reserve_for(days: int) -> float:
    return days * PER_DAY_RESERVE_S + MONTHLY_RESERVE_S


def _budgeted_sweep_times(original, budget: Budget):
    def sweep_times():
        candidates = original()

        def walk():
            for i, hhmmss in enumerate(candidates):
                if budget.sweep_over():
                    raise SweepBudgetExhausted(hhmmss, i, len(candidates))
                yield hhmmss
        return walk()
    return sweep_times


def _budgeted_stock_report(original, budget: Budget, known=None):
    """`known(d)` -> True when d has a recorded publish second. Such a day is
    one tier-0 GET, not a search, so it is fetched until the HARD deadline: the
    gap sweep runs before run()'s hole recovery and may use the whole sweep
    budget, and a known day must not be dropped from the publish for it."""
    def pull_stock_report(d, *, sweep=True):
        cheap = known is not None and not sweep and known(d)
        if budget.hard_over() if cheap else budget.sweep_over():
            budget.skipped["pull_stock_report"] += 1
            return None, None
        try:
            return original(d, sweep=sweep)
        except SweepBudgetExhausted as stop:
            at, index, total = stop.args
            budget.sweep_cut = {"day": d.isoformat(), "stopped_before": at,
                                "candidates_walked": index, "candidates_total": total}
            print(f"::warning::[budget] tier-2 sweep for {d} stopped at {at} "
                  f"({index}/{total} candidates, {budget.elapsed_min():.0f} min into the "
                  f"robusta pass) — not found inside the budget. This is a budget stop, "
                  f"not a LATE RELEASE. The next run whose window still holds {d} "
                  f"sweeps it again (gap sweep, tiers 1 and 2), resuming at {at} from "
                  f"the committed sweep cursor; once {d} leaves every run's window, "
                  f"only a dispatch with a wider `days` reaches it.",
                  flush=True)
            return None, None
    return pull_stock_report


def _budgeted_pull(name: str, original, budget: Budget):
    def pull(*args, **kwargs):
        if budget.hard_over():
            if not budget.skipped[name]:
                print(f"::warning::[budget] hard deadline reached — {name} skipped "
                      f"from here on", flush=True)
            budget.skipped[name] += 1
            return _empty_result(name)
        return original(*args, **kwargs)
    return pull


# ── Holes 620 cannot publish ─────────────────────────────────────────────────
#
# orchestrate treats every hit-log date missing from its stored robusta JSON as
# a "hole" and recovers up to RECOVER_MAX of them per run, then fetches the
# per-day sources for every one it recovers. In 619 that JSON is the full
# history, so a hole is a real gap. In 620 the stage starts EMPTY every run, so
# every date in the hit log is a "hole": run 44052146050 listed 111 of them,
# re-fetched the 20 oldest (June), pulled their per-day sources, and then
# trim_to_window() dropped every one of those records before publishing.
#
# History is 619's. Dates before this run's window are therefore reported to
# orchestrate as already held, so it neither searches for them nor drags their
# per-day sources along. Dates inside the window are left alone — on the weekly
# --days 30 run, recovering them is the only way their stock reports arrive.

def window_days(orchestrate, days: int, now_utc: datetime | None = None) -> list[date]:
    """The business days orchestrate.run(days_back=days) will cover.

    Mirrors run()'s anchor rule exactly: prior business day, or today once it is
    18:00 UTC or later."""
    now_utc = now_utc or datetime.now(UTC)
    anchor = now_utc.date() if now_utc.hour >= 18 else now_utc.date() - timedelta(days=1)
    while anchor.weekday() >= 5:
        anchor -= timedelta(days=1)
    return sorted(orchestrate._biz_days_back(anchor, days))


def held_upstream_dates(orchestrate, window_start: date) -> list[str]:
    """Hit-log dates older than the window: 619's to hold, not 620's to fetch."""
    start = window_start.isoformat()
    return sorted({h["date"] for h in orchestrate._load_stock_report_hits()
                   if h.get("date") not in ("bootstrap", None) and h["date"] < start})


def _holding(original, robusta_path: Path, held: list[str]):
    held_snaps = [{"date": iso} for iso in held]

    def load_existing_json(path):
        doc = original(path)
        if not held or Path(path) != robusta_path:
            return doc
        doc = dict(doc or {})
        doc["snapshots"] = list(doc.get("snapshots") or []) + held_snaps
        return doc
    return load_existing_json


# ── Interior gaps: every missing window day gets the full search ─────────────
#
# run() gives the tier-2 sweep to ONE day, the last of its window; every other
# window day gets tiers 0 and 1 only, and tier 1 alone finds about a third of
# days. A day that is never the last day of any run's window is therefore never
# swept. 2026-12-01 fell through exactly that: the run that fired 12-01 17:16Z
# anchored on 11-30 (before 18:00 UTC the anchor is the prior business day),
# the next one, 12-02 22:38Z, anchored on 12-02, and the republish of 12-04
# anchored on 12-03. Each tried 12-01's tier-1 guesses (404) and moved on. A
# wider `days`, or the Sunday 30-day pass, hits the same rule.
#
# So, before run(), the robusta pass searches with the sweep every window day
# that has no recorded publish second and no filed no-release, NEWEST FIRST:
# the anchor keeps the priority it had, and older gaps take what the budget
# leaves. A second found here lands in the hit log, and run() then fetches the
# day as it fetches any known day — one tier-0 GET, through its recent-days loop
# or its hole recovery. Inside run() nothing is swept a second time: a day this
# pass searched and missed returns empty with no request, and every other day
# gets tiers 0 and 1 exactly as before.
#
# Bounds. The sweeps share the pass's one wall-clock budget, so a run still
# walks at most one sweep window's worth of tier-2 seconds, as before; the cap
# below bounds the tier-1 guesses (~40 GETs a day) that come on top. With no
# budget only the newest gap is searched, which is what run() did on its own.
# A day a run could not finish is searched again by the next run whose window
# still holds it, resuming from the committed sweep cursor (below).
GAP_SWEEP_MAX_DAYS = 4


def no_release_dates(orchestrate) -> set[str]:
    """Dates filed in no_release_days.json: ICE published nothing, so there is
    no second to search for. Unreadable file -> warned, and treated as empty
    (searching a closed day wastes requests; it loses no data)."""
    path = Path(orchestrate.STOCK_REPORT_HITS_PATH).with_name("no_release_days.json")
    if not path.is_file():
        return set()
    try:
        days = json.loads(path.read_text()).get("days") or []
    except (OSError, ValueError, AttributeError) as e:
        print(f"::warning::[gaps] {path.name} unreadable ({type(e).__name__}); "
              f"no day is treated as a no-release", flush=True)
        return set()
    return {d["date"] for d in days if isinstance(d, dict) and d.get("date")}


def gap_days(orchestrate, window: list[date]) -> list[date]:
    """Window days with no recorded publish second and no filed no-release,
    newest first."""
    settled = {h.get("date") for h in orchestrate._load_stock_report_hits()}
    settled |= no_release_dates(orchestrate)
    return sorted((d for d in window if d.isoformat() not in settled), reverse=True)


def sweep_gaps(orchestrate, pull, gaps: list[date], searched: dict[str, bool], *,
               anchor: date | None, budget: Budget | None, max_days: int) -> dict:
    """Search each gap with tiers 1 and 2, newest first, until the cap, the
    budget or a refusal stops it. Fills `searched` (ISO date -> found) and
    returns the per-day outcome for the status sidecar.

    `sweep_exhausted` is a single run-wide flag in orchestrate, read by run() to
    announce a late release for its anchor. It is reset before each day and,
    at the end, left holding the anchor's own outcome, so run() announces what
    it would have announced had it swept the anchor itself."""
    stats = orchestrate._RUN_STATS
    outcome: dict[str, list[str]] = {"found": [], "late_release": [], "budget_cut": [],
                                     "refused": [], "not_reached": []}
    anchor_exhausted = False
    if gaps:
        orchestrate._begin_section("robusta gap sweep")
        print(f"[gaps] {len(gaps)} window day(s) with no recorded second, newest "
              f"first: {', '.join(d.isoformat() for d in gaps)}", flush=True)
    for i, d in enumerate(gaps):
        iso = d.isoformat()
        rate = orchestrate._RATE_STATE
        if i >= max_days or (budget is not None and budget.sweep_over()) \
                or rate["aborted"] or rate["section_blocked"]:
            outcome["not_reached"].append(iso)
            continue
        stats["sweep_exhausted"] = False
        cut_before = budget.sweep_cut if budget is not None else None
        url, _parsed = pull(d, sweep=True)
        searched[iso] = url is not None
        if url is not None:
            kind = "found"
        elif budget is not None and budget.sweep_cut is not cut_before \
                and (budget.sweep_cut or {}).get("day") == iso:
            kind = "budget_cut"
        elif stats["sweep_exhausted"]:
            kind = "late_release"
        else:
            kind = "refused"
        outcome[kind].append(iso)
        if d == anchor:
            anchor_exhausted = kind == "late_release"
        elif kind == "late_release":
            print(f"::warning::[gaps] robusta {iso}: swept the whole window, no report. "
                  f"Late release or a closed day; needs its second or a no-release "
                  f"entry (record-ice-operator-entry).", flush=True)
    stats["sweep_exhausted"] = anchor_exhausted
    for kind in ("budget_cut", "refused", "not_reached"):
        if outcome[kind]:
            print(f"::warning::[gaps] robusta {kind.replace('_', ' ')}: "
                  f"{', '.join(outcome[kind])} — searched again by the next run "
                  f"whose window holds it", flush=True)
    return {k: v for k, v in outcome.items() if v}


# ── Sweep cursor: an unfinished tier-2 walk resumes on the next run ──────────
#
# orchestrate keeps ONE resume point, {"date", "last_tried"}, in
# stock_report_cursor.json. That file is per-run here (git-ignored, and a hosted
# runner starts clean), so every run restarted the walk at 10:29:50. Run
# 48053258040 (2026-12-08) walked 2026-12-07 to 10:56:55 inside its budget and
# stopped; the next run's gap sweep began again at 10:29:50 and the 184 seconds
# left were never reached.
#
# Committing orchestrate's own file would not be enough: it holds one date, and
# the gap sweep walks several days per run, so a later day's walk overwrites an
# earlier day's resume point (and a sweep-found day's finally block rewrites the
# cursor it has just cleared). orchestrate.py must also stay byte-identical with
# 619. So 620 keeps its own per-date store beside it, stock_report_sweep_cursor
# .json, committed by scripts/commit_ice_window.sh with the hit log, and hands
# orchestrate the one entry for the day it is about to sweep.
#
# Committed rather than kept in actions/cache: the commit step already exists
# and runs after every publish; a cache entry is immutable per key, evicted
# after 7 days unused, and scoped by branch, so "always restore the newest"
# needs a unique key per run plus a restore-key prefix, and a dispatch on
# another ref would not see it. The file holds dates and HHMMSS seconds
# already ruled out — public facts of the same kind as the committed hit log.
#
# Safety, because a wrong resume point loses a day for good:
#   * entries are keyed by date, so one date's cursor can never skip another's
#     seconds;
#   * a date found by any tier clears its own entry;
#   * an entry is honoured only if its walk happened after the window's last
#     second had passed on that date, plus an hour (PUBLISH_TZ below). A 404
#     asked before the file could exist rules nothing out;
#   * an unreadable file, a malformed entry or a second outside the sweep
#     window is ignored (warned): the walk then starts at the top, which costs
#     time and never data.
SWEEP_CURSOR_NAME = "stock_report_sweep_cursor.json"
SWEEP_CURSOR_KEEP = 60
# The HHMMSS in ICE's stock-report file name is US Eastern time, not UTC and
# not London: the reports appear after ~15:00 UTC (observed by the operator as
# "after 22:00 UTC+7"), and 10:34 ET is 15:34 UTC in winter, where 10:34 London
# would be 10:34 UTC. No run's log can show it directly: before 18:00 UTC the
# anchor is the prior business day, so no run asks for day D before the evening
# of D. Using New York here only makes the settle check stricter if that is
# ever wrong (10:59:59 ET is later than 10:59:59 London on every date).
PUBLISH_TZ = ZoneInfo("America/New_York")
CURSOR_SETTLE = timedelta(hours=1)
_HHMMSS = re.compile(r"^\d{6}$")


def sweep_cursor_path(orchestrate) -> Path:
    return Path(orchestrate.STOCK_REPORT_CURSOR_PATH).with_name(SWEEP_CURSOR_NAME)


def load_sweep_cursors(orchestrate) -> dict[str, dict]:
    """date ISO -> {"last_tried", "at"}. Missing file -> {}; unreadable -> {} (warned)."""
    path = sweep_cursor_path(orchestrate)
    if not path.is_file():
        return {}
    try:
        sweeps = json.loads(path.read_text()).get("sweeps")
        if not isinstance(sweeps, dict):
            raise ValueError("no 'sweeps' mapping")
    except (OSError, ValueError, AttributeError) as e:
        print(f"::warning::[cursor] {path.name} unreadable ({type(e).__name__}: {e}); "
              f"every sweep starts at the top of the window", flush=True)
        return {}
    return {k: v for k, v in sweeps.items() if isinstance(v, dict)}


def save_sweep_cursors(orchestrate, sweeps: dict[str, dict]) -> None:
    keep = dict(sorted(sweeps.items())[-SWEEP_CURSOR_KEEP:])
    doc = {"note": "Per-date tier-2 sweep resume points for the robusta stock report: "
                   "the last HHMMSS already ruled out (404) and when (UTC). Written and "
                   "read by fetch/publish_ice.py; an entry is cleared when its date is found.",
           "sweeps": keep}
    sweep_cursor_path(orchestrate).write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")


def window_settled_at(orchestrate, d: date) -> datetime:
    """When a 404 for `d` becomes durable: the sweep window's last second on
    that date, in the file name's time zone, plus CURSOR_SETTLE."""
    h, m, s = orchestrate.STOCK_REPORT_SWEEP_RANGE[1]
    return datetime(d.year, d.month, d.day, h, m, s, tzinfo=PUBLISH_TZ) + CURSOR_SETTLE


def resume_point(orchestrate, sweeps: dict[str, dict], d: date) -> str | None:
    """The second to resume after for `d`, or None to walk from the top."""
    iso = d.isoformat()
    entry = sweeps.get(iso)
    if not entry:
        return None
    last, at = entry.get("last_tried"), entry.get("at")
    lo, hi = (f"{h:02d}{m:02d}{s:02d}" for h, m, s in orchestrate.STOCK_REPORT_SWEEP_RANGE)
    try:
        if not (isinstance(last, str) and _HHMMSS.match(last) and lo <= last <= hi):
            raise ValueError(f"last_tried {last!r} is not a second in {lo}-{hi}")
        when = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        if when.tzinfo is None:
            raise ValueError(f"at {at!r} has no time zone")
    except ValueError as e:
        print(f"::warning::[cursor] {iso}: entry ignored ({e}); sweeping from the top",
              flush=True)
        return None
    settled = window_settled_at(orchestrate, d)
    if when < settled:
        print(f"::warning::[cursor] {iso}: entry written {at}, before the window "
              f"settled ({settled.astimezone(UTC).isoformat()}); ignored", flush=True)
        return None
    return last


def _resuming(original, orchestrate):
    """pull_stock_report with a per-date resume point, kept in the committed
    store. Wraps orchestrate's function, never edits it."""
    def pull_stock_report(d, *, sweep=True):
        iso = d.isoformat()
        sweeps = load_sweep_cursors(orchestrate)
        resume = resume_point(orchestrate, sweeps, d) if sweep else None
        if sweep:
            # Hand orchestrate this date's entry, and only it. Its tried_tier1
            # list is a different fact and is left as it is.
            run_cursor = {k: v for k, v in orchestrate._load_cursor().items()
                          if k not in ("date", "last_tried")}
            if resume:
                run_cursor.update(date=iso, last_tried=resume)
            Path(orchestrate.STOCK_REPORT_CURSOR_PATH).write_text(json.dumps(run_cursor, indent=2))
        url = None
        try:
            url, parsed = original(d, sweep=sweep)
            return url, parsed
        finally:
            # Runs on a budget stop too (SweepBudgetExhausted passes through).
            changed = False
            if url is not None:
                changed = sweeps.pop(iso, None) is not None
            elif sweep:
                after = orchestrate._load_cursor()
                last = after.get("last_tried")
                if after.get("date") == iso and isinstance(last, str) and last != resume:
                    sweeps[iso] = {"last_tried": last,
                                   "at": datetime.now(UTC).isoformat(timespec="seconds")}
                    changed = True
            if changed:
                save_sweep_cursors(orchestrate, sweeps)
    return pull_stock_report


def _after_gap_sweep(inner, searched: dict[str, bool]):
    """pull_stock_report as run() sees it once the gap sweep has run: never a
    second sweep, and nothing at all for a day already searched and missed."""
    def pull_stock_report(d, *, sweep=True):
        if searched.get(d.isoformat()) is False:
            return None, None
        return inner(d, sweep=False)
    return pull_stock_report


def run_pass(which: str, days: int, *, budget: Budget | None = None) -> dict:
    """Run orchestrate.run() for ONE market, staging into _stage/<which>/.

    merge=False → the fetched window only. Each pass has its own stage directory
    so the stubbed half of one pass can never be read back by the other (the
    robusta JSON's daily_fetched ledger in particular would tell the robusta
    pass that window days had already been fetched).
    """
    if which not in PASSES:
        raise ValueError(f"unknown pass {which!r}")
    os.environ.setdefault("ICE_STAGE_DIR", str(STAGE))
    from scraper.sources.ice_certified_stocks import orchestrate

    stage = STAGE / which
    stage.mkdir(parents=True, exist_ok=True)
    attrs: dict = {"OUT_DIR": stage}

    if which == "arabica":
        attrs.update({name: _stub(name) for name in _ROBUSTA_PULLS})
        # Nothing in this pass may search for a robusta day, so the hit log is
        # hidden too — otherwise run() announces 100+ "holes" it then stubs.
        attrs["_load_stock_report_hits"] = lambda: []
        print(f"=== pass 1/2 · arabica · {days} business days "
              f"(robusta pulls stubbed, no requests) ===", flush=True)
    else:
        attrs.update({name: _stub(name) for name in _ARABICA_PULLS})
        # The arabica pass has already published the ageing report it found.
        attrs["_have_ageing_for"] = lambda _month: True
        days_in_window = window_days(orchestrate, days)
        held = held_upstream_dates(orchestrate, days_in_window[0])
        if held:
            print(f"[620] {len(held)} hit-log day(s) before the window start "
                  f"{days_in_window[0]} treated as held: 620 publishes a window and "
                  f"619 holds history, so they are not re-fetched "
                  f"({held[0]} → {held[-1]})", flush=True)
        attrs["_load_existing_json"] = _holding(
            orchestrate._load_existing_json, stage / "certified_stocks_robusta.json", held)
        gaps = gap_days(orchestrate, days_in_window)
        searched: dict[str, bool] = {}
        # Innermost: the resume point is handed over and read back around the
        # real function, so a budget stop raised inside it is still recorded.
        pull = _resuming(orchestrate.pull_stock_report, orchestrate)
        if budget is not None:
            attrs["_stock_report_sweep_times"] = _budgeted_sweep_times(
                orchestrate._stock_report_sweep_times, budget)
            pull = _budgeted_stock_report(
                pull, budget, known=lambda d: orchestrate._recorded_time_for(d) is not None)
        attrs["pull_stock_report"] = _after_gap_sweep(pull, searched)
        if budget is not None:
            for name in _ROBUSTA_DAILY_PULLS + _ROBUSTA_MONTHLY_PULLS:
                attrs[name] = _budgeted_pull(name, getattr(orchestrate, name), budget)
            print(f"=== pass 2/2 · robusta · {days} business days · budget "
                  f"{budget.total_s/60:.0f} min (sweep stops at "
                  f"{(budget.total_s - budget.reserve_s)/60:.0f} min) ===", flush=True)
        else:
            print(f"=== pass 2/2 · robusta · {days} business days · no budget ===", flush=True)

    with _patched(orchestrate, **attrs):
        gap_sweep = None
        if which == "robusta":
            # Inside the patch: the sweep's own generator is the budgeted one.
            gap_sweep = sweep_gaps(
                orchestrate, pull, gaps, searched, anchor=days_in_window[-1], budget=budget,
                max_days=GAP_SWEEP_MAX_DAYS if budget is not None else 1)
            # A filed no-release is a known gap, not a miss: say so in the status.
            closed = no_release_dates(orchestrate)
            closed_in_window = [d.isoformat() for d in days_in_window if d.isoformat() in closed]
            if closed_in_window:
                gap_sweep["no_release"] = closed_in_window
        out = orchestrate.run(days_back=days, write=True, merge=False, skip_monthly=False)
    if gap_sweep is not None:
        out["_gap_sweep"] = gap_sweep
    _record_telemetry(orchestrate, out)
    if budget is not None:
        out["_budget"] = budget.summary()
        print(f"[budget] robusta pass used {budget.elapsed_min():.1f} of "
              f"{budget.total_s/60:.0f} min · {json.dumps(out['_budget'])}", flush=True)
    return out


def fetch_and_publish(passes: tuple[str, ...], days: int, cutoff: str, *,
                      budget_min: float = DEFAULT_ROBUSTA_BUDGET_MIN,
                      dry_run: bool = False, skip_fetch: bool = False) -> int:
    """Run each pass and publish its market BEFORE the next pass starts.

    Arabica goes first: it is a handful of GETs and never searches, so its data
    is on disk (and, in the workflow, committed and pushed) before the robusta
    sweep can spend any time at all."""
    failures = 0
    for which in sorted(passes, key=PASSES.index):
        notes = None
        if not skip_fetch:
            budget = (Budget(budget_min * 60, reserve_for(days))
                      if which == "robusta" else None)
            out = run_pass(which, days, budget=budget)
            notes = {key: out[f"_{key}"] for key in ("budget", "gap_sweep")
                     if f"_{key}" in out} or None
        print(f"=== publish {which} · keeping records dated {cutoff} or later ===", flush=True)
        failures += publish(cutoff, dry_run=dry_run, markets=(MARKET_OF_PASS[which],),
                            stage=STAGE / which, notes=notes)
    return failures


def publish(cutoff: str, dry_run: bool = False, *, markets: tuple[str, ...] = MARKETS,
            stage: Path | None = None, notes: dict | None = None) -> int:
    """Publish `markets` from `stage` (default: STAGE). `notes`, if given, is
    recorded in each status sidecar — the robusta pass puts its budget there."""
    OUT.mkdir(parents=True, exist_ok=True)
    stage = stage if stage is not None else STAGE
    failures = 0
    published: dict[str, dict] = {}

    for market in markets:
        staged = stage / f"{market}.json"
        status_path = OUT / f"{market}_latest.status.json"
        payload_path = OUT / f"{market}_latest.json"

        if not staged.is_file():
            print(f"[publish] {market}: nothing staged — fetch produced no file")
            status = {"dataset": f"ice.{market}", "ok": False, "fetched_at": now(),
                      "error": "fetch produced no staged output"}
            if not dry_run:
                status_path.write_text(json.dumps(status, indent=2) + "\n")
            failures += 1
            continue

        raw = json.loads(staged.read_text())
        kept, dropped = prune(raw, SPECS[market])
        # Before the trim: the trim keys on report_date first, so a header date
        # pushed a month forward would also keep an out-of-window month alive.
        kept, corrected = reconcile_report_dates(kept)
        kept, trimmed = trim_to_window(kept, cutoff)

        snapshots = kept.get("snapshots") or []
        dates = sorted(s["date"] for s in snapshots if isinstance(s, dict) and s.get("date"))
        held: dict[str, int] = {}
        if dates:
            kept, held = hold_back_after(kept, dates[-1])

        body = json.dumps(kept, indent=1, ensure_ascii=False, sort_keys=True) + "\n"
        digest = sha256_bytes(body.encode())

        status = {
            "dataset": f"ice.{market}",
            "ok": bool(snapshots),
            "fetched_at": now(),
            "payload": payload_path.name,
            "sha256": digest,
            "bytes": len(body.encode()),
            "snapshots": len(snapshots),
            "window": {"start": dates[0], "end": dates[-1]} if dates else None,
            "errors": raw.get("errors") or [],
            "dropped_fields": sorted(dropped),
            "trimmed_before": cutoff,
            "trimmed_records": trimmed,
        }
        if corrected:
            status["report_date_corrections"] = corrected
        if held:
            status["held_after_window_end"] = held
            print(f"::warning::{market}: held back {sum(held.values())} record(s) dated "
                  f"after the window end {dates[-1]} (that day's snapshot is not in yet): "
                  + ", ".join(f"{k}={v}" for k, v in sorted(held.items())))
        if notes:
            status.update(notes)

        print(f"[publish] {market}: {len(snapshots)} snapshot(s) "
              f"{status['window'] or '—'} · {len(body)/1000:.0f} kB")
        if dropped:
            print(f"[publish]   dropped (not raw): {', '.join(sorted(dropped))}")
        for c in corrected:
            print(f"::warning::{market}: {c['path']} {c['month_end']} — header date "
                  f"{c['header_report_date']} contradicts the file date; published "
                  f"report_date {c['published_report_date']}")
        if trimmed:
            total = sum(trimmed.values())
            print(f"[publish]   trimmed {total} record(s) older than {cutoff}: "
                  + ", ".join(f"{k}={v}" for k, v in sorted(trimmed.items())))
        if not snapshots:
            print("[publish]   WARNING: no snapshots — publishing status only")
            failures += 1

        if len(snapshots) > MAX_SNAPSHOTS:
            print(f"[publish]   REFUSING: {len(snapshots)} snapshots exceeds the "
                  f"{MAX_SNAPSHOTS}-snapshot window rail. 620 publishes a fetch "
                  f"window, not history. Nothing written.")
            status["ok"] = False
            status["error"] = (f"payload had {len(snapshots)} snapshots, rail is "
                               f"{MAX_SNAPSHOTS}")
            if not dry_run:
                status_path.write_text(json.dumps(status, indent=2) + "\n")
            failures += 1
            continue

        if dry_run:
            print(f"[publish]   --dry-run: would write {payload_path.name}")
            continue

        # A payload with no snapshots is not published: it would replace a good
        # window with an empty one for any consumer reading the file directly.
        # The status file still records the failed attempt.
        if snapshots:
            payload_path.write_text(body)
            published[market] = status
        status_path.write_text(json.dumps(status, indent=2) + "\n")

    if published and not dry_run:
        update_catalog(published)

    return failures


CATALOG_META = {
    "certified_stocks_arabica": ("ICE certified arabica stocks — current window", "daily"),
    "certified_stocks_robusta": ("ICE certified robusta stocks — current window", "daily"),
}


def update_catalog(entries: dict[str, dict]) -> None:
    """Refresh catalog.json for the markets this run published.

    The catalogue is a discovery index, not a mirror manifest: one entry per
    dataset currently published, carrying the hash a consumer verifies against.
    A market that failed this run keeps its previous entry — the payload on disk
    is still the last good one.
    """
    if not CATALOG.is_file():
        raise SystemExit(f"[publish] {CATALOG} is missing — refusing to create one. "
                         f"The catalogue is committed state, not a side effect.")
    catalog = json.loads(CATALOG.read_text())
    by_id = {d["id"]: d for d in catalog.get("datasets", [])}

    for market, info in entries.items():
        title, cadence = CATALOG_META[market]
        dataset_id = f"ice.{market}_latest"
        entry = by_id.get(dataset_id, {})
        entry.update({
            "id": dataset_id,
            "title": title,
            "description": ("The days most recently fetched from ICE's published "
                            "certified-stock reports. A window, not a history."),
            "source": "ice",
            "path": f"data/ice/{market}_latest.json",
            "format": "json",
            "bytes": info["bytes"],
            "sha256": info["sha256"],
            "updated_at": info["fetched_at"],
            "cadence": cadence,
            "coverage": ({"start": info["window"]["start"], "end": info["window"]["end"]}
                         if info.get("window") else None),
            "upstream": "https://www.ice.com/",
        })
        if entry["coverage"] is None:
            entry.pop("coverage")
        by_id[dataset_id] = entry

    catalog["datasets"] = sorted(by_id.values(), key=lambda d: d["id"])
    catalog["generated_at"] = now()
    CATALOG.write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n")
    print(f"[publish] catalogue updated — {len(catalog['datasets'])} dataset(s)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=3,
                    help="business-day window to fetch (3 daily, 30 weekly catch-up)")
    ap.add_argument("--dry-run", action="store_true", help="fetch and prune, write nothing")
    ap.add_argument("--skip-fetch", action="store_true",
                    help="publish from an already-staged fetch (for tests)")
    ap.add_argument("--market", choices=("both",) + PASSES, default="both",
                    help="which pass to run; 'both' runs arabica, publishes it, then robusta")
    ap.add_argument("--budget-min", type=float, default=DEFAULT_ROBUSTA_BUDGET_MIN,
                    help="wall-clock budget for the robusta pass, in minutes")
    args = ap.parse_args()

    # A cancelled run's log is all there is to diagnose it, and a block-buffered
    # stdout delivers it in bursts or not at all (run 44052146050's timestamps
    # arrived in two bursts, at 09:13 and 11:24). The workflow also runs -u.
    sys.stdout.reconfigure(line_buffering=True)

    # Calendar margin over the business-day window: --days 3 spans a weekend,
    # and a report can be published a day or two late.
    cutoff = (datetime.now(UTC).date() - timedelta(days=args.days * 2 + 7)).isoformat()
    passes = PASSES if args.market == "both" else (args.market,)

    print(f"=== ICE fetch · window = {args.days} business days · merge=False · "
          f"passes = {', '.join(passes)} ===")
    return fetch_and_publish(passes, args.days, cutoff, budget_min=args.budget_min,
                             dry_run=args.dry_run, skip_fetch=args.skip_fetch)


if __name__ == "__main__":
    raise SystemExit(main())
