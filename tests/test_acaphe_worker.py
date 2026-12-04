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

# Thursday 2026-10-29 13:00 UTC: futures window. 05:00 UTC: VN window.
FUTURES_TS = datetime(2026, 10, 29, 13, 0, tzinfo=UTC).timestamp()
VN_TS = datetime(2026, 10, 29, 5, 0, tzinfo=UTC).timestamp()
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


def test_window_parsing():
    w = aw.parse_window("1-5 08:00-20:00")
    assert aw.in_window(w, datetime(2026, 10, 29, 8, 0, tzinfo=UTC))
    assert not aw.in_window(w, datetime(2026, 10, 29, 20, 0, tzinfo=UTC))
    assert not aw.in_window(w, datetime(2026, 10, 31, 12, 0, tzinfo=UTC))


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
    w.poll_once(); clock.t += 300
    w.poll_once(); clock.t += 5          # rejected -> cookies dropped
    w.poll_once()                         # re-login, then fetch OK
    assert len(logins) == 2
    assert w.stats["session_rejections"] == 1
    assert w.stats["session_lifetimes_s"] == [305]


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
    w, clock, _ = make(tmp_path, [FakeResp(200, rows(vn_high=VN_HIGH)) for _ in range(5)], t=VN_TS, vn_refresh_s=900)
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


def test_weekend_idle_mode_polls_slowly_and_does_not_publish(tmp_path):
    w, _, _ = make(tmp_path, [FakeResp(200, rows())], t=SATURDAY_TS, idle_interval_s=300)
    assert w.poll_once() == 300
    assert w.r.live() is None and w.state == "idle"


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
    w, clock, _ = make(tmp_path, answers, t=SATURDAY_TS, yield_on_takeover_s=90)
    w.poll_once(); clock.t += 300            # idle cadence
    delay = w.poll_once()
    assert delay <= 5 and w.stats["expiries"] == 1 and w.stats["takeovers"] == 0


def test_young_active_session_rejected_still_yields(tmp_path):
    # The takeover rule survives: 30 s after a good poll, 60 s into the session.
    answers = [FakeResp(200, rows()), FakeResp(200, rows()), FakeResp(200, "No Permission")]
    w, clock, _ = make(tmp_path, answers, yield_on_takeover_s=90)
    w.poll_once(); clock.t += 30
    w.poll_once(); clock.t += 30
    assert w.poll_once() == 90 and w.stats["takeovers"] == 1 and w.stats["expiries"] == 0
