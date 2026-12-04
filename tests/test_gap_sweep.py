"""Every window day with no recorded publish second gets the full search.

run() sweeps only the last day of its window. 2026-12-01 was never that day
(runs anchored on 11-30, 12-02 and 12-03), so it only ever got tier 1, which
missed, and the session stayed out of every payload. publish_ice.py now sweeps
each such gap before run(), newest first, inside the pass's one budget, and
run() fetches whatever it found with one tier-0 GET.

620-only: orchestrate.py stays byte-identical with 619 (parity check 9.05), so
the fix lives in the wrapper, and so do these tests.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "fetch"))
sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location("publish_ice", ROOT / "fetch" / "publish_ice.py")
publish_ice = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(publish_ice)

from scraper.sources.ice_certified_stocks import orchestrate  # noqa: E402

D = date.fromisoformat
# The 620 hit log around the hole, as it stood on 2026-12-04.
HITS_AROUND_1201 = [("2026-11-27", "103711"), ("2026-11-30", "103336"),
                    ("2026-12-02", "105447"), ("2026-12-03", "105504")]
CSV = ('"Commodity","CutOffDate","PortId","LotsWithValCert","LotsNonTend","LotsSuspended"\n'
       '"RC","30-Nov-2026","ANT","4948","16","19"\n'
       '"GrandTotal","","","4948","16","19"\n')


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class Resp:
    def __init__(self, status_code=404, text=""):
        self.status_code = status_code
        self.text = text
        self.content = text.encode()
        self.headers = {}


def _stock_url(iso: str, hhmmss: str) -> str:
    return orchestrate.F.ROBUSTA_STOCK_REPORT_CSV.format(
        yyyymmdd=iso.replace("-", ""), hhmmss=hhmmss)


@pytest.fixture
def ice(tmp_path, monkeypatch):
    """orchestrate's files in a tmpdir, a fake clock, and a fake ICE that serves
    exactly the stock-report URLs placed in `served` (404 for everything else)."""
    monkeypatch.setattr(orchestrate, "STOCK_REPORT_HITS_PATH", tmp_path / "hits.json")
    monkeypatch.setattr(orchestrate, "STOCK_REPORT_CURSOR_PATH", tmp_path / "cursor.json")
    monkeypatch.setattr(orchestrate, "RUN_STATS_PATH", tmp_path / "run_stats.json")
    monkeypatch.setattr(orchestrate, "OUT_DIR", tmp_path / "orig_stage")
    monkeypatch.setitem(orchestrate._RATE_STATE, "aborted", 0)
    monkeypatch.setitem(orchestrate._RATE_STATE, "section_blocked", 0)
    monkeypatch.setitem(orchestrate._RUN_STATS, "sweep_exhausted", False)
    monkeypatch.setitem(orchestrate._RUN_STATS, "sweep_gets", 0)
    monkeypatch.setattr(publish_ice, "STAGE", tmp_path / "_stage")
    monkeypatch.setattr(publish_ice, "OUT", tmp_path / "data" / "ice")
    monkeypatch.setattr(publish_ice, "_record_telemetry", lambda *_a, **_k: None)

    clock = FakeClock()
    requested: list[str] = []
    served: dict[str, str] = {}

    def fake_get(url, *, source=None, _retry=False):
        requested.append(url)
        clock.t += orchestrate._throttle_for(url)
        return Resp(200, served[url]) if url in served else Resp(404)

    monkeypatch.setattr(orchestrate, "_http_get", fake_get)

    def write_hits(pairs):
        (tmp_path / "hits.json").write_text(json.dumps(
            {"hits": [{"date": d, "hhmmss": t} for d, t in pairs]}))

    return {"tmp": tmp_path, "clock": clock, "requested": requested, "served": served,
            "write_hits": write_hits}


def _freeze(monkeypatch, when: datetime):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return when if tz is None else when.astimezone(tz)

    monkeypatch.setattr(orchestrate, "datetime", Frozen)
    monkeypatch.setattr(publish_ice, "datetime", Frozen)


def _stock_gets(requested, iso):
    return [u for u in requested if f"Stock_Report_RC_{iso.replace('-', '')}_" in u]


# ── the root cause, as a positive control ────────────────────────────────────

def test_root_cause_an_interior_day_gets_tier1_only_and_tier1_misses(ice):
    """What run() did for 12-01: sweep=False, so tier 1 alone, which misses a
    second outside the hit log's top-K. The same file IS found by the sweep."""
    ice["write_hits"](HITS_AROUND_1201)
    ice["served"][_stock_url("2026-12-01", "105200")] = CSV
    assert orchestrate.pull_stock_report(D("2026-12-01"), sweep=False) == (None, None)
    url, parsed = orchestrate.pull_stock_report(D("2026-12-01"), sweep=True)
    assert url == _stock_url("2026-12-01", "105200")
    assert parsed["cut_off_date"] == "2026-11-30"


# ── which days are gaps ──────────────────────────────────────────────────────

def test_gaps_are_window_days_without_a_second_newest_first(ice):
    ice["write_hits"](HITS_AROUND_1201)
    window = [D("2026-11-27"), D("2026-11-30"), D("2026-12-01"), D("2026-12-02"),
              D("2026-12-03"), D("2026-12-04")]
    assert publish_ice.gap_days(orchestrate, window) == [D("2026-12-04"), D("2026-12-01")]


def test_a_filed_no_release_day_is_not_a_gap(ice):
    ice["write_hits"](HITS_AROUND_1201)
    (ice["tmp"] / "no_release_days.json").write_text(json.dumps(
        {"note": "x", "days": [{"date": "2026-12-01", "reason": "closed"}]}))
    window = [D("2026-11-30"), D("2026-12-01"), D("2026-12-02")]
    assert publish_ice.gap_days(orchestrate, window) == []


def test_an_unreadable_no_release_file_is_warned_and_ignored(ice, capsys):
    (ice["tmp"] / "no_release_days.json").write_text("{not json")
    assert publish_ice.no_release_dates(orchestrate) == set()
    assert "::warning::[gaps] no_release_days.json unreadable" in capsys.readouterr().out


# ── end to end through the real run(): the 12-01 shape ───────────────────────

def test_the_robusta_pass_recovers_an_interior_day_no_run_ever_anchored_on(ice, monkeypatch):
    _freeze(monkeypatch, datetime(2026, 12, 4, 12, 0, tzinfo=UTC))     # anchor 12-03
    ice["write_hits"](HITS_AROUND_1201)
    for iso, hhmmss in HITS_AROUND_1201 + [("2026-12-01", "105200")]:
        ice["served"][_stock_url(iso, hhmmss)] = CSV
    budget = publish_ice.Budget(publish_ice.DEFAULT_ROBUSTA_BUDGET_MIN * 60,
                                publish_ice.reserve_for(5), clock=ice["clock"])

    out = publish_ice.run_pass("robusta", 5, budget=budget)

    # Data first: on the unfixed wrapper this is the assertion that fails
    # ("4 stock-report snapshots captured (tier-2 sweep day: 2026-12-03)").
    staged = json.loads((ice["tmp"] / "_stage" / "robusta"
                         / "certified_stocks_robusta.json").read_text())
    dates = {s["date"] for s in staged["snapshots"]}
    assert "2026-12-01" in dates, sorted(dates)
    assert out["_gap_sweep"] == {"found": ["2026-12-01"]}
    hits = json.loads((ice["tmp"] / "hits.json").read_text())["hits"]
    assert {"date": "2026-12-01", "hhmmss": "105200"} in hits
    # Searched once: every 12-01 second other than the hit was asked exactly once.
    # The hit itself: the sweep, then run()'s hole recovery and its recent-days
    # loop, both tier 0 (620's stage is empty each run, as for every known day).
    asked_1201 = _stock_gets(ice["requested"], "2026-12-01")
    hit = _stock_url("2026-12-01", "105200")
    assert asked_1201.count(hit) == 3
    misses = [u for u in asked_1201 if u != hit]
    assert len(misses) == len(set(misses)) > 1000
    # Known days cost tier-0 GETs only: no tier-1 guess, no sweep.
    for iso, hhmmss in HITS_AROUND_1201:
        assert set(_stock_gets(ice["requested"], iso)) == {_stock_url(iso, hhmmss)}
    assert ice["clock"].t <= budget.total_s


def test_the_anchor_is_searched_before_an_older_gap(ice, monkeypatch, capsys):
    """Newest first: the freshest day keeps the priority it had. When the anchor
    is not in the window (a late release) and uses the whole budget, the older
    gap is not reached this run, and the status says so."""
    _freeze(monkeypatch, datetime(2026, 12, 4, 19, 0, tzinfo=UTC))     # anchor 12-04
    ice["write_hits"](HITS_AROUND_1201)
    for iso, hhmmss in HITS_AROUND_1201:
        ice["served"][_stock_url(iso, hhmmss)] = CSV
    budget = publish_ice.Budget(publish_ice.DEFAULT_ROBUSTA_BUDGET_MIN * 60,
                                publish_ice.reserve_for(5), clock=ice["clock"])

    out = publish_ice.run_pass("robusta", 5, budget=budget)

    assert out["_gap_sweep"] == {"budget_cut": ["2026-12-04"], "not_reached": ["2026-12-01"]}
    first_stock = next(u for u in ice["requested"] if "Stock_Report_RC_" in u)
    assert "_20261204_" in first_stock
    # The 12-01 tier-1 list was never asked: not reached means no request at all.
    assert _stock_gets(ice["requested"], "2026-12-01") == []
    # Known window days are still fetched although the sweep budget is spent
    # (11-27 sits before this window: 619's to hold).
    for iso, hhmmss in HITS_AROUND_1201[1:]:
        assert _stock_url(iso, hhmmss) in ice["requested"], iso
    assert "not reached: 2026-12-01" in capsys.readouterr().out


def test_a_gap_found_later_than_the_anchor_is_still_fetched_in_the_same_run(ice, monkeypatch):
    _freeze(monkeypatch, datetime(2026, 12, 4, 19, 0, tzinfo=UTC))     # anchor 12-04
    ice["write_hits"](HITS_AROUND_1201)
    for iso, hhmmss in HITS_AROUND_1201 + [("2026-12-04", "103500"), ("2026-12-01", "104000")]:
        ice["served"][_stock_url(iso, hhmmss)] = CSV
    budget = publish_ice.Budget(publish_ice.DEFAULT_ROBUSTA_BUDGET_MIN * 60,
                                publish_ice.reserve_for(5), clock=ice["clock"])

    out = publish_ice.run_pass("robusta", 5, budget=budget)

    assert out["_gap_sweep"] == {"found": ["2026-12-04", "2026-12-01"]}
    staged = json.loads((ice["tmp"] / "_stage" / "robusta"
                         / "certified_stocks_robusta.json").read_text())
    assert {"2026-12-01", "2026-12-04"} <= {s["date"] for s in staged["snapshots"]}


# ── the pieces ───────────────────────────────────────────────────────────────

def test_a_day_searched_and_missed_is_not_asked_again_inside_run():
    calls: list[tuple] = []

    def inner(d, *, sweep=True):
        calls.append((d, sweep))
        return None, None

    pull = publish_ice._after_gap_sweep(inner, {"2026-12-01": False, "2026-12-02": True})
    assert pull(D("2026-12-01"), sweep=True) == (None, None)
    pull(D("2026-12-02"), sweep=True)
    pull(D("2026-12-03"), sweep=True)
    # Nothing for the missed day; never a sweep for anything else.
    assert calls == [(D("2026-12-02"), False), (D("2026-12-03"), False)]


def test_a_known_day_is_fetched_past_the_sweep_deadline_but_not_the_hard_one(ice):
    ice["write_hits"](HITS_AROUND_1201)
    ice["served"][_stock_url("2026-11-30", "103336")] = CSV
    clock = ice["clock"]
    budget = publish_ice.Budget(100, 50, clock=clock)
    known = lambda d: orchestrate._recorded_time_for(d) is not None  # noqa: E731
    pull = publish_ice._budgeted_stock_report(orchestrate.pull_stock_report, budget, known=known)
    clock.t = 60                                                   # sweep deadline passed
    pull(D("2026-11-30"), sweep=False)
    assert ice["requested"] == [_stock_url("2026-11-30", "103336")]
    assert pull(D("2026-12-01"), sweep=False) == (None, None)       # unknown: a search
    assert pull(D("2026-11-30"), sweep=True) == (None, None)        # a sweep: a search
    clock.t = 100                                                  # hard deadline passed
    assert pull(D("2026-11-30"), sweep=False) == (None, None)
    assert len(ice["requested"]) == 1


def test_the_number_of_days_searched_is_capped(ice):
    gaps = [D("2026-12-04"), D("2026-12-03"), D("2026-12-02"), D("2026-12-01"),
            D("2026-11-30"), D("2026-11-27")]
    asked: list[date] = []

    def pull(d, *, sweep=True):
        asked.append(d)
        orchestrate._RUN_STATS["sweep_exhausted"] = True
        return None, None

    searched: dict[str, bool] = {}
    out = publish_ice.sweep_gaps(orchestrate, pull, gaps, searched, anchor=gaps[0],
                                 budget=None, max_days=4)
    assert asked == gaps[:4]
    assert out == {"late_release": [d.isoformat() for d in gaps[:4]],
                   "not_reached": ["2026-11-30", "2026-11-27"]}
    assert searched == {d.isoformat(): False for d in gaps[:4]}


def test_an_interior_late_release_warns_and_does_not_speak_for_the_anchor(ice, capsys):
    """sweep_exhausted is one run-wide flag that run() reads for its anchor. An
    older gap swept to exhaustion must not make run() announce the anchor."""
    def pull(d, *, sweep=True):
        orchestrate._RUN_STATS["sweep_exhausted"] = True
        return None, None

    publish_ice.sweep_gaps(orchestrate, pull, [D("2026-12-01")], {}, anchor=D("2026-12-03"),
                           budget=None, max_days=4)
    assert orchestrate._RUN_STATS["sweep_exhausted"] is False
    assert "::warning::[gaps] robusta 2026-12-01: swept the whole window" in capsys.readouterr().out


def test_a_refusal_stops_the_gap_sweep(ice):
    asked: list[date] = []

    def pull(d, *, sweep=True):
        asked.append(d)
        orchestrate._RATE_STATE["section_blocked"] = 1
        return None, None

    out = publish_ice.sweep_gaps(orchestrate, pull, [D("2026-12-02"), D("2026-12-01")], {},
                                 anchor=None, budget=None, max_days=4)
    assert asked == [D("2026-12-02")]
    assert out == {"refused": ["2026-12-02"], "not_reached": ["2026-12-01"]}


def test_the_gap_sweep_is_recorded_in_the_robusta_status(ice, monkeypatch):
    stage = ice["tmp"] / "_stage" / "robusta"
    today = datetime.now(UTC).date().isoformat()
    catalog = ice["tmp"] / "catalog.json"
    catalog.write_text('{"catalog_version": 1, "generated_at": "x", "datasets": []}')
    monkeypatch.setattr(publish_ice, "CATALOG", catalog)

    def fake_run_pass(which, days, *, budget=None):
        stage.mkdir(parents=True, exist_ok=True)
        (stage / "certified_stocks_robusta.json").write_text(json.dumps(
            {"snapshots": [{"date": today, "by_port_lots": {"ANR": 1}}]}))
        return {"_budget": budget.summary(),
                "_gap_sweep": {"found": ["2026-12-01"], "no_release": ["2026-12-25"]}}

    monkeypatch.setattr(publish_ice, "run_pass", fake_run_pass)
    assert publish_ice.fetch_and_publish(("robusta",), 3, "2026-01-01") == 0
    status = json.loads((ice["tmp"] / "data" / "ice"
                         / "certified_stocks_robusta_latest.status.json").read_text())
    assert status["gap_sweep"] == {"found": ["2026-12-01"], "no_release": ["2026-12-25"]}
    assert "budget" in status
