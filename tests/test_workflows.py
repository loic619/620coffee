"""Workflow files that parse, create jobs, and keep the fetch's operating limits.

A workflow that GitHub rejects does not fail loudly — it creates NO JOBS AT ALL
and the run simply never happens. This repository has already produced one:
`if: ${{ secrets.X != '' }}` is invalid, because the `secrets` context is not
available in a step-level `if`, and it invalidated the entire file rather than
that one step. Nothing in CI noticed. These tests are the thing that notices.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = sorted((Path(__file__).resolve().parent.parent
                    / ".github" / "workflows").glob("*.yml"))
FETCH = ".github/workflows/fetch-ice-certified-stocks.yml"


def _load(path: Path) -> dict:
    doc = yaml.safe_load(path.read_text())
    # PyYAML resolves an unquoted `on:` key to the boolean True.
    if True in doc:
        doc["on"] = doc.pop(True)
    return doc


def test_there_are_workflows_to_check():
    assert WORKFLOWS, "no workflow files found — these tests would be vacuous"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_a_workflow_parses_and_declares_at_least_one_job(path):
    doc = _load(path)
    assert isinstance(doc, dict), f"{path.name} is not a mapping"
    assert doc.get("on"), f"{path.name} declares no triggers, so it can never run"
    jobs = doc.get("jobs")
    assert jobs, f"{path.name} declares no jobs — a run of it would do nothing"
    for name, job in jobs.items():
        assert job.get("steps"), f"{path.name}: job '{name}' has no steps"
        assert job.get("runs-on"), f"{path.name}: job '{name}' has no runner"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_step_condition_reads_the_secrets_context(path):
    """The failure that produced zero jobs. `secrets` is not available in a
    step-level `if:`, and using it there invalidates the whole file. Guard in
    the shell instead — see the fetch workflow for the shape."""
    for job in _load(path).get("jobs", {}).values():
        for step in job.get("steps", []):
            condition = str(step.get("if", ""))
            assert "secrets." not in condition, (
                f"{path.name}: step '{step.get('name', '?')}' reads secrets in "
                f"its `if:` — GitHub rejects the entire workflow file for this"
            )


# ── the fetch workflow's operating limits ────────────────────────────────────

@pytest.fixture
def fetch_job():
    doc = _load(Path(__file__).resolve().parent.parent / FETCH)
    return doc, doc["jobs"]["fetch"]


def test_the_fetch_timeout_still_fits_a_full_sweep(fetch_job):
    """1,810 candidates x 4s = 121 minutes. Pinned against the sweep in
    test_pacing_baseline.py, which asserts the same relationship from the
    other end."""
    _, job = fetch_job
    assert job["timeout-minutes"] == 150


def test_the_fetch_serialises_against_itself(fetch_job):
    """Two fetches at once would race on the same committed hits log and
    payload. Queue, never cancel: a dropped scheduled run loses a day."""
    doc, _ = fetch_job
    assert doc["concurrency"]["group"] == "fetch-ice-certified-stocks"
    assert doc["concurrency"]["cancel-in-progress"] is False


# The ACQUISITION must need no secret — that is the property, not "the file
# contains no secret". Tier 0 and tier 1 are served by the committed dated log,
# and ICE_TIER1_HINTS was deleted precisely so that a fetch could never depend on
# repository configuration.
#
# SYNC_619_TOKEN is allowed, and is the only exception. It belongs to the handoff
# that runs AFTER the payload is committed, it cannot influence what is fetched
# or published, and its absence is a documented no-op with a working fallback
# (1.27's crons). Guarding it as a named exception rather than loosening the
# regex keeps the original property enforced.
HANDOFF_ONLY_SECRETS = {"SYNC_619_TOKEN"}


def test_the_fetch_itself_needs_no_secret(fetch_job):
    text = (Path(__file__).resolve().parent.parent / FETCH).read_text()
    # Comments discuss the absence of secrets, and check_no_secrets.py is a
    # script name. A real reference is only ever `${{ ... secrets.NAME ... }}`.
    code = "\n".join(line for line in text.splitlines()
                     if not line.lstrip().startswith("#"))
    found = {m.rsplit(".", 1)[-1]
             for m in re.findall(r"\$\{\{[^}]*\bsecrets\.[A-Za-z_][A-Za-z0-9_]*", code)}
    assert not (found - HANDOFF_ONLY_SECRETS), (
        f"the fetch workflow has grown a secret dependency: {sorted(found)}")
    assert "ICE_TIER1_HINTS" not in code


def test_no_fetch_or_publish_step_reads_a_secret(fetch_job):
    """The exception above is confined to the handoff. If any step that fetches,
    validates or publishes ever reads a secret, acquisition has become
    configuration-dependent again and this fails."""
    _, job = fetch_job
    for step in job["steps"]:
        name = step.get("name") or ""
        if "Hand off" in name:
            continue
        # The real reference form only — `check_no_secrets.py` is a script name,
        # which is the same trap the test above documents.
        blob = f"{step.get('env') or ''}\n{step.get('run') or ''}"
        assert not re.search(r"\$\{\{[^}]*\bsecrets\.", blob), name


def test_the_fetch_never_runs_on_a_contributed_branch(fetch_job):
    """It has `contents: write` and pushes to main. A pull_request trigger
    would hand that to anyone who can open a PR."""
    doc, _ = fetch_job
    assert set(doc["on"]) <= {"schedule", "workflow_dispatch"}


def test_the_fetch_commits_the_learned_hits_log(fetch_job):
    """The one piece of fetch state that must survive the runner. Without this
    620 relearns tier 1 from the bootstrap guesses on every run and tier 0 is
    permanently empty for anything this repo captured itself."""
    root = Path(__file__).resolve().parent.parent
    # The commit lives in scripts/commit_ice_window.sh since the fetch was split
    # into per-market passes; every commit step must go through it.
    script = (root / "scripts" / "commit_ice_window.sh").read_text()
    assert "stock_report_hits.json" in script
    assert "git add \"$HITS\"" in script
    commits = [s for s in fetch_job[1]["steps"] if (s.get("name") or "").startswith("Commit")]
    assert len(commits) == 2
    assert all("scripts/commit_ice_window.sh" in s["run"] for s in commits)


def test_the_fetch_schedule_avoids_the_busiest_minutes(fetch_job):
    """GitHub created the '5 1' runs 7-19 h late in December 2026. :00 and :05
    are the minutes its scheduler contends hardest for; both lines stay off
    them, and the daily run stays in the early-UTC-morning slot after ICE's
    ~15:30 UTC publication of the prior business day."""
    doc, _ = fetch_job
    crons = [entry["cron"] for entry in doc["on"]["schedule"]]
    assert crons == ["37 2 * * 2-6", "43 3 * * 0"]
    for cron in crons:
        minute, hour = (int(x) for x in cron.split()[:2])
        assert minute % 5 != 0, cron
        assert 2 <= hour <= 3, cron
    assert "workflow_dispatch" in doc["on"]


def test_the_30_day_window_is_keyed_to_the_sunday_cron(fetch_job):
    """The DAYS expression compares github.event.schedule with a literal. Move
    the cron without it and the Sunday catch-up silently becomes a 3-day run."""
    doc, job = fetch_job
    sunday = doc["on"]["schedule"][1]["cron"]
    fetches = [s for s in job["steps"] if (s.get("name") or "").startswith("Fetch and publish")]
    assert len(fetches) == 2
    for step in fetches:
        assert f"github.event.schedule == '{sunday}' && '30'" in step["run"]


def test_the_fetch_commits_the_sweep_cursor_and_does_not_ignore_it():
    """A cursor that is not committed is lost with the hosted runner, and every
    run restarts the sweep at 10:29:50 (2026-12-07 was never walked to the end)."""
    root = Path(__file__).resolve().parent.parent
    script = (root / "scripts" / "commit_ice_window.sh").read_text()
    assert "stock_report_sweep_cursor.json" in script
    assert "git add \"$CURSOR\"" in script
    patterns = [line.strip() for line in (root / ".gitignore").read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#")]
    assert not [p for p in patterns if "stock_report_sweep_cursor" in p or p.endswith("*.json")]


def test_the_hits_log_is_not_git_ignored():
    """Committing it in the workflow is no use if .gitignore drops it first."""
    root = Path(__file__).resolve().parent.parent
    patterns = [line.strip() for line in (root / ".gitignore").read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#")]
    assert not [p for p in patterns if "stock_report_hits.json" in p], (
        "stock_report_hits.json is git-ignored — it is learned state and must "
        "survive across runs"
    )
    assert (root / "fetch" / "scraper" / "sources" / "ice_certified_stocks"
            / "stock_report_hits.json").exists()


# ── the Acaphe poller's operating limits ─────────────────────────────────────

POLLER = ".github/workflows/poll-acaphe-quotes.yml"


@pytest.fixture
def poll_job():
    doc = _load(Path(__file__).resolve().parent.parent / POLLER)
    return doc, doc["jobs"]["poll"]


def test_the_poller_never_runs_on_a_contributed_branch(poll_job):
    """It holds acaphe credentials and an Upstash WRITE token. A pull_request
    trigger would run it from a branch anyone can open, and this repository is
    public."""
    doc, _ = poll_job
    assert set(doc["on"]) <= {"schedule", "workflow_dispatch"}


def test_the_poller_is_read_only(poll_job):
    """619's copy needs contents: write to commit the VN snapshot into its
    frontend. Nothing is committed here — the quotes are login-gated and stay
    out of this public repo — so the token stays read-only."""
    doc, _ = poll_job
    assert doc["permissions"] == {"contents": "read"}


def test_the_poller_has_no_database_url(poll_job):
    """The Postgres behind DATABASE_URL is 619's private history. 620 holds no
    database, and _save_vn_prices_to_db is guarded by `if DATABASE_URL:` — so
    the variable's absence is what keeps that path unreachable, and the
    poller's dependency list correspondingly short."""
    text = (Path(__file__).resolve().parent.parent / POLLER).read_text()
    assert "DATABASE_URL" not in "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def test_the_freshest_poller_tick_wins(poll_job):
    """Live quotes: a queued backlog of stale ticks is worse than dropping
    them, which is the opposite of the ICE fetch's queue-never-cancel rule."""
    doc, _ = poll_job
    assert doc["concurrency"]["group"] == "acaphe-poll"
    assert doc["concurrency"]["cancel-in-progress"] is True


def test_the_poller_keeps_619s_cron_blocks(poll_job):
    """Both minute lists are load-bearing. The off-peak minutes dodge a cron
    throttle GH imposed on this workflow twice, and the 00:00-07:59 UTC block
    is the Vietnamese morning — the only window in which acaphe publishes the
    Dak Lak / HCM bid-offer at all."""
    doc, _ = poll_job
    assert set(doc["on"]["schedule"][i]["cron"] for i in range(2)) == {
        "3,18,33,48 8-19 * * 1-5", "7,27,47 0-7 * * 1-5"}


def test_vn_only_is_keyed_to_the_vietnam_cron_exactly(poll_job):
    """ACAPHE_VN_ONLY is compared against the literal cron string that fired.
    If the cron is edited and this string is not, every VN tick starts pushing
    an off-session futures payload over a good live_quotes snapshot AND
    refreshing its timestamp, which blinds the freshness checker to a dead
    feed. Pinning them together is what stops that."""
    doc, job = poll_job
    step = next(s for s in job["steps"] if s.get("name", "").startswith("Poll once"))
    vn_cron = doc["on"]["schedule"][1]["cron"]
    assert vn_cron in step["env"]["ACAPHE_VN_ONLY"]


def test_the_poller_fails_rather_than_skips_on_missing_config(poll_job):
    """620 is the production poller. A missing or rotated secret must turn the
    run RED, not green-with-nothing-done.

    619's copy warns and skips, which was right while polling there was
    optional. Here that shape produced run 34235324292: green in 9 seconds,
    every real step skipped, quote feed dead and nothing to show it. All four
    secrets are checked, not just the Upstash pair — the first attempt with
    credentials missing failed deep inside the poller instead, after a login
    attempt.
    """
    doc, job = poll_job
    gate = job["steps"][1]
    assert "Verify" in gate["name"], "the config gate is no longer the first real step"

    for name in ("UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN",
                 "ACAPHE_USER", "ACAPHE_PASS"):
        assert name in gate["env"], f"{name} is not checked by the gate"
        assert name in gate["run"], f"{name} is not tested for emptiness"

    assert "exit 1" in gate["run"], "the gate does not fail the job"
    assert "::error::" in gate["run"], "a failure with no ::error:: is hard to read"

    # And nothing may quietly opt out of it.
    for step in job["steps"]:
        assert "skip" not in str(step.get("if", "")), (
            f"step {step.get('name')!r} still carries a skip condition — the "
            f"job is meant to die at the gate, not step around it"
        )


# ── the cross-repo handoff to 619 ────────────────────────────────────────────
#
# 620 is the sole ICE fetcher from 2026-09-09 and 619's own 1.07 is retired to
# manual rollback, so nothing brings the window home unless this dispatch or
# 1.27's crons do. The failure mode being guarded is the one that already
# happened once in 619: a trigger that stops working and reports nothing.

def _fetch_steps():
    doc = _load(next(w for w in WORKFLOWS if w.name == "fetch-ice-certified-stocks.yml"))
    return doc["jobs"][next(iter(doc["jobs"]))]["steps"]


def _handoff():
    return next(s for s in _fetch_steps() if "Hand off to 619" in (s.get("name") or ""))


def test_the_handoff_targets_619s_filename_not_its_title():
    run = _handoff()["run"]
    assert "loic619/619coffee/actions/workflows/sync-from-620.yml/dispatches" in run, (
        "the display title is what broke the trigger this replaced")


def test_the_handoff_asserts_the_http_result():
    run = _handoff()["run"]
    assert '"204"' in run, "204 is the dispatch endpoint's only success"
    assert "::error::" in run, "a dispatch that fails silently is the bug being fixed"
    assert "$code" in run, "the failure message must name the HTTP code"


def test_a_missing_token_warns_rather_than_failing():
    """SYNC_619_TOKEN does not exist yet. 'Not configured' is a known state with a
    working fallback, so it must not paint every run red — but it must say so."""
    run = _handoff()["run"]
    assert "::warning::" in run and "SYNC_619_TOKEN" in run


def test_the_handoff_cannot_lose_the_payload():
    """The fetch is the production work and it is pushed before this runs."""
    assert _handoff().get("continue-on-error") is True


def test_the_handoff_runs_after_the_commit():
    """A dispatch that beat the push would send 1.27 to read a payload that is
    not published — it fetches raw.githubusercontent, not this runner's disk."""
    names = [s.get("name") or "" for s in _fetch_steps()]
    assert names.index("Hand off to 619 (sync-from-620)") > names.index("Commit the payload")


def test_the_handoff_uses_a_cross_repo_token_not_github_token():
    """GITHUB_TOKEN is scoped to this repository and cannot dispatch in 619."""
    env = _handoff().get("env") or {}
    assert "SYNC_619_TOKEN" in str(env)
    assert "GITHUB_TOKEN" not in str(env)
