"""What 620 is allowed to publish.

620 is public and a publish cannot be undone, so these tests are about refusal:
the allow-list drops what it does not name, the window trim removes accumulated
history, and the snapshot rail refuses outright rather than writing something
too large. Each has a corresponding real-world near-miss recorded in the
comments — none of these are hypothetical.
"""
from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "fetch"))

from allowlist import ICE_ARABICA, ICE_ROBUSTA, prune  # noqa: E402

sys.path.insert(0, str(ROOT))
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("publish_ice", ROOT / "fetch" / "publish_ice.py")
publish_ice = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(publish_ice)


# ── the allow-list drops what it does not name ───────────────────────────────

def test_the_engine_ratchet_is_dropped():
    kept, dropped = prune({"as_of": "2026-09-04", "port_peaks": {"LON": 1}}, ICE_ARABICA)
    assert "port_peaks" not in kept
    assert "port_peaks" in dropped


def test_cohort_derivations_are_dropped_but_raw_monthly_reports_survive():
    doc = {"monthly": {
        "iss_recv_monthly": [{"month": "2026-08"}],   # ICE publishes this
        "age_allowance": [{"month_end": "2026-08-31"}],  # and this
        "implied_outflow": [{"month_end": "2026-08-31"}],  # cohort_outflow.py
        "current_by_origin": {"BR": 1},                    # cohort DNA
    }}
    kept, dropped = prune(doc, ICE_ROBUSTA)
    assert sorted(kept["monthly"]) == ["age_allowance", "iss_recv_monthly"]
    assert "monthly.implied_outflow" in dropped
    assert "monthly.current_by_origin" in dropped


def test_accumulated_port_history_is_dropped():
    kept, dropped = prune({"port_origin_history": {"LON": [1, 2, 3]}}, ICE_ROBUSTA)
    assert "port_origin_history" not in kept
    assert "port_origin_history" in dropped


def test_an_unanticipated_field_cannot_leak():
    """The reason this is an allow-list and not a deny-list: a field nobody
    thought about must be dropped, not published."""
    doc = {"snapshots": [{"date": "2026-09-04", "total_bags": 10,
                          "some_new_engine_score": 0.91}]}
    kept, dropped = prune(doc, ICE_ARABICA)
    assert "some_new_engine_score" not in kept["snapshots"][0]
    assert kept["snapshots"][0]["total_bags"] == 10
    assert any("some_new_engine_score" in d for d in dropped)


@pytest.mark.parametrize("field", ["failed_by_origin", "passed_by_origin",
                                   "graded_today_by_port_origin", "by_group"])
def test_raw_report_detail_survives(field):
    """Over-strict is a bug too: these are ICE's own report fields and the
    frontend reads them."""
    kept, _ = prune({"snapshots": [{"date": "d", field: {"BR": 1}}]}, ICE_ARABICA)
    assert field in kept["snapshots"][0]


# ── the window trim removes accumulated history ──────────────────────────────

def test_records_older_than_the_window_are_trimmed():
    """A three-snapshot robusta run was measured carrying 152 tender records
    reaching back fifteen months, because the parser accumulates them."""
    doc = {"recent_activity": {"tenders": [
        {"date": "2025-06-25", "lots": 1},
        {"date": "2026-09-05", "lots": 2},
        {"date": "2026-09-07", "lots": 3},
    ]}}
    kept, removed = publish_ice.trim_to_window(doc, "2026-08-26")
    assert [t["date"] for t in kept["recent_activity"]["tenders"]] == ["2026-09-05", "2026-09-07"]
    assert removed["recent_activity.tenders"] == 1


def test_a_record_with_no_date_is_kept():
    """Guessing that an undated record is old would silently drop live data."""
    doc = {"recent_activity": {"tenders": [{"lots": 1}]}}
    kept, removed = publish_ice.trim_to_window(doc, "2026-08-26")
    assert kept["recent_activity"]["tenders"] == [{"lots": 1}]
    assert not removed


def test_month_end_records_are_recognised_as_dated():
    doc = {"monthly": {"age_allowance": [{"month_end": "2024-01-31"},
                                         {"month_end": "2026-09-01"}]}}
    kept, removed = publish_ice.trim_to_window(doc, "2026-08-26")
    assert len(kept["monthly"]["age_allowance"]) == 1
    assert removed["monthly.age_allowance"] == 1


# ── a monthly report's header date must agree with its file date ─────────────
# Robusta_Coffee_Age_Allowance_20261130.xlsx (created 2026-12-02) carries
# 2026-12-30 in its header date cell, on both sheets. Published as is, 619's
# sync refused every robusta window from 2026-12-03 on.

def _age_allowance(month_end: str, header: str) -> dict:
    return {"month_end": month_end, "report_date": header,
            "valid": {"report_date": header, "buckets": []},
            "transition": {"report_date": header, "buckets": []}}


def test_a_header_date_a_month_past_its_file_date_is_replaced_by_the_file_date():
    doc = {"monthly": {"age_allowance": [_age_allowance("2026-11-30", "2026-12-30")]}}
    kept, corrected = publish_ice.reconcile_report_dates(doc)
    record = kept["monthly"]["age_allowance"][0]
    assert record["report_date"] == "2026-11-30"
    assert record["valid"]["report_date"] == "2026-11-30"
    assert record["transition"]["report_date"] == "2026-11-30"
    assert corrected == [{"path": "monthly.age_allowance", "month_end": "2026-11-30",
                          "header_report_date": "2026-12-30",
                          "published_report_date": "2026-11-30"}]


@pytest.mark.parametrize("month_end, header", [
    ("2026-10-30", "2026-10-31"),   # file on the last business day, header on the calendar month-end
    ("2026-09-30", "2026-09-30"),
    ("2026-06-01", "2026-05-29"),   # weekend month-end: Monday file, Friday header
])
def test_a_header_date_close_to_its_file_date_is_kept(month_end, header):
    doc = {"monthly": {"age_allowance": [_age_allowance(month_end, header)]}}
    kept, corrected = publish_ice.reconcile_report_dates(doc)
    assert kept["monthly"]["age_allowance"][0]["report_date"] == header
    assert kept["monthly"]["age_allowance"][0]["valid"]["report_date"] == header
    assert corrected == []


def test_a_corrected_report_publishes_inside_its_window_and_says_so(tmp_path, monkeypatch):
    """End to end through publish(): the 2026-12-04 robusta window, as fetched.

    Every dated record must sit inside [trimmed_before, window.end] — the bound
    619's sync applies — and the substitution is recorded, not silent. The
    second record is why the correction runs before the trim: a header date
    pushed a month forward would otherwise keep a pre-window month alive."""
    stage = tmp_path / "_stage"
    out = tmp_path / "data" / "ice"
    stage.mkdir(parents=True)
    out.mkdir(parents=True)
    monkeypatch.setattr(publish_ice, "STAGE", stage)
    monkeypatch.setattr(publish_ice, "OUT", out)
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{"catalog_version": 1, "generated_at": "x", "datasets": []}')
    monkeypatch.setattr(publish_ice, "CATALOG", catalog)

    window = {"snapshots": [{"date": "2026-12-02"}, {"date": "2026-12-03"}],
              "monthly": {"age_allowance": [_age_allowance("2026-10-30", "2026-11-30"),
                                            _age_allowance("2026-11-30", "2026-12-30")]}}
    (stage / "certified_stocks_robusta.json").write_text(json.dumps(window))

    publish_ice.publish("2026-11-21", markets=("certified_stocks_robusta",))

    payload = json.loads((out / "certified_stocks_robusta_latest.json").read_text())
    status = json.loads((out / "certified_stocks_robusta_latest.status.json").read_text())
    published = payload["monthly"]["age_allowance"]
    assert [r["month_end"] for r in published] == ["2026-11-30"]
    assert published[0]["report_date"] == "2026-11-30"
    assert status["trimmed_records"] == {"monthly.age_allowance": 1}
    assert [c["header_report_date"] for c in status["report_date_corrections"]] == [
        "2026-11-30", "2026-12-30"]
    start, end = status["trimmed_before"], status["window"]["end"]
    assert all(start <= r["report_date"] <= end for r in published)


def test_a_status_without_corrections_carries_no_corrections_key(tmp_path, monkeypatch):
    stage = tmp_path / "_stage"
    out = tmp_path / "data" / "ice"
    stage.mkdir(parents=True)
    out.mkdir(parents=True)
    monkeypatch.setattr(publish_ice, "STAGE", stage)
    monkeypatch.setattr(publish_ice, "OUT", out)
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{"catalog_version": 1, "generated_at": "x", "datasets": []}')
    monkeypatch.setattr(publish_ice, "CATALOG", catalog)

    window = {"snapshots": [{"date": "2026-11-02"}],
              "monthly": {"age_allowance": [_age_allowance("2026-10-30", "2026-10-31")]}}
    (stage / "certified_stocks_robusta.json").write_text(json.dumps(window))

    publish_ice.publish("2026-10-20", markets=("certified_stocks_robusta",))

    status = json.loads((out / "certified_stocks_robusta_latest.status.json").read_text())
    assert "report_date_corrections" not in status


# ── the rail refuses rather than publishing history ──────────────────────────

def test_publishing_a_history_sized_payload_is_refused(tmp_path, monkeypatch):
    """619's real arabica file has 322 snapshots. If a misconfiguration ever
    staged one, 620 must refuse: a public repository cannot un-publish."""
    stage = tmp_path / "_stage"
    out = tmp_path / "data" / "ice"
    stage.mkdir(parents=True)
    out.mkdir(parents=True)
    monkeypatch.setattr(publish_ice, "STAGE", stage)
    monkeypatch.setattr(publish_ice, "OUT", out)
    # The real catalogue lives in the repository. A test that publishes must not
    # write to it — an earlier version of this file did, and committed a
    # catalogue entry for a payload that only ever existed in a tmpdir.
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{"catalog_version": 1, "generated_at": "x", "datasets": []}')
    monkeypatch.setattr(publish_ice, "CATALOG", catalog)

    history = {"as_of": "2026-09-04", "snapshots": [
        {"date": f"2026-0{1 + i // 28}-{1 + i % 28:02d}", "total_bags": i} for i in range(100)]}
    (stage / "certified_stocks_arabica.json").write_text(json.dumps(history))
    (stage / "certified_stocks_robusta.json").write_text(json.dumps({"snapshots": []}))

    failures = publish_ice.publish("2020-01-01")

    assert failures >= 1
    assert not (out / "certified_stocks_arabica_latest.json").exists(), \
        "a history-sized payload must not be written"
    status = json.loads((out / "certified_stocks_arabica_latest.status.json").read_text())
    assert status["ok"] is False
    assert "rail" in status["error"]


def test_a_normal_window_publishes(tmp_path, monkeypatch):
    stage = tmp_path / "_stage"
    out = tmp_path / "data" / "ice"
    stage.mkdir(parents=True)
    out.mkdir(parents=True)
    monkeypatch.setattr(publish_ice, "STAGE", stage)
    monkeypatch.setattr(publish_ice, "OUT", out)
    # The real catalogue lives in the repository. A test that publishes must not
    # write to it — an earlier version of this file did, and committed a
    # catalogue entry for a payload that only ever existed in a tmpdir.
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{"catalog_version": 1, "generated_at": "x", "datasets": []}')
    monkeypatch.setattr(publish_ice, "CATALOG", catalog)

    window = {"as_of": "2026-09-04", "port_peaks": {"NY": 5}, "snapshots": [
        {"date": "2026-09-02", "total_bags": 1},
        {"date": "2026-09-03", "total_bags": 2},
        {"date": "2026-09-04", "total_bags": 3}]}
    (stage / "certified_stocks_arabica.json").write_text(json.dumps(window))
    (stage / "certified_stocks_robusta.json").write_text(json.dumps({"snapshots": []}))

    publish_ice.publish("2026-08-26")

    payload = json.loads((out / "certified_stocks_arabica_latest.json").read_text())
    status = json.loads((out / "certified_stocks_arabica_latest.status.json").read_text())
    assert len(payload["snapshots"]) == 3
    assert "port_peaks" not in payload
    assert status["ok"] is True
    assert status["window"] == {"start": "2026-09-02", "end": "2026-09-04"}
    assert "port_peaks" in status["dropped_fields"]


def test_an_empty_fetch_does_not_overwrite_a_good_payload(tmp_path, monkeypatch):
    """A failed fetch must not replace a good window with an empty one."""
    stage = tmp_path / "_stage"
    out = tmp_path / "data" / "ice"
    stage.mkdir(parents=True)
    out.mkdir(parents=True)
    monkeypatch.setattr(publish_ice, "STAGE", stage)
    monkeypatch.setattr(publish_ice, "OUT", out)
    # The real catalogue lives in the repository. A test that publishes must not
    # write to it — an earlier version of this file did, and committed a
    # catalogue entry for a payload that only ever existed in a tmpdir.
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{"catalog_version": 1, "generated_at": "x", "datasets": []}')
    monkeypatch.setattr(publish_ice, "CATALOG", catalog)

    good = {"snapshots": [{"date": "2026-09-04", "total_bags": 3}]}
    (out / "certified_stocks_arabica_latest.json").write_text(json.dumps(good))
    (stage / "certified_stocks_arabica.json").write_text(json.dumps({"snapshots": []}))
    (stage / "certified_stocks_robusta.json").write_text(json.dumps({"snapshots": []}))

    failures = publish_ice.publish("2026-08-26")

    assert failures == 2
    assert json.loads((out / "certified_stocks_arabica_latest.json").read_text()) == good


# ── the payload-window invariant ─────────────────────────────────────────────
# scripts/check_payload_window.py is the independent re-check of the trim above.
# These pin it against the two ways it can be defeated.

import subprocess  # noqa: E402


def _write_payload(out: Path, market: str, payload: dict, declared: str) -> None:
    import hashlib
    body = json.dumps(payload, indent=1, sort_keys=True) + "\n"
    (out / f"{market}_latest.json").write_text(body)
    (out / f"{market}_latest.status.json").write_text(json.dumps({
        "dataset": f"ice.{market}", "ok": True, "fetched_at": "2026-09-08T06:00:00Z",
        "sha256": hashlib.sha256(body.encode()).hexdigest(), "bytes": len(body.encode()),
        "snapshots": len(payload.get("snapshots") or []), "trimmed_before": declared,
    }, indent=2) + "\n")


def _run_window_check(data_root: Path) -> subprocess.CompletedProcess:
    import os
    env = dict(os.environ, PYTHONPATH=str(ROOT / "fetch"))
    script = ROOT / "scripts" / "check_payload_window.py"
    patched = script.read_text().replace(
        'DATA = ROOT / "data"', f'DATA = Path({str(data_root)!r})')
    runner = data_root / "_check.py"
    runner.write_text(patched)
    return subprocess.run([sys.executable, str(runner)], capture_output=True, text=True, env=env)


def test_history_hidden_in_a_nested_array_fails_the_window_check(tmp_path):
    """The exact regression: a three-day payload whose nested report arrays
    still carry fifteen months of accumulated records."""
    out = tmp_path / "ice"
    out.mkdir(parents=True)
    _write_payload(out, "certified_stocks_robusta", {
        "snapshots": [{"date": "2026-09-07", "total_lots_certified": 1}],
        "recent_activity": {"tenders": [
            {"date": "2025-06-25", "lots": 1},      # fifteen months old
            {"date": "2026-09-07", "lots": 2},
        ]},
    }, declared="2026-08-26")

    result = _run_window_check(tmp_path)
    assert result.returncode == 1
    assert "recent_activity.tenders" in result.stderr
    assert "2025-06-25" in result.stderr


def test_a_new_nested_section_is_covered_without_being_listed(tmp_path):
    """The check walks every array rather than a list of known sections, so a
    report family added upstream is covered the day it appears."""
    out = tmp_path / "ice"
    out.mkdir(parents=True)
    _write_payload(out, "certified_stocks_robusta", {
        "snapshots": [{"date": "2026-09-07"}],
        "some_new_report_family": [{"report_date": "2024-01-01", "value": 1}],
    }, declared="2026-08-26")

    result = _run_window_check(tmp_path)
    assert result.returncode == 1
    assert "some_new_report_family" in result.stderr


def test_a_declared_window_wider_than_any_real_run_fails(tmp_path):
    """Otherwise a bug that declared a five-year cutoff would make the
    in-window assertion vacuous."""
    out = tmp_path / "ice"
    out.mkdir(parents=True)
    _write_payload(out, "certified_stocks_arabica",
                   {"snapshots": [{"date": "2026-09-07"}]}, declared="2020-01-01")

    result = _run_window_check(tmp_path)
    assert result.returncode == 1
    assert "widest permitted acquisition window" in result.stderr


def test_a_payload_without_a_status_sidecar_fails(tmp_path):
    out = tmp_path / "ice"
    out.mkdir(parents=True)
    (out / "certified_stocks_arabica_latest.json").write_text('{"snapshots": []}')

    result = _run_window_check(tmp_path)
    assert result.returncode == 1
    assert "no .status.json" in result.stderr


def test_a_clean_window_passes(tmp_path):
    # Record dates are relative to today, like the declared window: hard-coded
    # 2026-09 dates fell outside a today-13 window once the calendar moved on.
    out = tmp_path / "ice"
    out.mkdir(parents=True)
    _write_payload(out, "certified_stocks_arabica", {
        "snapshots": [{"date": (date.today() - timedelta(days=1)).isoformat()}],
        "recent_activity": {"tenders": [{"date": (date.today() - timedelta(days=2)).isoformat()}]},
    }, declared=(date.today() - timedelta(days=13)).isoformat())

    result = _run_window_check(tmp_path)
    assert result.returncode == 0, result.stderr


# ── run telemetry ────────────────────────────────────────────────────────────

def test_the_run_stats_file_is_written_and_the_rate_line_printed(tmp_path, monkeypatch, capsys):
    """620 imports orchestrate.run() as a library, and orchestrate records its
    telemetry from __main__ only — so nothing wrote ice_run_stats.json here and
    the workflow's artifact step reported "No files were found" (run
    34219640496). _record_telemetry closes that, from the wrapper, so
    orchestrate.py stays byte-identical to 619's.
    """
    from scraper.sources.ice_certified_stocks import orchestrate

    monkeypatch.setattr(orchestrate, "RUN_STATS_PATH", tmp_path / "ice_run_stats.json")
    monkeypatch.setitem(orchestrate._RUN_STATS, "http_403", 0)
    monkeypatch.setitem(orchestrate._RUN_STATS, "ok_200", 12)
    monkeypatch.setitem(orchestrate._RUN_STATS, "http_404", 261)

    publish_ice._record_telemetry(orchestrate, {"_sweep_day": None})

    runs = json.loads((tmp_path / "ice_run_stats.json").read_text())["runs"]
    assert runs and runs[-1]["outcome"] == "completed"

    rate = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("RATE:")]
    assert rate, "the RATE line is what makes a run's 403/404/200 readable from the log"
    assert "0 x 403" in rate[-1] and "261 x 404" in rate[-1] and "12 x 200" in rate[-1]


def test_telemetry_never_costs_the_run_its_data(tmp_path, monkeypatch, capsys):
    """It runs after a successful fetch. It must not be what loses it."""
    from scraper.sources.ice_certified_stocks import orchestrate

    def boom(*a, **k):
        raise OSError("read-only file system")

    monkeypatch.setattr(orchestrate, "_record_run_stats", boom)
    publish_ice._record_telemetry(orchestrate, {})          # must not raise

    assert "not recorded" in capsys.readouterr().out


# ── raw coverage: a snapshot's derived fields must have their source records ──
#
# _robusta_snapshot derives lots_sold_today and lots_bought_today from
# iss_recv_daily, lots_graded_today from gradings and tenders_today from tenders.
# A snapshot published without those records carries four zeros that nothing can
# tell apart from real ones — and 619's reconcile, which repairs exactly this,
# has nothing to repair against.
#
# It happened on 2026-09-09. The stock report reaches further back than the
# per-day sources did (5 recent days plus up to RECOVER_MAX recovered holes,
# against the window's unfetched days plus the anchor), and 620 holds no local
# history, so every hit-log date looked like a hole. The payload carried
# snapshots for 2026-08-27 and 2026-08-28 reading 0/0/0 and 0/0 where 619 held
# 3000/3000/3000 and 913/913. orchestrate.py now fetches the per-day sources for
# every day it took a stock report for; this asserts the published result.

DERIVED_FROM = {
    "lots_sold_today": "iss_recv_daily",
    "lots_bought_today": "iss_recv_daily",
    "lots_graded_today": "gradings",
    "tenders_today": "tenders",
}


def _uncovered(payload: dict) -> list[tuple[str, str]]:
    """(date, family) pairs where a snapshot derives a field from a raw record
    the payload does not carry for that date."""
    activity = payload.get("recent_activity") or {}
    have = {family: {r.get("date") for r in (activity.get(family) or [])
                     if isinstance(r, dict)}
            for family in set(DERIVED_FROM.values())}
    fetched = set(payload.get("daily_fetched") or [])

    missing = []
    for snapshot in payload.get("snapshots") or []:
        day = snapshot.get("date")
        for field, family in DERIVED_FROM.items():
            if field not in snapshot:
                continue
            # A day whose sources were requested and returned nothing is a real
            # absence; a day never requested is the bug.
            if day not in have[family] and day not in fetched:
                missing.append((day, family))
    return sorted(set(missing))


def test_a_payload_with_full_raw_coverage_passes():
    payload = {
        "daily_fetched": ["2026-09-08"],
        "snapshots": [{"date": "2026-09-08", "lots_sold_today": 12,
                       "lots_bought_today": 12, "lots_graded_today": 48,
                       "tenders_today": 0}],
        "recent_activity": {
            "iss_recv_daily": [{"date": "2026-09-08"}],
            "gradings": [{"date": "2026-09-08"}],
            "tenders": [{"date": "2026-09-08"}],
        },
    }
    assert _uncovered(payload) == []


def test_a_requested_day_that_published_nothing_is_not_a_breach():
    """ICE genuinely publishes no tender file on a quiet day. The ledger says the
    day was asked for, so the zero is an observation, not a gap."""
    payload = {
        "daily_fetched": ["2026-09-08"],
        "snapshots": [{"date": "2026-09-08", "tenders_today": 0}],
        "recent_activity": {"tenders": []},
    }
    assert _uncovered(payload) == []


def test_the_2026_09_09_payload_shape_is_caught():
    """The real defect, as data: snapshots for two recovered holes, per-day
    sources fetched for the window only."""
    payload = {
        "daily_fetched": ["2026-09-04", "2026-09-07", "2026-09-08"],
        "snapshots": [
            {"date": "2026-08-27", "lots_sold_today": 0, "lots_bought_today": 0,
             "tenders_today": 0},
            {"date": "2026-08-28", "lots_sold_today": 0, "lots_bought_today": 0},
            {"date": "2026-09-08", "lots_sold_today": 12, "lots_bought_today": 12},
        ],
        "recent_activity": {
            "iss_recv_daily": [{"date": "2026-09-08"}],
            "tenders": [{"date": "2026-09-08"}],
        },
    }
    assert _uncovered(payload) == [
        ("2026-08-27", "iss_recv_daily"), ("2026-08-27", "tenders"),
        ("2026-08-28", "iss_recv_daily"),
    ]


def test_the_published_robusta_payload_has_full_raw_coverage():
    """Against the real committed payload — the guard that would have caught the
    2026-09-09 gap before 619's shadow comparison did.

    Held back until a fetch had run with the corrected day selection: the payload
    this replaces carried six breaches, so asserting it earlier would have shipped
    a red test. Run 34333234815 (published 09:36:03Z) is the first with full
    coverage, and from that run 619 no longer fetches ICE itself — so this is now
    the last check between an uncovered payload and derived zeros stored as
    observations in 619's history.
    """
    path = ROOT / "data" / "ice" / "certified_stocks_robusta_latest.json"
    if not path.is_file():
        pytest.skip("no published robusta payload in the tree")
    breaches = _uncovered(json.loads(path.read_text()))
    assert breaches == [], (
        f"{len(breaches)} snapshot/day pair(s) derive a field from a raw record "
        f"the payload does not carry: {breaches}")


def test_the_published_arabica_payload_has_full_raw_coverage():
    """Arabica derives none of these fields, so this is a no-op today. It is here
    so that a future arabica snapshot gaining one is covered by construction
    rather than by remembering to add a test."""
    path = ROOT / "data" / "ice" / "certified_stocks_arabica_latest.json"
    if not path.is_file():
        pytest.skip("no published arabica payload in the tree")
    assert _uncovered(json.loads(path.read_text())) == []
