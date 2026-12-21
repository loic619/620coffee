"""Acaphe Quote Engine V2 (fetch/scraper/acaphe_worker.py).

Everything runs against in-memory fakes: no network, no browser, no Redis.
The fakes record what the worker would have sent, so each test asserts on
behaviour (what was published, when a login happened, how long it waited),
not on log lines.
"""
import json
import random
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "fetch"))

from scraper import acaphe_worker as aw

# Thursday 2026-10-29 13:00 UTC: active window. 04:00 UTC: the 11:00 VN read.
FUTURES_TS = datetime(2026, 10, 29, 13, 0, tzinfo=UTC).timestamp()
VN_TS = datetime(2026, 10, 29, 4, 0, tzinfo=UTC).timestamp()
SATURDAY_TS = datetime(2026, 10, 31, 13, 0, tzinfo=UTC).timestamp()

VN_HIGH = ("09:46 29/10 (x) BMT bid 86000-86500 / offer 87000-87500 "
           "HCM bid 88000-88500 / offer 89000-89500")


def rows(rc_last="4500", kc_last="380.5", vn_high="acaphe()", now_time="13:00:01"):
    return [
        {"stt": "0", "Month": "RF26", "Last": rc_last, "Change": "10", "now_time": now_time},
        {"stt": "7", "Month": "AH26", "Last": kc_last, "Change": "-1"},
        {"stt": "14", "High": vn_high, "Low": "26,070 (11:26 Oct 29)"},
    ]


class FakeResp:
    def __init__(self, status=200, body="", headers=None):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.content = self.text.encode()
        self.headers = headers or {}
        self.cookies = {}


class FakeHTTP:
    def __init__(self, answers):
        self.answers = list(answers)
        self.cookies = _Jar()
        self.calls = 0

    def get(self, url, timeout=None):
        self.calls += 1
        a = self.answers.pop(0) if self.answers else FakeResp(200, rows())
        if isinstance(a, Exception):
            raise a
        return a


class _Jar(dict):
    def clear(self):
        super().clear()


class FakeRedis:
    configured = True

    def __init__(self, lease_owner=None):
        self.store = {}
        self.commands = 0
        self.bytes_out = 0
        self.log = []
        self.lease_owner = lease_owner

    def cmd(self, *args):
        self.commands += 1
        self.log.append(args)
        op = args[0]
        if op == "EVAL":
            script, nkeys = args[1], int(args[2])
            keys, argv = args[3:3 + nkeys], args[3 + nkeys:]
            if script is aw.LEASE:
                if self.lease_owner not in (None, argv[0]):
                    return 0
                self.lease_owner = argv[0]
                return 1
            if script is aw.LEASE_RELEASE:
                if self.lease_owner == argv[0]:
                    self.lease_owner = None
                return 1
            if script is aw.SEQ_GUARDED_SET:
                cur = int(self.store.get(keys[1], 0))
                if int(argv[1]) <= cur:
                    return 0
                self.store[keys[0]], self.store[keys[1]] = argv[0], argv[1]
                return 1
        if op == "SET":
            self.store[args[1]] = args[2]
            return "OK"
        if op == "GET":
            return self.store.get(args[1])
        raise AssertionError(args)

    def get_json(self, key):
        v = self.store.get(key)
        return json.loads(v) if v else None

    def live(self, prefix=""):
        v = self.store.get(f"{prefix}live_quotes")
        return json.loads(v) if v else None


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def make(tmp_path, answers, t=FUTURES_TS, logins=None, redis=None, **cfg):
    clock = Clock(t)
    login_calls = []

    def login():
        login_calls.append(clock.t)
        if logins:
            r = logins.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        return {"SSID": "x"}

    c = aw.Config(state_dir=tmp_path / "state", worker_id="test-worker", **cfg)
    w = aw.AcapheWorker(c, redis or FakeRedis(), http=FakeHTTP(answers), login=login,
                        clock=clock, sleeper=lambda s: setattr(clock, "t", clock.t + s),
                        rng=random.Random(0))
    w.renew_lease()
    return w, clock, login_calls


# ── classify_response ─────────────────────────────────────────────────────────

def test_no_permission_200_is_an_auth_outcome():
    assert aw.classify_response(200, {}, "No Permission").kind == "auth"


def test_login_page_is_an_auth_outcome():
    assert aw.classify_response(200, {}, '<form><input type="password"></form>').kind == "auth"


def test_429_honours_retry_after():
    o = aw.classify_response(429, {"Retry-After": "120"}, "")
    assert (o.kind, o.retry_after_s) == ("rate_limited", 120.0)


@pytest.mark.parametrize("status,kind", [(403, "forbidden"), (401, "auth"), (503, "server"), (404, "client")])
def test_http_errors(status, kind):
    assert aw.classify_response(status, {}, "x").kind == kind


def test_html_or_empty_json_is_bad_payload_not_ok():
    assert aw.classify_response(200, {}, "<html>maintenance</html>").kind == "bad_payload"
    assert aw.classify_response(200, {}, "[]").kind == "bad_payload"


# ── fingerprint ───────────────────────────────────────────────────────────────

def test_fingerprint_ignores_technical_timestamps():
    a = {"robusta": [{"last": 1.0}], "arabica": [], "fetched_at": "t1", "now_time": "n1",
         "vietnam": {"bmt_bid": "1", "saved_at": "s1", "local_time": "l1"}}
    b = {**a, "fetched_at": "t2", "now_time": "n2", "vietnam": {"bmt_bid": "1", "saved_at": "s2", "local_time": "l2"}}
    assert aw.quote_fingerprint(a) == aw.quote_fingerprint(b)
    c = {**a, "robusta": [{"last": 1.5}]}
    assert aw.quote_fingerprint(a) != aw.quote_fingerprint(c)


def test_backoff_doubles_and_is_capped():
    rng = random.Random(0)
    d, seen = 0.0, []
    for _ in range(12):
        d = aw.next_backoff(d, 30, 900, rng)
        seen.append(d)
    assert seen[0] < seen[2] < seen[4]
    assert max(seen) <= 900 * 1.2


# ── session handling ──────────────────────────────────────────────────────────

def test_logs_in_once_and_reuses_the_session(tmp_path):
    w, clock, logins = make(tmp_path, [FakeResp(200, rows()) for _ in range(5)])
    for _ in range(5):
        w.poll_once()
        clock.t += 30
    assert len(logins) == 1
    assert w.stats["ok"] == 5


def test_rejected_session_triggers_exactly_one_relogin(tmp_path):
    answers = [FakeResp(200, rows()), FakeResp(200, "No Permission"), FakeResp(200, rows())]
    w, clock, logins = make(tmp_path, answers)
    w.poll_once(); clock.t += 200        # > idle expiry (120): an expiry, re-login at once
    w.poll_once(); clock.t += 5          # rejected -> cookies dropped
    w.poll_once()                         # re-login, then fetch OK
    assert len(logins) == 2
    assert w.stats["session_rejections"] == 1
    assert w.stats["session_lifetimes_s"] == [205]


def test_working_session_taken_over_yields_before_relogin(tmp_path):
    # One session per account: a working session rejected = another login
    # (619's 1.10 tradespread). Yield, so that reader finishes unkicked.
    answers = [FakeResp(200, rows()), FakeResp(200, "No Permission"), FakeResp(200, rows())]
    w, clock, logins = make(tmp_path, answers, yield_on_takeover_s=90)
    w.poll_once(); clock.t += 30
    delay = w.poll_once()
    assert delay == 90 and len(logins) == 1 and w.stats["takeovers"] == 1
    clock.t += delay
    w.poll_once()
    assert len(logins) == 2 and w.state == "live"


def test_relogin_is_spaced_by_min_relogin_interval(tmp_path):
    answers = [FakeResp(200, "No Permission")] * 4
    w, clock, logins = make(tmp_path, answers, min_relogin_interval_s=120)
    w.poll_once()          # login + rejected immediately -> auth_failed backoff
    assert w.state == "auth_failed"
    clock.t += 10
    delay = w.poll_once()  # login deferred: less than 120 s since the last one
    assert len(logins) == 1 and delay >= 60


def test_rejection_right_after_login_backs_off_hard(tmp_path):
    w, clock, _ = make(tmp_path, [FakeResp(200, "No Permission")])
    delay = w.poll_once()
    assert w.state == "auth_failed" and delay >= 240


def test_session_survives_restart_without_login(tmp_path):
    w, clock, logins = make(tmp_path, [FakeResp(200, rows())])
    w.poll_once()
    assert len(logins) == 1
    w2, _, logins2 = make(tmp_path, [FakeResp(200, rows())])   # same state dir
    w2.poll_once()
    assert logins2 == [] and w2.stats["ok"] == 1


def test_cookie_file_is_private(tmp_path):
    w, _, _ = make(tmp_path, [FakeResp(200, rows())])
    w.poll_once()
    if sys.platform != "win32":
        assert (w.cookie_file.stat().st_mode & 0o777) == 0o600


# ── failures and backoff ──────────────────────────────────────────────────────

def test_429_waits_at_least_retry_after(tmp_path):
    w, _, _ = make(tmp_path, [FakeResp(429, "", {"Retry-After": "200"})])
    assert w.poll_once() >= 200 * 0.8


def test_403_does_not_relogin_and_backs_off(tmp_path):
    w, _, logins = make(tmp_path, [FakeResp(403, "Forbidden")])
    delay = w.poll_once()
    assert len(logins) == 1 and delay >= 240 and w.cookies


def test_network_errors_back_off_exponentially_then_recover(tmp_path):
    import requests
    err = requests.ConnectionError("down")
    w, clock, _ = make(tmp_path, [err, err, err, FakeResp(200, rows())])
    d1 = w.poll_once(); d2 = w.poll_once(); d3 = w.poll_once()
    assert d1 < d2 < d3
    w.poll_once()
    assert w.consecutive_failures == 0 and w.backoff_s == 0


# ── publication ───────────────────────────────────────────────────────────────

def test_unchanged_quotes_are_not_republished_every_tick(tmp_path):
    w, clock, _ = make(tmp_path, [FakeResp(200, rows(now_time=f"13:00:{i:02d}")) for i in range(10)],
                       refresh_unchanged_s=60)
    for _ in range(10):
        w.poll_once(); clock.t += 10
    assert w.stats["publishes"] == 1          # the first snapshot
    assert w.stats["refreshes"] == 1          # one keep-alive re-publish after 60 s


def test_a_price_change_is_published_immediately(tmp_path):
    w, clock, _ = make(tmp_path, [FakeResp(200, rows()), FakeResp(200, rows(rc_last="4510"))])
    w.poll_once(); clock.t += 1
    w.poll_once()
    assert w.stats["publishes"] == 2
    live = w.r.live()
    assert live["robusta"][0]["last"] == 4510.0
    assert live["last_change_at"] and live["published_at"] and live["seq"]


def test_published_payload_keeps_contract_and_nulls(tmp_path):
    r = rows()
    r[0]["Vol"] = ""                          # missing cell must stay null, not 0
    w, _, _ = make(tmp_path, [FakeResp(200, r)])
    w.poll_once()
    live = w.r.live()
    for k in ("fetched_at", "now_time", "robusta", "arabica", "status"):
        assert k in live
    assert live["status"] == "healthy"
    assert live["robusta"][0]["vol"] is None


def test_degraded_payload_never_overwrites_last_good(tmp_path):
    w, clock, _ = make(tmp_path, [FakeResp(200, rows()), FakeResp(200, rows(rc_last="", kc_last=""))])
    w.poll_once(); clock.t += 120
    w.poll_once()
    assert w.r.live()["robusta"][0]["last"] == 4500.0
    assert w.stats["degraded"] == 1


def test_out_of_order_snapshot_is_rejected_by_redis(tmp_path):
    redis = FakeRedis()
    redis.store["live_quotes:seq"] = str(int((FUTURES_TS + 3600) * 1000))  # a newer writer exists
    w, _, _ = make(tmp_path, [FakeResp(200, rows())], redis=redis)
    w.poll_once()
    assert "live_quotes" not in redis.store


def test_vn_window_publishes_vietnam_last_but_not_live_quotes(tmp_path):
    w, _, _ = make(tmp_path, [FakeResp(200, rows(vn_high=VN_HIGH))], t=VN_TS)
    w.poll_once()
    assert w.r.live() is None
    vn = w.r.get_json("vietnam_last")
    assert vn["bmt_bid"] == "86000-86500" and vn["saved_at"]


def test_vn_absent_injects_last_known_snapshot(tmp_path):
    redis = FakeRedis()
    redis.store["vietnam_last"] = json.dumps({"bmt_bid": "1-2", "saved_at": datetime.fromtimestamp(FUTURES_TS - 3600, UTC).isoformat()})
    w, _, _ = make(tmp_path, [FakeResp(200, rows())], redis=redis)
    w.poll_once()
    assert w.r.live()["vietnam"]["bmt_bid"] == "1-2"


def test_vn_unchanged_is_not_rewritten_every_tick(tmp_path):
    w, clock, _ = make(tmp_path, [FakeResp(200, rows(vn_high=VN_HIGH)) for _ in range(5)], vn_refresh_s=900)
    for _ in range(5):
        w.poll_once(); clock.t += 30
    assert w.stats["vn_publishes"] == 1


def test_stale_vn_alert_fires_once_and_sets_marker(tmp_path):
    redis = FakeRedis()
    old = datetime(2026, 10, 27, 8, 0, tzinfo=UTC).isoformat()   # > 26 weekday hours before Thu 13:00
    redis.store["vietnam_last"] = json.dumps({"bmt_bid": "1-2", "saved_at": old})
    sent = []
    w, clock, _ = make(tmp_path, [FakeResp(200, rows()) for _ in range(3)], redis=redis)
    w._alert = sent.append
    w.poll_once(); clock.t += 1000
    w.poll_once()
    assert len(sent) == 1
    assert json.loads(redis.store["vietnam_stale_alerted"])["date"] == "2026-10-29"


def test_weekend_is_silent_until_monday_vn_read(tmp_path):
    w, _, logins = make(tmp_path, [FakeResp(200, rows())], t=SATURDAY_TS)
    delay = w.poll_once()
    # Sat 31 Oct 13:00 UTC -> Mon 2 Nov 04:00 UTC (11:00 Ho Chi Minh).
    assert delay == datetime(2026, 11, 2, 4, 0, tzinfo=UTC).timestamp() - SATURDAY_TS
    assert w.http.calls == 0 and logins == [] and w.r.live() is None and w.state == "sleeping"


# ── single writer, shadow, shutdown ───────────────────────────────────────────

def test_lease_held_elsewhere_means_standby_no_writes(tmp_path):
    redis = FakeRedis(lease_owner="another-host")
    w, _, _ = make(tmp_path, [FakeResp(200, rows())], redis=redis)
    w.poll_once()
    assert w.lease_held is False and redis.live() is None


def test_shadow_prefix_never_touches_production_keys(tmp_path):
    redis = FakeRedis()
    w, _, _ = make(tmp_path, [FakeResp(200, rows())], redis=redis, key_prefix="shadow:")
    w.poll_once(); w.heartbeat(force=True)
    assert redis.live("shadow:") is not None
    assert all(k.startswith("shadow:") for k in redis.store), redis.store.keys()


def test_heartbeat_distinguishes_quiet_market_from_dead_worker(tmp_path):
    w, clock, _ = make(tmp_path, [FakeResp(200, rows()) for _ in range(4)])
    w.poll_once(); clock.t += 600
    w.poll_once()
    w.heartbeat(force=True)
    hb = json.loads(w.r.store["acaphe_worker_heartbeat"])
    assert hb["state"] == "live"
    assert hb["last_fetch_ok_at"] > hb["last_change_at"]   # alive, market quiet


def test_graceful_shutdown_releases_lease_and_reports_stopped(tmp_path):
    redis = FakeRedis()
    w, _, _ = make(tmp_path, [FakeResp(200, rows())], redis=redis)
    w.stop.set()
    assert w.run() == 0
    assert redis.lease_owner is None
    assert json.loads(redis.store["acaphe_worker_heartbeat"])["state"] == "stopped"


def test_long_idle_wait_keeps_heartbeat_and_lease_alive(tmp_path):
    # Idle/backoff delays (300-900 s) exceed the heartbeat TTL (180 s) and the
    # lease TTL (90 s): the wait must heartbeat in between, or a quiet night
    # reads as "disconnected" and the VPS health check alarms.
    redis = FakeRedis()
    w, clock, _ = make(tmp_path, [], redis=redis, heartbeat_s=30)
    t0 = clock.t
    w.heartbeat(force=True)
    beats = []
    real = w.heartbeat
    w.heartbeat = lambda *a, **k: (beats.append(clock.t), real(*a, **k))
    w._wait_until(t0 + 900)
    assert clock.t == t0 + 900
    gaps = [b - a for a, b in zip([t0] + beats, beats + [clock.t])]
    assert max(gaps) <= 30, gaps
    assert sum(1 for c in redis.log if c[0] == "EVAL") >= 29   # lease renewed throughout


def test_loop_survives_an_unexpected_exception(tmp_path):
    w, _, _ = make(tmp_path, [])
    calls = []

    def boom():
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("unexpected")
        w.stop.set()
        return 1.0

    w.poll_once = boom
    assert w.run() == 0 and len(calls) == 2


def test_secrets_never_reach_the_logs(tmp_path, capsys, monkeypatch):
    w, _, _ = make(tmp_path, [FakeResp(200, rows())], logins=[{"SSID": "super-secret-cookie"}])
    w.poll_once(); w.heartbeat(force=True)
    assert "super-secret-cookie" not in capsys.readouterr().out


# ── 619 trade book tick ──────────────────────────────────────────────────────

TICK_URL = "https://site.invalid/api/watch/book/tick"
TICK_TOKEN = "fake-tick-token-not-real"


class FakeBookHTTP:
    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.posts = []

    def post(self, url, headers=None, timeout=None):
        self.posts.append((url, headers, timeout))
        a = self.answers.pop(0) if self.answers else FakeResp(200, {"ok": 1})
        if isinstance(a, Exception):
            raise a
        a.ok = a.status_code < 400
        return a


def make_ticking(tmp_path, answers, book=None, **cfg):
    cfg.setdefault("book_tick_url", TICK_URL)
    cfg.setdefault("book_tick_token", TICK_TOKEN)
    w, clock, logins = make(tmp_path, answers, **cfg)
    w.book_http = book or FakeBookHTTP()
    return w, clock


def test_changed_publish_ticks_the_book_with_its_bearer(tmp_path):
    w, clock = make_ticking(tmp_path, [FakeResp(200, rows()), FakeResp(200, rows(rc_last="4510"))])
    w.poll_once(); clock.t += 30
    w.poll_once()
    assert w.stats["publishes"] == 2
    assert len(w.book_http.posts) == 2 and w.stats["book_ticks"] == 2
    url, headers, timeout = w.book_http.posts[0]
    assert url == TICK_URL
    assert headers == {"Authorization": f"Bearer {TICK_TOKEN}"}
    assert max(timeout) <= 5


def test_unchanged_refresh_does_not_tick(tmp_path):
    # Positive control inside: the first (changed) publish does tick, so a
    # zero count below cannot come from ticking being off altogether.
    w, clock = make_ticking(tmp_path, [FakeResp(200, rows(now_time=f"13:00:{i:02d}")) for i in range(10)],
                            refresh_unchanged_s=60)
    for _ in range(10):
        w.poll_once(); clock.t += 10
    assert w.stats["publishes"] == 1 and w.stats["refreshes"] == 1
    assert w.stats["book_ticks"] == 1


def test_no_tick_when_not_configured_or_in_shadow(tmp_path):
    for i, cfg in enumerate(({"book_tick_url": ""}, {"book_tick_token": ""}, {"key_prefix": "shadow:"})):
        w, _ = make_ticking(tmp_path / str(i), [FakeResp(200, rows())], **cfg)
        w.poll_once()
        assert w.stats["publishes"] == 1, cfg      # it did publish...
        assert w.book_http.posts == [], cfg        # ...and did not tick


def test_tick_min_interval_spaces_ticks(tmp_path):
    w, clock = make_ticking(tmp_path, [FakeResp(200, rows(rc_last=str(4500 + i))) for i in range(4)],
                            book_tick_min_interval_s=60)
    for _ in range(4):
        w.poll_once(); clock.t += 30
    assert w.stats["publishes"] == 4
    assert w.stats["book_ticks"] == 2              # t=0 and t=60


def test_tick_failure_never_stops_the_feed_nor_leaks_secrets(tmp_path, capsys):
    book = FakeBookHTTP([ConnectionError(f"cannot reach {TICK_URL} with {TICK_TOKEN}"),
                         FakeResp(503, {"err": "not_configured"})])
    w, clock = make_ticking(tmp_path, [FakeResp(200, rows()), FakeResp(200, rows(rc_last="4510"))], book=book)
    w.poll_once(); clock.t += 30
    w.poll_once()
    assert w.stats["publishes"] == 2 and w.stats["book_tick_failures"] == 2
    out = capsys.readouterr().out
    assert "ConnectionError" in out and "503" in out  # positive control: it did report
    assert TICK_TOKEN not in out and TICK_URL not in out


def test_tick_settings_come_from_env_and_stay_out_of_repr(monkeypatch):
    monkeypatch.setenv("BOOK_TICK_URL", TICK_URL)
    monkeypatch.setenv("BOOK_TICK_TOKEN", TICK_TOKEN)
    monkeypatch.setenv("ACAPHE_BOOK_TICK_MIN_INTERVAL_S", "45")
    c = aw.Config.from_env()
    assert (c.book_tick_url, c.book_tick_token, c.book_tick_min_interval_s) == (TICK_URL, TICK_TOKEN, 45.0)
    assert TICK_TOKEN not in repr(c) and TICK_URL not in repr(c)


# ── acaphe ends sessions itself: ~30 min lifetime, short idle timeout ────────

def test_session_is_renewed_before_its_maximum_age(tmp_path):
    # Positive control first: below the age, no extra login.
    w, clock, logins = make(tmp_path, [FakeResp(200, rows(rc_last=str(4500 + i))) for i in range(70)],
                            session_max_age_s=1800)
    for _ in range(60):                      # 0 .. 1770 s
        w.poll_once(); clock.t += 30
    assert len(logins) == 1 and w.stats["session_refreshes"] == 0
    w.poll_once()                            # at 1800 s: renewed before the poll
    assert len(logins) == 2 and w.stats["session_refreshes"] == 1
    assert w.stats["session_rejections"] == 0 and w.state == "live"


def test_rejection_at_maximum_age_is_an_expiry_not_a_takeover(tmp_path):
    answers = [FakeResp(200, rows()), FakeResp(200, "No Permission"), FakeResp(200, rows())]
    w, clock, logins = make(tmp_path, answers, session_max_age_s=1800, yield_on_takeover_s=90,
                            session_idle_expiry_s=0, min_relogin_interval_s=120)
    w.poll_once()
    w.session_started_at -= 1850             # session now 1880 s old at the next poll...
    clock.t += 30
    delay = w.poll_once()                    # ...renewal deferred (last login 30 s ago), poll rejected
    assert w.stats["session_refreshes"] == 1 and len(logins) == 1
    assert delay <= 5 and w.stats["expiries"] == 1 and w.stats["takeovers"] == 0


def test_rejection_after_an_idle_gap_is_an_expiry(tmp_path):
    answers = [FakeResp(200, rows()), FakeResp(200, "No Permission")]
    w, clock, _ = make(tmp_path, answers, yield_on_takeover_s=90)
    w.poll_once(); clock.t += 200            # > idle expiry (120), < dead-after-idle (300)
    delay = w.poll_once()
    assert delay <= 5 and w.stats["expiries"] == 1 and w.stats["takeovers"] == 0


def test_young_active_session_rejected_still_yields(tmp_path):
    # The takeover rule survives: 30 s after a good poll, 60 s into the session.
    answers = [FakeResp(200, rows()), FakeResp(200, rows()), FakeResp(200, "No Permission")]
    w, clock, _ = make(tmp_path, answers, yield_on_takeover_s=90)
    w.poll_once(); clock.t += 30
    w.poll_once(); clock.t += 30
    assert w.poll_once() == 90 and w.stats["takeovers"] == 1 and w.stats["expiries"] == 0


# ── restart: the previous run's session expiring is not a takeover ───────────

def test_restart_inherited_session_rejection_is_an_expiry_not_a_takeover(tmp_path):
    # Measured 2026-12-21 11:31 UTC: one minute after a restart the inherited
    # session was rejected, read as a takeover, and the worker yielded 90 s.
    # Positive control: the SAME sequence without a restart still yields.
    ctl, cclock, _ = make(tmp_path / "ctl", [FakeResp(200, rows()), FakeResp(200, rows()),
                                             FakeResp(200, "No Permission")], yield_on_takeover_s=90)
    ctl.poll_once(); cclock.t += 30
    ctl.poll_once(); cclock.t += 30
    assert ctl.poll_once() == 90 and ctl.stats["takeovers"] == 1

    w1, _, logins1 = make(tmp_path, [FakeResp(200, rows())])
    w1.poll_once()
    assert len(logins1) == 1
    w2, clock, logins2 = make(tmp_path, [FakeResp(200, rows()), FakeResp(200, rows()),
                                         FakeResp(200, "No Permission"), FakeResp(200, rows())],
                              t=FUTURES_TS + 30, yield_on_takeover_s=90)
    w2.poll_once(); clock.t += 30            # inherited cookie works...
    w2.poll_once(); clock.t += 30
    delay = w2.poll_once()                   # ...then acaphe ends it
    assert logins2 == [] and delay <= 5
    assert w2.stats["expiries"] == 1 and w2.stats["takeovers"] == 0
    clock.t += delay
    w2.poll_once()                           # re-login at once (no previous login in this process)
    assert len(logins2) == 1 and w2.state == "live"


def test_restart_keeps_the_real_session_age_for_renewal(tmp_path):
    w1, _, _ = make(tmp_path, [FakeResp(200, rows())], session_max_age_s=1800)
    w1.poll_once()                                       # login at FUTURES_TS
    w2, clock, logins2 = make(tmp_path, [FakeResp(200, rows())], t=FUTURES_TS + 120, session_max_age_s=1800)
    assert w2.session_started_at == FUTURES_TS          # not reset to the restart time
    w2.last_ok_ts = clock.t - 30                        # (polled recently, so not idle-dead)
    clock.t = FUTURES_TS + 1800
    w2.last_ok_ts = clock.t - 30
    w2.poll_once()
    assert w2.stats["session_refreshes"] == 1 and len(logins2) == 1


def test_waking_after_silence_logs_in_without_a_doomed_request(tmp_path):
    w, clock, logins = make(tmp_path, [FakeResp(200, rows()), FakeResp(200, rows())])
    w.poll_once()
    clock.t += 600                                       # > session_dead_after_idle_s (300)
    w.poll_once()
    assert len(logins) == 2 and w.http.calls == 2 and w.stats["session_rejections"] == 0


# ── the schedule, end to end ─────────────────────────────────────────────────

class _Timed(FakeHTTP):
    def __init__(self, clock, vn_by_day=None):
        super().__init__([])
        self.clock, self.times, self.vn_by_day = clock, [], vn_by_day or {}

    def get(self, url, timeout=None):
        self.calls += 1
        t = datetime.fromtimestamp(self.clock.t, UTC)
        self.times.append(t)
        vn = self.vn_by_day.get(t.date(), "acaphe()")
        return FakeResp(200, rows(rc_last=str(4500 + self.calls % 7), vn_high=vn))


def _simulate(tmp_path, start, end, vn_by_day=None, **cfg):
    w, clock, logins = make(tmp_path, [], t=start.timestamp(), **cfg)
    w.http = _Timed(clock, vn_by_day)
    while clock.t < end.timestamp():
        clock.t += w.poll_once()
    return w, w.http.times, logins


def _vn(d):
    return f"09:30 {d.day:02d}/{d.month:02d} (x) BMT bid 86000-86500 / offer 87000-87500 HCM bid 88000-88500 / offer 89000-89500"


@pytest.mark.parametrize("monday,open_utc,close_utc,close_read_utc", [
    (datetime(2027, 1, 11, tzinfo=UTC), (9, 0), (18, 30), (19, 0)),     # winter
    (datetime(2026, 7, 13, tzinfo=UTC), (8, 0), (17, 30), (18, 0)),     # summer
    (datetime(2027, 3, 15, tzinfo=UTC), (8, 15), (17, 30), (18, 0)),    # New York EDT, London GMT
])
def test_a_week_of_requests_matches_the_schedule(tmp_path, monday, open_utc, close_utc, close_read_utc):
    from datetime import timedelta as td
    days = [(monday + td(days=i)).date() for i in range(5)]
    w, times, _ = _simulate(tmp_path, monday - td(days=2), monday + td(days=7),
                            vn_by_day={d: _vn(d) for d in days + [(monday + td(days=k)).date() for k in (-2, 5)]})
    at = lambda d, hm: datetime(d.year, d.month, d.day, *hm, tzinfo=UTC)
    for d in days:
        today = [t for t in times if t.date() == d]
        vn = [t for t in today if t < at(d, open_utc)]
        active = [t for t in today if at(d, open_utc) <= t < at(d, close_utc)]
        after = [t for t in today if t >= at(d, close_utc)]
        assert vn == [at(d, (4, 0))], (d, vn)                       # exactly one VN read, 11:00 VN
        assert after == [at(d, close_read_utc)], (d, after)         # exactly one close read
        assert active[0] == at(d, open_utc) and len(active) >= 0.95 * (
            (at(d, close_utc) - at(d, open_utc)).total_seconds() / 30)
        assert len(vn) + len(active) + len(after) == len(today)
    # Saturdays: exactly one 11:00 VN read (today's quote, so no recheck);
    # Sundays: zero requests.
    for sat in (monday - td(days=2), monday + td(days=5)):
        assert [t for t in times if t.date() == sat.date()] == [at(sat.date(), (4, 0))], sat
    assert [t for t in times if t.weekday() == 6] == []


def test_silence_writes_heartbeat_but_no_request_and_no_republish(tmp_path):
    redis = FakeRedis()
    # Tue 12 Jan 2027 19:00 UTC: the close read, then silent until 04:00.
    w, clock, logins = make(tmp_path, [], t=datetime(2027, 1, 12, 19, 0, tzinfo=UTC).timestamp(), redis=redis)
    w.http = _Timed(clock)
    delay = w.poll_once()
    assert w.http.calls == 1 and w.state == "sleeping"
    live_before = redis.store["live_quotes"]
    publishes = w.stats["publishes"] + w.stats["refreshes"]
    w._wait_until(clock.t + delay)
    assert w.http.calls == 1 and redis.store["live_quotes"] == live_before
    assert w.stats["publishes"] + w.stats["refreshes"] == publishes
    hb = json.loads(redis.store["acaphe_worker_heartbeat"])
    assert hb["state"] == "sleeping" and hb["next_wake_utc"] == "2027-01-13T04:00:00+00:00"
    assert hb["ts"] >= "2027-01-13T03:59"                      # kept beating all night
    assert json.loads(live_before)["fetched_at"].startswith("2027-01-12T19:00")


def test_close_read_is_published_even_when_unchanged(tmp_path):
    t0 = datetime(2027, 1, 12, 18, 29, 30, tzinfo=UTC).timestamp()
    w, clock, _ = make(tmp_path, [FakeResp(200, rows()), FakeResp(200, rows())], t=t0)
    w.poll_once()                                   # last active poll
    clock.t = datetime(2027, 1, 12, 19, 0, tzinfo=UTC).timestamp()
    w.poll_once()                                   # close read, same quotes
    assert w.r.live()["fetched_at"].startswith("2027-01-12T19:00")


def test_restart_after_the_close_read_does_not_repeat_it(tmp_path):
    t = datetime(2027, 1, 12, 19, 0, tzinfo=UTC).timestamp()
    w1, _, _ = make(tmp_path, [FakeResp(200, rows())], t=t)
    w1.poll_once()
    w2, _, logins = make(tmp_path, [], t=t + 300)
    w2.poll_once()
    assert w2.http.calls == 0 and logins == [] and w2.state == "sleeping"


def test_holiday_is_silent(tmp_path):
    # Fri 25 Dec 2026: both exchanges shut.
    # Fri 25: nothing. Sat 26: the VN reads (acaphe serves no VN bids here,
    # so the 14:00 VN recheck runs too). Sun 27: nothing.
    w, times, _ = _simulate(tmp_path, datetime(2026, 12, 24, 20, 1, tzinfo=UTC),
                            datetime(2026, 12, 28, 3, 0, tzinfo=UTC))
    assert times == [datetime(2026, 12, 26, 4, 0, tzinfo=UTC), datetime(2026, 12, 26, 7, 0, tzinfo=UTC)]


# ── VN reads: dated keys and the 14:00 VN recheck ────────────────────────────

def test_vn_quote_date():
    now = datetime(2027, 1, 2, 4, 0, tzinfo=UTC)
    assert aw.vn_quote_date("09:46 02/01", now) == "2027-01-02"
    assert aw.vn_quote_date("18:35 31/12", now) == "2026-12-31"     # year boundary
    assert aw.vn_quote_date(None, now) is None and aw.vn_quote_date("garbage", now) is None


def test_vn_read_writes_a_dated_key_with_ttl(tmp_path):
    redis = FakeRedis()
    w, _, _ = make(tmp_path, [FakeResp(200, rows(vn_high=VN_HIGH))], t=VN_TS, redis=redis)
    w.poll_once()
    dated = [c for c in redis.log if c[0] == "SET" and c[1] == "vietnam_last:2026-10-29"]
    assert len(dated) == 1 and dated[0][3:] == ("EX", 21 * 86400)
    assert json.loads(dated[0][2]) == json.loads(redis.store["vietnam_last"])
    assert "2026-10-29:vn_recheck" in w.reads_done        # today's quote in: no recheck


def test_stale_vn_at_11_triggers_one_recheck_at_14(tmp_path):
    # Mon 2 Nov 2026 11:00 VN still shows Saturday's quote.
    sat = "18:35 31/10 (x) BMT bid 86000-86500 / offer 87000-87500 HCM bid 88000-88500 / offer 89000-89500"
    mon = sat.replace("18:35 31/10", "13:10 02/11")
    w, clock, _ = make(tmp_path, [FakeResp(200, rows(vn_high=sat)), FakeResp(200, rows(vn_high=mon))],
                       t=datetime(2026, 11, 2, 4, 0, tzinfo=UTC).timestamp())
    delay = w.poll_once()
    assert clock.t + delay == datetime(2026, 11, 2, 7, 0, tzinfo=UTC).timestamp()    # 14:00 VN
    assert "vietnam_last:2026-10-31" in w.r.store
    clock.t += delay
    delay = w.poll_once()
    assert "vietnam_last:2026-11-02" in w.r.store and w.http.calls == 2
    assert clock.t + delay == datetime(2026, 11, 2, 9, 0, tzinfo=UTC).timestamp()    # then the open
