"""The tier-2 sweep resumes across runs, and a missing day does not sink a payload.

Two failures from December 2026, both 620-only (orchestrate.py stays
byte-identical with 619, so the fixes and these tests live in the wrapper):

  * Resume. Run 48053258040 (2026-12-08) walked 2026-12-07 to 10:56:55 inside
    its budget and stopped. Its resume point was written to a git-ignored file
    on a hosted runner, so the next run started again at 10:29:50 and the 184
    seconds left were never asked. publish_ice.py now keeps a committed,
    per-date cursor.
  * Commit gate. The same run fetched 2026-12-07's gradings and grading
    overview while the window ended 2026-12-04 (12-07's stock report not found),
    and the whole robusta payload was refused. Those records are now held back.

No test sends a request: ICE is faked, and every file is in a tmpdir.
"""
from __future__ import annotations

import importlib.util
import json
import re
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

_spec_gate = importlib.util.spec_from_file_location(
    "check_payload_window", ROOT / "scripts" / "check_payload_window.py")
check_payload_window = importlib.util.module_from_spec(_spec_gate)
_spec_gate.loader.exec_module(check_payload_window)

from scraper.sources.ice_certified_stocks import orchestrate  # noqa: E402

D = date.fromisoformat
CSV = ('"Commodity","CutOffDate","PortId","LotsWithValCert","LotsNonTend","LotsSuspended"\n'
       '"RC","04-Dec-2026","ANT","4948","16","19"\n'
       '"GrandTotal","","","4948","16","19"\n')
TOP = "102950"          # first second of the sweep window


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


def _second(url: str) -> str:
    return url.rsplit("_", 1)[-1].split(".")[0]


@pytest.fixture
def ice(tmp_path, monkeypatch):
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
    (tmp_path / "hits.json").write_text(json.dumps({"hits": []}))
    # No tier-1 guesses: every stock-report GET below is tier 0 or the sweep, so
    # "the first GET" is the sweep's first second.
    monkeypatch.setattr(orchestrate, "_stock_report_tier1_times", lambda: ())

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
            "write_hits": write_hits, "store": tmp_path / publish_ice.SWEEP_CURSOR_NAME}


def _freeze(monkeypatch, when: datetime):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return when if tz is None else when.astimezone(tz)

    monkeypatch.setattr(orchestrate, "datetime", Frozen)
    monkeypatch.setattr(publish_ice, "datetime", Frozen)


def _write_store(ice, sweeps: dict) -> None:
    ice["store"].write_text(json.dumps({"sweeps": sweeps}))


def _store(ice) -> dict:
    return json.loads(ice["store"].read_text())["sweeps"]


def _gets(requested, iso):
    return [u for u in requested if f"Stock_Report_RC_{iso.replace('-', '')}_" in u]


def _pull():
    return publish_ice._resuming(orchestrate.pull_stock_report, orchestrate)


AFTER = "2026-12-08T13:44:37+00:00"     # run 48053258040's budget stop, in UTC


# ── resume ───────────────────────────────────────────────────────────────────

def test_positive_control_without_a_cursor_the_sweep_starts_at_the_top(ice):
    """The harness reaches the real sweep: no cursor, first GET is 10:29:50."""
    ice["served"][_stock_url("2026-12-07", "105800")] = CSV
    url, _ = _pull()(D("2026-12-07"), sweep=True)
    assert url == _stock_url("2026-12-07", "105800")
    asked = _gets(ice["requested"], "2026-12-07")
    assert _second(asked[0]) == TOP
    assert len(asked) > 1500


def test_a_resumed_sweep_continues_after_the_saved_second(ice):
    _write_store(ice, {"2026-12-07": {"last_tried": "105655", "at": AFTER}})
    ice["served"][_stock_url("2026-12-07", "105800")] = CSV
    url, parsed = _pull()(D("2026-12-07"), sweep=True)
    assert url == _stock_url("2026-12-07", "105800")
    assert parsed is not None
    asked = [_second(u) for u in _gets(ice["requested"], "2026-12-07")]
    assert asked[0] == "105656"
    assert all(s > "105655" for s in asked)
    assert len(asked) == 65                 # 10:56:56 .. 10:58:00 inclusive
    assert orchestrate._RUN_STATS["resumed_from"] == "105655"


def test_a_found_date_clears_its_own_cursor_and_no_other(ice):
    _write_store(ice, {"2026-12-07": {"last_tried": "105655", "at": AFTER},
                       "2026-12-04": {"last_tried": "104000", "at": AFTER}})
    ice["served"][_stock_url("2026-12-07", "105800")] = CSV
    _pull()(D("2026-12-07"), sweep=True)
    assert _store(ice) == {"2026-12-04": {"last_tried": "104000", "at": AFTER}}


def test_a_budget_stop_records_where_the_walk_got_to(ice, monkeypatch):
    _freeze(monkeypatch, datetime(2026, 12, 8, 11, 48, tzinfo=UTC))
    budget = publish_ice.Budget(100 * 4.0 + 0.5, 0, clock=ice["clock"])
    monkeypatch.setattr(orchestrate, "_stock_report_sweep_times", publish_ice._budgeted_sweep_times(
        orchestrate._stock_report_sweep_times, budget))
    pull = publish_ice._budgeted_stock_report(_pull(), budget)

    assert pull(D("2026-12-07"), sweep=True) == (None, None)
    last = _second(_gets(ice["requested"], "2026-12-07")[-1])
    assert _store(ice) == {"2026-12-07": {"last_tried": last,
                                          "at": "2026-12-08T11:48:00+00:00"}}
    # ...and the next call picks up exactly there.
    ice["requested"].clear()
    budget.sweep_deadline = budget.hard_deadline = float("inf")
    pull(D("2026-12-07"), sweep=True)
    assert _second(_gets(ice["requested"], "2026-12-07")[0]) > last


def test_the_resume_survives_across_runs_end_to_end(ice, monkeypatch):
    """The December case through run_pass, twice. Run 1 (12-08 11:48Z, anchor
    12-07) is cut by the budget; run 2 (12-09 12:37Z, anchor 12-08) finds
    12-07 because it resumes instead of re-walking from 10:29:50."""
    known = [("2026-12-03", "105504"), ("2026-12-04", "104023")]
    ice["write_hits"](known)
    for iso, t in known + [("2026-12-07", "105930")]:
        ice["served"][_stock_url(iso, t)] = CSV

    _freeze(monkeypatch, datetime(2026, 12, 8, 11, 48, tzinfo=UTC))
    budget = publish_ice.Budget(publish_ice.DEFAULT_ROBUSTA_BUDGET_MIN * 60,
                                publish_ice.reserve_for(3), clock=ice["clock"])
    out = publish_ice.run_pass("robusta", 3, budget=budget)
    assert out["_gap_sweep"] == {"budget_cut": ["2026-12-07"]}
    cut = _store(ice)["2026-12-07"]["last_tried"]
    assert "104500" < cut < "105930"

    ice["write_hits"](known + [("2026-12-08", "103715")])
    ice["served"][_stock_url("2026-12-08", "103715")] = CSV
    ice["requested"].clear()
    orchestrate._RUN_STATS["sweep_exhausted"] = False
    _freeze(monkeypatch, datetime(2026, 12, 9, 12, 37, tzinfo=UTC))
    budget = publish_ice.Budget(publish_ice.DEFAULT_ROBUSTA_BUDGET_MIN * 60,
                                publish_ice.reserve_for(3), clock=ice["clock"])
    out = publish_ice.run_pass("robusta", 3, budget=budget)

    assert out["_gap_sweep"] == {"found": ["2026-12-07"]}
    tier1 = set(orchestrate._stock_report_tier1_times())
    swept = [_second(u) for u in _gets(ice["requested"], "2026-12-07")
             if _second(u) not in tier1 and _second(u) != "105930"]
    assert swept and min(swept) > cut
    assert "2026-12-07" not in _store(ice)


# ── what is never honoured ───────────────────────────────────────────────────

def test_a_corrupt_cursor_file_is_ignored_and_warned(ice, capsys):
    ice["store"].write_text("{not json")
    ice["served"][_stock_url("2026-12-07", "103000")] = CSV
    url, _ = _pull()(D("2026-12-07"), sweep=True)
    assert url == _stock_url("2026-12-07", "103000")
    assert _second(_gets(ice["requested"], "2026-12-07")[0]) == TOP
    assert "[cursor] stock_report_sweep_cursor.json unreadable" in capsys.readouterr().out


@pytest.mark.parametrize("entry", [
    {"last_tried": "abc", "at": AFTER},
    {"last_tried": "125959", "at": AFTER},              # outside the window
    {"last_tried": "105655"},                            # no timestamp
    {"last_tried": "105655", "at": "2026-12-08T13:44:37"},   # no time zone
    "105655",                                            # not a mapping
])
def test_a_malformed_entry_is_ignored(ice, entry):
    _write_store(ice, {"2026-12-07": entry})
    ice["served"][_stock_url("2026-12-07", "103000")] = CSV
    _pull()(D("2026-12-07"), sweep=True)
    assert _second(_gets(ice["requested"], "2026-12-07")[0]) == TOP


def test_a_cursor_written_before_the_window_closed_is_stale(ice, capsys):
    """10:59:59 US Eastern on 12-07 is 15:59:59 UTC; plus the hour, 16:59:59.
    A walk at 14:00 UTC may have asked before the file existed, so its 404s
    rule nothing out — the day would be lost if they were trusted."""
    _write_store(ice, {"2026-12-07": {"last_tried": "105655", "at": "2026-12-07T14:00:00+00:00"}})
    ice["served"][_stock_url("2026-12-07", "103000")] = CSV
    url, _ = _pull()(D("2026-12-07"), sweep=True)
    assert url is not None
    assert _second(_gets(ice["requested"], "2026-12-07")[0]) == TOP
    assert "before the window settled" in capsys.readouterr().out


def test_the_settle_instant_follows_us_eastern_daylight_time():
    assert publish_ice.window_settled_at(orchestrate, D("2026-12-07")) == \
        datetime(2026, 12, 7, 16, 59, 59, tzinfo=UTC)          # EST, UTC-5
    assert publish_ice.window_settled_at(orchestrate, D("2026-07-07")) == \
        datetime(2026, 7, 7, 15, 59, 59, tzinfo=UTC)           # EDT, UTC-4


def test_a_cursor_for_another_date_skips_nothing(ice):
    _write_store(ice, {"2026-12-04": {"last_tried": "105655", "at": AFTER}})
    ice["served"][_stock_url("2026-12-07", "103000")] = CSV
    _pull()(D("2026-12-07"), sweep=True)
    assert _second(_gets(ice["requested"], "2026-12-07")[0]) == TOP


def test_the_committed_seed_is_well_formed_and_honoured():
    """The shipped file is live state: the fetch workflow commits it back
    after every run (8061843 moved 12-07 from the seed's 105655, measured by
    run 48053258040, to 105959). So this holds its shape and that every entry
    is honoured as written, not one value a later run is meant to replace."""
    path = (ROOT / "fetch" / "scraper" / "sources" / "ice_certified_stocks"
            / publish_ice.SWEEP_CURSOR_NAME)
    sweeps = json.loads(path.read_text())["sweeps"]
    assert isinstance(sweeps, dict)
    for day, entry in sweeps.items():
        assert set(entry) == {"at", "last_tried"}, day
        assert re.fullmatch(r"\d{6}", entry["last_tried"]), day
        datetime.fromisoformat(entry["at"])
        assert publish_ice.resume_point(
            orchestrate, sweeps, D(day)) == entry["last_tried"], day


# ── the commit gate: records past the window end are held back ──────────────

def _publish_window(tmp_path, monkeypatch) -> tuple[dict, dict]:
    stage = tmp_path / "_stage"
    out = tmp_path / "data" / "ice"
    stage.mkdir(parents=True)
    out.mkdir(parents=True)
    monkeypatch.setattr(publish_ice, "STAGE", stage)
    monkeypatch.setattr(publish_ice, "OUT", out)
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{"catalog_version": 1, "generated_at": "x", "datasets": []}')
    monkeypatch.setattr(publish_ice, "CATALOG", catalog)
    # The 2026-12-08 robusta window: snapshots to 12-04, 12-07's report missing,
    # 12-07's gradings and grading overview fetched all the same.
    window = {"snapshots": [{"date": "2026-12-03"}, {"date": "2026-12-04"}],
              "recent_activity": {
                  "gradings": [{"date": "2026-12-04", "lots": 3}, {"date": "2026-12-07", "lots": 5}],
                  "grading_overview": [{"date": "2026-12-07", "x": 1}]}}
    (stage / "certified_stocks_robusta.json").write_text(json.dumps(window))
    publish_ice.publish("2026-11-17", markets=("certified_stocks_robusta",))
    return out, window


def test_positive_control_the_gate_refuses_the_unheld_payload(tmp_path):
    payload = tmp_path / "certified_stocks_robusta_latest.json"
    status = tmp_path / "certified_stocks_robusta_latest.status.json"
    payload.write_text(json.dumps({"snapshots": [{"date": "2026-12-04"}],
                                   "recent_activity": {"gradings": [{"date": "2026-12-07"}]}}))
    status.write_text(json.dumps({"trimmed_before": "2026-11-17",
                                  "window": {"start": "2026-12-04", "end": "2026-12-04"}}))
    problems = check_payload_window.check_payload(payload, status, D("2026-12-08"))
    assert any("postdate the window end 2026-12-04" in p for p in problems)


def test_records_past_the_window_end_are_held_back_and_the_gate_passes(tmp_path, monkeypatch):
    out, _ = _publish_window(tmp_path, monkeypatch)
    payload_path = out / "certified_stocks_robusta_latest.json"
    status_path = out / "certified_stocks_robusta_latest.status.json"
    payload = json.loads(payload_path.read_text())
    status = json.loads(status_path.read_text())

    assert status["window"] == {"start": "2026-12-03", "end": "2026-12-04"}
    assert payload["recent_activity"]["gradings"] == [{"date": "2026-12-04", "lots": 3}]
    assert payload["recent_activity"]["grading_overview"] == []
    assert status["held_after_window_end"] == {"recent_activity.gradings": 1,
                                               "recent_activity.grading_overview": 1}
    assert check_payload_window.check_payload(payload_path, status_path, D("2026-12-08")) == []


def test_nothing_is_held_when_every_record_is_inside_the_window():
    doc = {"snapshots": [{"date": "2026-12-07"}],
           "recent_activity": {"gradings": [{"date": "2026-12-07"}], "tenders": [{"month": "2026-12"}]}}
    kept, held = publish_ice.hold_back_after(doc, "2026-12-07")
    assert kept == doc and held == {}
