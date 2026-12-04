"""The payload-window check refuses a record dated past the window end.

619's sync bounds every dated record by [trimmed_before, window.end] and refuses
the whole payload on a breach. This check bounded below only, so a record past
the end was published and 619 refused instead: from 2026-12-03, the robusta
age-allowance report for 2026-11-30 carried a header date of 2026-12-30.
"""
from __future__ import annotations

import importlib.util
import json
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "check_payload_window", ROOT / "scripts" / "check_payload_window.py")
check_payload_window = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_payload_window)

TODAY = date(2026, 12, 4)


def _check(tmp_path: Path, payload: dict, status: dict) -> list[str]:
    payload_path = tmp_path / "certified_stocks_robusta_latest.json"
    status_path = tmp_path / "certified_stocks_robusta_latest.status.json"
    payload_path.write_text(json.dumps(payload))
    status_path.write_text(json.dumps(status))
    return check_payload_window.check_payload(payload_path, status_path, TODAY)


def _window(report_date: str) -> dict:
    return {"snapshots": [{"date": "2026-12-02"}, {"date": "2026-12-03"}],
            "monthly": {"age_allowance": [{"month_end": "2026-11-30",
                                           "report_date": report_date}]}}


STATUS = {"trimmed_before": "2026-11-21", "window": {"start": "2026-12-02", "end": "2026-12-03"}}


def test_the_2026_12_04_robusta_payload_is_refused(tmp_path):
    problems = _check(tmp_path, _window("2026-12-30"), STATUS)
    assert len(problems) == 1
    assert "'monthly.age_allowance' postdate the window end 2026-12-03" in problems[0]
    assert "newest 2026-12-30" in problems[0]


def test_the_same_payload_with_the_file_date_passes(tmp_path):
    assert _check(tmp_path, _window("2026-11-30"), STATUS) == []


def test_a_record_on_the_window_end_passes(tmp_path):
    assert _check(tmp_path, _window("2026-12-03"), STATUS) == []


def test_a_status_without_a_window_end_is_bounded_below_only(tmp_path):
    status = {"trimmed_before": "2026-11-21"}
    assert _check(tmp_path, _window("2026-12-30"), status) == []


def test_history_below_the_window_is_still_refused(tmp_path):
    payload = _window("2026-11-30")
    payload["monthly"]["age_allowance"].append({"month_end": "2026-10-30",
                                                "report_date": "2026-10-31"})
    problems = _check(tmp_path, payload, STATUS)
    assert len(problems) == 1
    assert "predate the declared window 2026-11-21" in problems[0]
