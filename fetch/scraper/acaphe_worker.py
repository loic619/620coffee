"""
acaphe_worker.py - Acaphe Quote Engine V2: the permanent acquisition worker.

Runs as a long-lived systemd service on the VPS (deploy/vps/), replacing the
GitHub Actions `--once` tick. It does NOT re-implement parsing or validation:
`transform`, `classify`, the VN parsing and the stale-VN rule all come from
acaphe_poller.py, which stays the single source of truth (and keeps its parity
with 619's copy). What this module adds is everything a process that lives for
weeks needs and a 15-minute cron tick did not:

  * one persistent HTTP session (keep-alive) and one login per session, not
    per tick; Playwright runs only when acaphe rejects the session;
  * explicit handling of every outcome: `No Permission` (HTTP 200, session
    rejected), 429 (Retry-After honoured), 403, 5xx, network errors, with
    capped exponential backoff and jitter; never more than one request in
    flight; a minimum spacing between logins;
  * change detection: a snapshot is published when a meaningful quote field
    changes, and an unchanged one is re-published at most every
    REFRESH_UNCHANGED_S so `fetched_at` (what 619's 7.02 checker and the panel
    read) keeps meaning "the feed is alive";
  * separate timestamps: source time (`now_time`), `fetched_at` (last
    successful fetch), `last_change_at` (last meaningful change) and
    `published_at` (Redis write), plus a monotonic `seq` that Redis refuses to
    go backwards on (out-of-order protection);
  * a heartbeat key, so a quiet market is never mistaken for a dead process;
  * a writer lease in Redis, so two workers can never both write production
    keys, plus a local file lock against a second instance on the same host;
  * a key prefix (`ACAPHE_KEY_PREFIX=shadow:`) for shadow runs against the
    production poller without touching production keys;
  * graceful shutdown on SIGTERM/SIGINT (final heartbeat, lease released).

Contracts kept unchanged: `live_quotes` and `vietnam_last` keys and payload
shapes (new fields are additive), degraded payloads never overwrite the last
good one, missing values stay null, `live_quotes` is written only inside the
futures window (the old VN-only semantics), and the stale-VN alert keeps the
once-per-UTC-weekday rule and its `vietnam_stale_alerted` marker.

Configuration is environment-only; see deploy/vps/acaphe.env.example. Secrets
(ACAPHE_USER/PASS, UPSTASH_*, TELEGRAM_*, BOOK_TICK_*) are never logged.

Trade book tick: after a publish whose quotes changed, the worker POSTs
BOOK_TICK_URL (619's /api/watch/book/tick) with Bearer BOOK_TICK_TOKEN, so
619 evaluates the working fixation orders against the snapshot just written.
The same nudge as acaphe_poller._tick_book (619 #2151), which only runs on the
--once path. Off when either value is unset and in shadow runs.

Schedule (owner decision 2026-12-21, `acaphe_schedule.py`): polled only from
the first ICE coffee open to the New York close, plus ONE close read 30 min
after it and ONE read at 11:00 Vietnam time for the VN local prices. Silent
otherwise - no request, no login, no re-publish - while the heartbeat keeps
going with state `sleeping` and `next_wake_utc`.

Usage:
    python -m scraper.acaphe_worker            # from fetch/
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

import requests

ENGINE = "acaphe_worker/2.0"

# acaphe_poller creates its stage directory at import time; point it at the
# worker's private state directory before importing it.
_STATE_DEFAULT = Path(__file__).resolve().parents[2] / "_stage" / "acaphe-worker"
os.environ.setdefault("ACAPHE_STAGE_DIR", os.environ.get("ACAPHE_STATE_DIR", str(_STATE_DEFAULT)))

from scraper import acaphe_poller as ap  # noqa: E402
from scraper import acaphe_schedule as sched  # noqa: E402

# Text acaphe serves (HTTP 200) when the session cookie is not accepted.
AUTH_MARKERS = ("no permission",)
NON_MEANINGFUL_VN_FIELDS = ("saved_at", "local_time")


# ── Configuration ─────────────────────────────────────────────────────────────

def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        v = float(os.environ.get(name, default))
    except ValueError:
        v = default
    return max(minimum, v)


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


# Settings of the pre-2026-12-21 fixed UTC windows. Ignored now (the schedule
# is acaphe_schedule's); a value still set in acaphe.env is reported once.
RETIRED_ENV = ("ACAPHE_IDLE_INTERVAL_S", "ACAPHE_FUTURES_WINDOW_UTC", "ACAPHE_VN_WINDOW_UTC")


@dataclass
class Config:
    interval_s: float = 30.0            # polling interval inside the active window
    # A scheduled read (close, 11:00 VN) stays pending this long after its
    # time, retried with the normal backoff, before it is given up.
    scheduled_read_grace_s: float = 3600.0
    # A session unused this long is certainly dead (acaphe's idle timeout is
    # under 5 min, measured 2026-12-04): on waking, log in directly instead of
    # sending a request certain to be refused.
    session_dead_after_idle_s: float = 300.0
    heartbeat_s: float = 30.0
    refresh_unchanged_s: float = 60.0   # re-publish an unchanged snapshot this often
    min_publish_interval_s: float = 0.0 # throttle for changed snapshots (0 = every change)
    vn_refresh_s: float = 900.0         # re-write an unchanged vietnam_last this often
    vn_check_s: float = 900.0           # stale-VN evaluation cadence
    min_relogin_interval_s: float = 120.0
    # acaphe holds ONE session per account (measured 2026-12-03): a working
    # session rejected means another login of the same account (619's 1.10
    # tradespread job, a person in a browser). Yield this long before logging
    # back in, so that other reader can finish instead of being kicked in turn.
    yield_on_takeover_s: float = 90.0
    # acaphe also ends sessions on its own (measured 2026-12-04, 56
    # rejections): every session polled each 30 s was rejected at an age of
    # 1845-1860 s after 61-62 good polls, i.e. a ~30 min maximum lifetime; and
    # one polled every 300 s (idle hours) was rejected at the first poll after
    # login, i.e. an idle timeout under 5 min. Neither is a takeover, so
    # neither yields. A session older than session_max_age_s is renewed
    # before acaphe ends it (0 = off); a rejection at that age, or after a
    # gap of more than session_idle_expiry_s since the last good poll, is
    # treated as an expiry and re-logged at once.
    session_max_age_s: float = 1800.0
    session_idle_expiry_s: float = 120.0
    max_backoff_s: float = 900.0
    lease_ttl_s: float = 90.0
    connect_timeout_s: float = 5.0
    # 619 trade book tick (see module docstring). URL and token are secrets:
    # kept out of repr and never logged. Each tick costs 619 about 3 Upstash
    # commands; min interval 0 = at most one tick per changed publish.
    book_tick_url: str = field(default="", repr=False)
    book_tick_token: str = field(default="", repr=False)
    book_tick_timeout_s: float = 5.0
    book_tick_min_interval_s: float = 0.0
    read_timeout_s: float = 10.0
    key_prefix: str = ""
    publish: bool = True
    alerts: bool = True
    capture_raw_every_s: float = 0.0    # >0: keep a private raw sample this often
    worker_id: str = field(default_factory=socket.gethostname)
    state_dir: Path = _STATE_DEFAULT

    @classmethod
    def from_env(cls) -> Config:
        c = cls()
        c.interval_s = _env_float("ACAPHE_POLL_INTERVAL_S", c.interval_s, 1.0)
        c.scheduled_read_grace_s = _env_float("ACAPHE_SCHEDULED_READ_GRACE_S", c.scheduled_read_grace_s, 60.0)
        c.session_dead_after_idle_s = _env_float("ACAPHE_SESSION_DEAD_AFTER_IDLE_S",
                                                 c.session_dead_after_idle_s, 0.0)
        c.heartbeat_s = _env_float("ACAPHE_HEARTBEAT_S", c.heartbeat_s, 5.0)
        c.refresh_unchanged_s = _env_float("ACAPHE_REFRESH_UNCHANGED_S", c.refresh_unchanged_s, 1.0)
        c.min_publish_interval_s = _env_float("ACAPHE_MIN_PUBLISH_INTERVAL_S", c.min_publish_interval_s)
        c.vn_refresh_s = _env_float("ACAPHE_VN_REFRESH_S", c.vn_refresh_s, 30.0)
        c.yield_on_takeover_s = _env_float("ACAPHE_YIELD_ON_TAKEOVER_S", c.yield_on_takeover_s, 0.0)
        c.session_max_age_s = _env_float("ACAPHE_SESSION_MAX_AGE_S", c.session_max_age_s, 0.0)
        c.session_idle_expiry_s = _env_float("ACAPHE_SESSION_IDLE_EXPIRY_S", c.session_idle_expiry_s, 0.0)
        c.min_relogin_interval_s = _env_float("ACAPHE_MIN_RELOGIN_INTERVAL_S", c.min_relogin_interval_s, 30.0)
        c.max_backoff_s = _env_float("ACAPHE_MAX_BACKOFF_S", c.max_backoff_s, 30.0)
        c.capture_raw_every_s = _env_float("ACAPHE_CAPTURE_RAW_EVERY_S", 0.0)
        c.key_prefix = os.environ.get("ACAPHE_KEY_PREFIX", "")
        c.publish = _env_bool("ACAPHE_PUBLISH", True)
        c.alerts = _env_bool("ACAPHE_ALERTS", not c.key_prefix)  # no alerts from shadow runs
        c.worker_id = os.environ.get("ACAPHE_WORKER_ID", c.worker_id)
        c.state_dir = Path(os.environ.get("ACAPHE_STATE_DIR", str(c.state_dir)))
        c.book_tick_url = os.environ.get("BOOK_TICK_URL", "").strip()
        c.book_tick_token = os.environ.get("BOOK_TICK_TOKEN", "").strip()
        c.book_tick_min_interval_s = _env_float("ACAPHE_BOOK_TICK_MIN_INTERVAL_S", c.book_tick_min_interval_s)
        return c


# ── Logging ───────────────────────────────────────────────────────────────────

def log(event: str, level: str = "info", **fields) -> None:
    """One JSON object per line (journald keeps them; `jq` reads them)."""
    rec = {"ts": datetime.now(UTC).isoformat(timespec="milliseconds"), "level": level, "event": event}
    rec.update(fields)
    print(json.dumps(rec, ensure_ascii=False, default=str), flush=True)


# ── Pure helpers (unit-tested) ────────────────────────────────────────────────

@dataclass
class Outcome:
    kind: str                     # ok | auth | rate_limited | forbidden | server | client | bad_payload | network
    raw: list | None = None
    status: int | None = None
    retry_after_s: float | None = None
    detail: str = ""


def classify_response(status: int, headers: dict, text: str) -> Outcome:
    """Map one HTTP answer to an Outcome. Never raises."""
    low = (text or "")[:2000].lower()
    if status == 429:
        ra = None
        try:
            ra = float((headers or {}).get("Retry-After", ""))
        except (TypeError, ValueError):
            ra = None
        return Outcome("rate_limited", status=status, retry_after_s=ra)
    if status in (401, 403):
        # 401 is an auth answer; 403 may be a session problem OR a WAF/geo
        # block, which a re-login cannot fix: treat it separately.
        return Outcome("auth" if status == 401 else "forbidden", status=status, detail=low[:120])
    if status >= 500:
        return Outcome("server", status=status)
    if status >= 400:
        return Outcome("client", status=status, detail=low[:120])
    if any(m in low for m in AUTH_MARKERS) or 'type="password"' in low:
        return Outcome("auth", status=status, detail=low[:60])
    try:
        raw = json.loads(text)
    except ValueError:
        return Outcome("bad_payload", status=status, detail=low[:120])
    if not isinstance(raw, list) or not raw:
        return Outcome("bad_payload", status=status, detail=f"json {type(raw).__name__} len={len(raw) if hasattr(raw, '__len__') else '?'}")
    return Outcome("ok", raw=raw, status=status)


def quote_fingerprint(data: dict) -> str:
    """Hash of the meaningful quote content; technical timestamps excluded
    (fetched_at, now_time, and the VN saved_at/local_time)."""
    viet = {k: v for k, v in (data.get("vietnam") or {}).items() if k not in NON_MEANINGFUL_VN_FIELDS}
    core = {
        "robusta": data.get("robusta"), "arabica": data.get("arabica"), "vietnam": viet,
        "spreads": data.get("spreads"), "arb_ratio": data.get("arb_ratio"), "equities": data.get("equities"),
    }
    return hashlib.sha256(json.dumps(core, sort_keys=True, default=str).encode()).hexdigest()[:16]


def vn_fingerprint(viet: dict) -> str:
    core = {k: v for k, v in viet.items() if k not in NON_MEANINGFUL_VN_FIELDS}
    return hashlib.sha256(json.dumps(core, sort_keys=True, default=str).encode()).hexdigest()[:16]


VN_DATED_TTL_S = 21 * 86400


def vn_quote_date(local_time: str | None, now: datetime) -> str | None:
    """The VN trading date of a quote, from acaphe's `local_time` ("HH:MM
    DD/MM", Vietnam time, no year). The year is the one that puts the date
    on or before today in Ho Chi Minh City (a 31/12 quote read on 2 Jan is
    last year's). None when the stamp is missing or unparseable."""
    try:
        dd, mm = (int(x) for x in str(local_time).split()[1].split("/"))
    except (IndexError, ValueError):
        return None
    today = now.astimezone(sched.HO_CHI_MINH).date()
    for year in (today.year, today.year - 1, today.year - 4):
        try:
            d = date(year, mm, dd)
        except ValueError:
            continue
        if d <= today:
            return d.isoformat()
    return None


def next_backoff(previous_s: float, base_s: float, cap_s: float, rng: random.Random | None = None) -> float:
    """Capped exponential backoff with +/-20% jitter."""
    nxt = min(cap_s, max(base_s, previous_s * 2 if previous_s else base_s))
    return nxt * (0.8 + 0.4 * (rng or random).random())


# ── Upstash REST client ───────────────────────────────────────────────────────

# SET the value only if its seq is newer than the stored one: an older
# snapshot can never overwrite a newer one, whoever sends it.
SEQ_GUARDED_SET = """
local cur = tonumber(redis.call('GET', KEYS[2]) or '0')
local new = tonumber(ARGV[2])
if new <= cur then return 0 end
redis.call('SET', KEYS[1], ARGV[1])
redis.call('SET', KEYS[2], ARGV[2])
return 1
"""

LEASE = """
local cur = redis.call('GET', KEYS[1])
if cur == false or cur == ARGV[1] then
  redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
  return 1
end
return 0
"""

LEASE_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""


class Upstash:
    def __init__(self, url: str, token: str, session: requests.Session | None = None, timeout: float = 5.0):
        self.url = url.rstrip("/")
        self.token = token
        self.s = session or requests.Session()
        self.timeout = timeout
        self.commands = 0
        self.bytes_out = 0

    @property
    def configured(self) -> bool:
        return bool(self.url and self.token)

    def cmd(self, *args):
        body = json.dumps([str(a) for a in args], ensure_ascii=False)
        self.commands += 1
        self.bytes_out += len(body.encode())
        r = self.s.post(self.url, data=body.encode(), timeout=self.timeout,
                        headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        r.raise_for_status()
        out = r.json()
        if "error" in out:
            raise RuntimeError(f"upstash error: {out['error']}")
        return out.get("result")

    def get_json(self, key: str):
        v = self.cmd("GET", key)
        if not v:
            return None
        return json.loads(v) if isinstance(v, str) else v


# ── The worker ────────────────────────────────────────────────────────────────

class AcapheWorker:
    def __init__(self, cfg: Config, redis: Upstash, http: requests.Session | None = None,
                 login=None, clock=time.time, sleeper=None, rng: random.Random | None = None,
                 book_http: requests.Session | None = None):
        self.cfg = cfg
        self.r = redis
        self.http = http or self._new_http()
        self._login_fn = login or self._playwright_login
        self.clock = clock
        self.stop = threading.Event()
        self._sleep = sleeper or (lambda s: self.stop.wait(s))
        self.rng = rng or random.Random()
        p = cfg.key_prefix
        self.k_live, self.k_live_seq = f"{p}{ap.REDIS_KEY}", f"{p}{ap.REDIS_KEY}:seq"
        self.k_vn, self.k_vn_alert = f"{p}vietnam_last", f"{p}{ap.VN_ALERT_KEY}"
        self.k_hb, self.k_lease = f"{p}acaphe_worker_heartbeat", f"{p}acaphe_writer_lease"
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self.cookie_file = cfg.state_dir / "cookies.json"
        self.last_good_file = cfg.state_dir / "last_good.json"
        self.status_file = cfg.state_dir / "status.json"
        self.session_file = cfg.state_dir / "session.json"    # login time + last good poll
        self.schedule_file = cfg.state_dir / "schedule.json"  # scheduled reads already done
        # schedule
        self.phase: sched.Phase | None = None
        self.reads_done: set[str] = set()
        self._logged_wake: datetime | None = None
        # session + counters
        self.cookies: dict | None = None
        # True while the cookies are the ones restored from a previous run:
        # acaphe may end that session at any moment (its ~30 min lifetime runs
        # from a login this process never saw), so a rejection is an expiry.
        self.session_inherited = False
        self.session_started_at: float | None = None
        self.session_ok_polls = 0
        self.last_ok_ts = 0.0
        self.last_login_at = 0.0
        self.login_failures = 0
        self.backoff_s = 0.0
        self.consecutive_failures = 0
        self.lease_held = False
        self.seq_guard = True
        self.state = "starting"
        self.stats = {"polls": 0, "ok": 0, "logins": 0, "session_rejections": 0, "takeovers": 0, "expiries": 0,
                      "session_refreshes": 0, "publishes": 0,
                      "refreshes": 0, "vn_publishes": 0, "degraded": 0, "bytes_in": 0,
                      "book_ticks": 0, "book_tick_failures": 0,
                      "failures": {}, "session_lifetimes_s": []}
        self.latency_ms: list[float] = []
        # publication state
        self.last_fp: str | None = None
        self.last_change_at: str | None = None
        self.last_publish_ts = 0.0
        self.last_fetch_ok_at: str | None = None
        self.last_published_at: str | None = None
        self.last_e2e_ms: float | None = None
        self.vn_quote_date: str | None = None   # VN trading date of the last VN quote read
        self.vn_cache: dict | None = None
        self.vn_cache_ts = 0.0
        self.vn_last_fp: str | None = None
        self.vn_last_pub_ts = 0.0
        self.vn_check_ts = 0.0
        self.vn_db_day: str | None = None
        self.hb_ts = 0.0
        self.raw_ts = 0.0
        self.book_http = book_http
        self.book_tick_ts = 0.0
        self._restore_state()

    # ── setup / persistence ──────────────────────────────────────────────────
    @staticmethod
    def _new_http() -> requests.Session:
        s = requests.Session()
        s.headers.update(ap.HEADERS)
        s.mount("https://", requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=1, max_retries=0))
        return s

    def _restore_state(self) -> None:
        try:
            if self.cookie_file.exists():
                self.cookies = json.loads(self.cookie_file.read_text())
                self.http.cookies.update(self.cookies)
                self.session_inherited = True
                self.session_started_at = self.clock()
                if self.session_file.exists():
                    meta = json.loads(self.session_file.read_text())
                    # The real login time, so the max-age renewal still fires
                    # on schedule after a restart (it used to restart at 0).
                    self.session_started_at = float(meta.get("login_at") or self.session_started_at)
                    self.last_ok_ts = float(meta.get("last_ok_at") or 0.0)
        except Exception as e:  # noqa: BLE001
            log("state_restore_failed", "warning", what="cookies", error=repr(e))
        try:
            if self.schedule_file.exists():
                self.reads_done = set(json.loads(self.schedule_file.read_text()).get("done") or [])
        except Exception as e:  # noqa: BLE001
            log("state_restore_failed", "warning", what="schedule", error=repr(e))
        try:
            if self.last_good_file.exists():
                lg = json.loads(self.last_good_file.read_text())
                self.last_fp = lg.get("fingerprint")
                self.last_change_at = lg.get("data", {}).get("last_change_at")
        except Exception as e:  # noqa: BLE001
            log("state_restore_failed", "warning", what="last_good", error=repr(e))

    def _write_private(self, path: Path, obj) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, default=str))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    def _write_session_meta(self) -> None:
        self._write_private(self.session_file, {"login_at": self.session_started_at, "last_ok_at": self.last_ok_ts})

    # ── session ──────────────────────────────────────────────────────────────
    def _playwright_login(self) -> dict:
        import asyncio
        return asyncio.run(ap.playwright_login())

    def login(self) -> bool:
        now = self.clock()
        wait = self.cfg.min_relogin_interval_s - (now - self.last_login_at)
        if self.last_login_at and wait > 0:
            log("login_deferred", wait_s=round(wait, 1))
            return False
        self.last_login_at = now
        if self.session_started_at:
            self.stats["session_lifetimes_s"] = (self.stats["session_lifetimes_s"] + [round(now - self.session_started_at)])[-50:]
        try:
            cookies = self._login_fn()
        except Exception as e:  # noqa: BLE001
            self.login_failures += 1
            log("login_failed", "error", attempt=self.login_failures, error=repr(e)[:300])
            return False
        self.stats["logins"] += 1
        self.cookies = cookies
        self.http.cookies.clear()
        self.http.cookies.update(cookies)
        self.session_started_at = now
        self.session_ok_polls = 0
        self.session_inherited = False
        self._write_private(self.cookie_file, cookies)
        self._write_session_meta()
        log("login_ok", cookie_names=sorted(cookies.keys()), logins_total=self.stats["logins"])
        return True

    # ── one poll ─────────────────────────────────────────────────────────────
    def fetch(self) -> Outcome:
        url = f"{ap.API_URL}{int(self.clock() * 1000)}"
        t0 = time.perf_counter()
        try:
            resp = self.http.get(url, timeout=(self.cfg.connect_timeout_s, self.cfg.read_timeout_s))
        except requests.RequestException as e:
            return Outcome("network", detail=type(e).__name__ + ": " + str(e)[:150])
        ms = (time.perf_counter() - t0) * 1000
        self.latency_ms = (self.latency_ms + [ms])[-500:]
        self.stats["bytes_in"] += len(resp.content or b"")
        out = classify_response(resp.status_code, dict(resp.headers), resp.text)
        if resp.cookies:
            # acaphe may rotate cookies; keep the jar current on disk.
            self.cookies = requests.utils.dict_from_cookiejar(self.http.cookies)
            self._write_private(self.cookie_file, self.cookies)
        return out

    def poll_once(self) -> float:
        """One iteration. Returns the delay before the next one."""
        now_ts = self.clock()
        now = datetime.fromtimestamp(now_ts, UTC)
        ph = sched.phase_at(now, self.reads_done, self.cfg.scheduled_read_grace_s)
        if ph.mode == sched.SLEEPING:
            return self._sleep_until(ph, now_ts)
        if self.phase is None or self.phase.mode == sched.SLEEPING or self.phase.key != ph.key:
            log("wake", phase=ph.mode, read=ph.key, until_utc=ph.until.isoformat() if ph.until else None)
        self.phase = ph
        interval = self.cfg.interval_s

        dead_after = self.cfg.session_dead_after_idle_s
        if self.cookies and self.last_ok_ts and dead_after > 0 and now_ts - self.last_ok_ts >= dead_after:
            # Unused longer than acaphe's idle timeout (after a night's
            # silence, a long backoff, a restart): the session is dead. Log in
            # directly rather than spend a request on a certain refusal.
            log("session_dropped_idle", idle_s=round(now_ts - self.last_ok_ts))
            self.cookies = None

        max_age = self.cfg.session_max_age_s
        if (self.cookies and max_age > 0 and self.session_started_at
                and now_ts - self.session_started_at >= max_age):
            # Renew before acaphe ends the session. On a failed or deferred
            # login the old cookies stay, so the poll below still runs.
            self.stats["session_refreshes"] += 1
            log("session_refresh", session_age_s=round(now_ts - self.session_started_at),
                ok_polls_in_session=self.session_ok_polls)
            self.login()

        if not self.cookies and not self.login():
            return self._fail("login", base=self.cfg.min_relogin_interval_s)

        self.stats["polls"] += 1
        t_fetch = time.perf_counter()
        out = self.fetch()
        if out.kind == "auth":
            self.stats["session_rejections"] += 1
            age = round(now_ts - self.session_started_at) if self.session_started_at else None
            log("session_rejected", "warning", session_age_s=age, ok_polls_in_session=self.session_ok_polls,
                status=out.status)
            inherited = self.session_inherited
            self.cookies = None  # next iteration logs in (subject to min spacing)
            self.state = "reauth"
            if self.session_ok_polls == 0 and self.stats["logins"] and age is not None and age < 60:
                # Rejected straight after a fresh login: credentials/account,
                # not an expired session. Back off hard instead of looping.
                self.state = "auth_failed"
                return self._fail("auth_after_login", base=300)
            gap = now_ts - self.last_ok_ts if self.last_ok_ts else None
            expired = (inherited
                       or (max_age > 0 and (age is None or age >= max_age))
                       or (gap is not None and self.cfg.session_idle_expiry_s > 0
                           and gap > self.cfg.session_idle_expiry_s))
            if expired and (self.session_ok_polls > 0 or inherited):
                # acaphe ended the session itself (lifetime or idle timeout),
                # or it is the previous run's session, whose real age this
                # process cannot know (2026-12-21 11:31 UTC: one minute after
                # a restart, that expiry was read as a takeover and cost a
                # 90 s yield). Nobody to yield to: log back in straight away.
                self.stats["expiries"] += 1
                log("session_expired", session_age_s=age, since_last_ok_s=None if gap is None else round(gap),
                    inherited=inherited)
                return min(interval, 5.0)
            if self.session_ok_polls > 0 and self.cfg.yield_on_takeover_s > 0:
                # A session that worked was taken over by another login.
                self.stats["takeovers"] += 1
                log("session_taken_over", yield_s=self.cfg.yield_on_takeover_s)
                return self.cfg.yield_on_takeover_s
            return min(interval, 5.0)
        if out.kind != "ok":
            base = {"rate_limited": 60, "forbidden": 300}.get(out.kind, max(interval, 5))
            if out.kind == "rate_limited" and out.retry_after_s:
                base = max(base, out.retry_after_s)
            log("fetch_failed", "warning", kind=out.kind, status=out.status, detail=out.detail)
            return self._fail(out.kind, base=base)

        self.session_ok_polls += 1
        self.last_ok_ts = now_ts
        self._write_session_meta()
        self.consecutive_failures = 0
        self.backoff_s = 0.0
        self.login_failures = 0
        self.stats["ok"] += 1
        self.last_fetch_ok_at = now.isoformat()
        self._maybe_capture_raw(out.raw, now_ts)

        data = ap.transform(out.raw)
        data["fetched_at"] = now.isoformat()
        self._handle_vn(data, now, now_ts)
        status, reasons = ap.classify(data)
        data["status"] = status
        if status != "healthy":
            self.stats["degraded"] += 1
            self.state = "degraded"
            log("payload_degraded", "warning", reasons=reasons)
        elif ph.mode == sched.ACTIVE:
            self.state = "live"
            self._maybe_publish(data, now, now_ts, t_fetch)
        elif ph.mode == sched.CLOSE_READ:
            # The day's closing snapshot: written even if unchanged, since its
            # fetched_at is a real read (the old 60 s refresh is not).
            self._maybe_publish(data, now, now_ts, t_fetch, force=True)
        if ph.mode == sched.ACTIVE:
            return interval
        # One answered read completes the event, degraded or not: a degraded
        # payload is never published (the last good one stays), and retrying
        # it every 30 s for an hour would turn one read into a hundred.
        # The 11:00 VN read only feeds vietnam_last (above), as the old VN
        # window did: live_quotes keeps the previous close's snapshot.
        done = {ph.key}
        vn_today = now.astimezone(sched.HO_CHI_MINH).date().isoformat()
        fresh_vn = self.vn_quote_date == vn_today
        if ph.mode == sched.VN_READ_MODE and fresh_vn:
            # Today's VN quote is in: the 14:00 VN recheck is not needed.
            done.add(sched.read_key(now.date(), sched.VN_RECHECK_MODE))
        self.vn_quote_date = None   # judged per read, never carried over
        self.reads_done = set(sorted(self.reads_done | done)[-30:])
        self._write_private(self.schedule_file, {"done": sorted(self.reads_done)})
        log("scheduled_read_done", read=ph.key, status=status, vn_quote_today=fresh_vn,
            vn_bids=bool((data.get("vietnam") or {}).get("bmt_bid") or (data.get("vietnam") or {}).get("hcm_bid")))
        return self._sleep_until(sched.phase_at(now, self.reads_done, self.cfg.scheduled_read_grace_s), now_ts)

    def _sleep_until(self, ph: sched.Phase, now_ts: float) -> float:
        """Silent until the next scheduled event: no request, no login, no
        re-publish. The heartbeat keeps running (state `sleeping`,
        `next_wake_utc`), so silence is never mistaken for a dead worker."""
        if ph.mode != sched.SLEEPING:
            return 1.0  # another event is already due (back-to-back reads)
        self.phase = ph
        self.state = "sleeping"
        if ph.next_wake != self._logged_wake:
            self._logged_wake = ph.next_wake
            log("sleeping", next_wake_utc=ph.next_wake.isoformat(), next_event=ph.next_event)
        return max(1.0, ph.next_wake.timestamp() - now_ts)

    def _fail(self, kind: str, base: float) -> float:
        self.consecutive_failures += 1
        self.stats["failures"][kind] = self.stats["failures"].get(kind, 0) + 1
        self.backoff_s = next_backoff(self.backoff_s, base, self.cfg.max_backoff_s, self.rng)
        if self.state not in ("auth_failed",):
            self.state = "backoff"
        log("backoff", "warning", kind=kind, delay_s=round(self.backoff_s, 1),
            consecutive_failures=self.consecutive_failures)
        return self.backoff_s

    # ── publication ──────────────────────────────────────────────────────────
    def _maybe_publish(self, data: dict, now: datetime, now_ts: float, t_fetch: float, force: bool = False) -> None:
        fp = quote_fingerprint(data)
        changed = fp != self.last_fp
        since = now_ts - self.last_publish_ts
        if changed:
            if since < self.cfg.min_publish_interval_s and not force:
                return
            self.last_change_at = now.isoformat()
        elif since < self.cfg.refresh_unchanged_s and not force:
            return
        if not (self.cfg.publish and self.lease_held and self.r.configured):
            self.last_fp = fp
            return
        data["last_change_at"] = self.last_change_at
        data["published_at"] = datetime.now(UTC).isoformat()
        data["seq"] = int(now_ts * 1000)
        data["engine"] = {"name": ENGINE, "worker": self.cfg.worker_id, "interval_s": self.cfg.interval_s}
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        try:
            if self.seq_guard:
                try:
                    ok = self.r.cmd("EVAL", SEQ_GUARDED_SET, 2, self.k_live, self.k_live_seq, payload, data["seq"])
                except RuntimeError as e:
                    log("seq_guard_unavailable", "warning", error=str(e)[:200])
                    self.seq_guard = False
                    ok = self.r.cmd("SET", self.k_live, payload)
            else:
                ok = self.r.cmd("SET", self.k_live, payload)
        except Exception as e:  # noqa: BLE001
            log("redis_publish_failed", "error", error=repr(e)[:200])
            return
        if ok in (0, "0"):
            log("publish_rejected_out_of_order", "warning", seq=data["seq"])
            return
        self.last_fp = fp
        self.last_publish_ts = now_ts
        self.last_published_at = data["published_at"]
        self.last_e2e_ms = round((time.perf_counter() - t_fetch) * 1000, 1)
        self.stats["publishes" if changed else "refreshes"] += 1
        self._write_private(self.last_good_file, {"fingerprint": fp, "data": data})
        if changed:
            rc, kc = (data.get("robusta") or [{}])[0], (data.get("arabica") or [{}])[0]
            log("published", seq=data["seq"], changed=True, now_time=data.get("now_time"),
                rc_last=rc.get("last"), kc_last=kc.get("last"), e2e_ms=self.last_e2e_ms, bytes=len(payload))
            self._tick_book(now_ts)

    def _tick_book(self, now_ts: float) -> None:
        """Ask 619 to evaluate the trade book's working fixation orders now.

        Called after a publish whose quotes changed: an unchanged re-publish
        cannot touch an order the previous tick did not. Never raises, never
        logs the URL or the token (status code or exception type only), and
        never ticks from a shadow run, whose quotes are not the ones 619 reads.
        """
        c = self.cfg
        if not (c.book_tick_url and c.book_tick_token) or c.key_prefix:
            return
        if self.book_tick_ts and now_ts - self.book_tick_ts < c.book_tick_min_interval_s:
            return
        self.book_tick_ts = now_ts
        if self.book_http is None:
            self.book_http = requests.Session()
        try:
            r = self.book_http.post(c.book_tick_url, headers={"Authorization": f"Bearer {c.book_tick_token}"},
                                    timeout=(c.connect_timeout_s, c.book_tick_timeout_s))
        except Exception as e:  # noqa: BLE001 - a book tick must never stop the feed
            self.stats["book_tick_failures"] += 1
            log("book_tick_failed", "warning", error=type(e).__name__)
            return
        if not r.ok:
            self.stats["book_tick_failures"] += 1
            log("book_tick_failed", "warning", http_status=r.status_code)
            return
        self.stats["book_ticks"] += 1

    # ── Vietnam physical prices ──────────────────────────────────────────────
    def _handle_vn(self, data: dict, now: datetime, now_ts: float) -> None:
        viet = data.get("vietnam") or {}
        if viet.get("bmt_bid") or viet.get("hcm_bid"):
            qdate = vn_quote_date(viet.get("local_time"), now)
            self.vn_quote_date = qdate
            fp = vn_fingerprint(viet) + (qdate or "")   # a new day's quote is a change even at equal prices
            snapshot = {**viet, "saved_at": data["fetched_at"]}
            vn_changed = fp != self.vn_last_fp
            if vn_changed or now_ts - self.vn_last_pub_ts >= self.cfg.vn_refresh_s:
                if self.cfg.publish and self.lease_held and self.r.configured:
                    try:
                        body = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
                        self.r.cmd("SET", self.k_vn, body)
                        # One key per VN trading date (TTL 21 days): 619's
                        # 2.04 persists every date it has not stored yet, so
                        # a day its once-a-day sample misses is no longer lost
                        # when the next quote overwrites vietnam_last.
                        if qdate:
                            self.r.cmd("SET", f"{self.k_vn}:{qdate}", body, "EX", VN_DATED_TTL_S)
                        self.vn_last_fp, self.vn_last_pub_ts = fp, now_ts
                        self.stats["vn_publishes"] += 1
                        log("vn_published", bmt_bid=viet.get("bmt_bid"), hcm_bid=viet.get("hcm_bid"),
                            usd_vnd=viet.get("usd_vnd"), quote_date=qdate, changed=vn_changed)
                    except Exception as e:  # noqa: BLE001
                        log("redis_vn_publish_failed", "error", error=repr(e)[:200])
                self.vn_cache, self.vn_cache_ts = snapshot, now_ts
            day = now.date().isoformat()
            if ap.DATABASE_URL and self.vn_db_day != day and not self.cfg.key_prefix:
                ap._save_vn_prices_to_db(viet, data["fetched_at"])
                self.vn_db_day = day
            return
        # VN absent: inject the last-known snapshot (cached; re-read every 10 min,
        # not every tick, to keep Redis traffic flat at high polling rates).
        if (self.vn_cache is None or now_ts - self.vn_cache_ts > 600) and self.r.configured:
            try:
                self.vn_cache, self.vn_cache_ts = self.r.get_json(self.k_vn), now_ts
            except Exception as e:  # noqa: BLE001
                log("redis_get_failed", "warning", key=self.k_vn, error=repr(e)[:200])
        if self.vn_cache:
            data["vietnam"] = self.vn_cache
        if now_ts - self.vn_check_ts >= self.cfg.vn_check_s:
            self.vn_check_ts = now_ts
            self._vn_stale_check(now)

    def _vn_stale_check(self, now: datetime) -> None:
        marker = None
        if self.r.configured:
            try:
                marker = self.r.get_json(self.k_vn_alert)
            except Exception:  # noqa: BLE001 - fail toward alerting, as the poller does
                marker = None
        alerted_on = marker.get("date") if isinstance(marker, dict) else None
        verdict = ap._vn_absent_alert(self.vn_cache, now, alerted_on)
        if verdict != "error":
            return
        log("vn_stale", "error", saved_at=(self.vn_cache or {}).get("saved_at"))
        if self.r.configured and self.cfg.publish:
            try:
                self.r.cmd("SET", self.k_vn_alert, json.dumps({"date": now.date().isoformat(),
                           "saved_at": (self.vn_cache or {}).get("saved_at")}), "EX", ap.VN_ALERT_TTL_S)
            except Exception as e:  # noqa: BLE001
                log("redis_marker_failed", "warning", error=repr(e)[:200])
        self._alert(f"Acaphe worker: vietnam_last is stale (saved_at {(self.vn_cache or {}).get('saved_at')}) "
                    "and acaphe served no VN bids: a whole VN window passed with no VN prices.")

    def _alert(self, text: str) -> None:
        if not self.cfg.alerts:
            return
        try:
            from telegram.sender import send_checked
            send_checked(text, topic="ops", parse_mode=None, tag="acaphe-worker")
        except Exception as e:  # noqa: BLE001
            log("alert_failed", "warning", error=repr(e)[:200])

    def _maybe_capture_raw(self, raw: list, now_ts: float) -> None:
        """Private raw samples for format investigation (now_time, timelife,
        TimeV, whenldclose...). Stays in the 0700 state dir on the VPS."""
        if self.cfg.capture_raw_every_s <= 0 or now_ts - self.raw_ts < self.cfg.capture_raw_every_s:
            return
        self.raw_ts = now_ts
        d = self.cfg.state_dir / "raw_samples"
        d.mkdir(exist_ok=True)
        self._write_private(d / f"{int(now_ts)}.json", raw)
        samples = sorted(d.glob("*.json"))
        for old in samples[:-200]:
            old.unlink(missing_ok=True)

    # ── lease + heartbeat ────────────────────────────────────────────────────
    def renew_lease(self) -> None:
        if not (self.cfg.publish and self.r.configured):
            self.lease_held = False
            return
        try:
            got = self.r.cmd("EVAL", LEASE, 1, self.k_lease, self.cfg.worker_id, int(self.cfg.lease_ttl_s))
            held = got in (1, "1")
        except Exception as e:  # noqa: BLE001
            log("lease_renew_failed", "warning", error=repr(e)[:200])
            return  # keep the previous state; the TTL bounds any split-brain to lease_ttl_s
        if held != self.lease_held:
            log("lease_acquired" if held else "lease_held_elsewhere", "info" if held else "warning",
                key=self.k_lease)
        self.lease_held = held
        if not held:
            self.state = "standby"

    def heartbeat(self, force: bool = False, final_state: str | None = None) -> None:
        now_ts = self.clock()
        if not force and now_ts - self.hb_ts < self.cfg.heartbeat_s:
            return
        self.hb_ts = now_ts
        if final_state is None:
            self.renew_lease()
        lat = sorted(self.latency_ms)
        hb = {
            "ts": datetime.fromtimestamp(now_ts, UTC).isoformat(), "engine": ENGINE,
            "worker": self.cfg.worker_id, "state": final_state or self.state,
            "lease_held": self.lease_held, "interval_s": self.cfg.interval_s,
            "phase": self.phase.mode if self.phase else None,
            "next_wake_utc": self.phase.next_wake.isoformat() if self.phase and self.phase.next_wake else None,
            "next_event": self.phase.next_event if self.phase else None,
            "last_fetch_ok_at": self.last_fetch_ok_at, "last_change_at": self.last_change_at,
            "last_published_at": self.last_published_at, "last_e2e_ms": self.last_e2e_ms,
            "consecutive_failures": self.consecutive_failures, "backoff_s": round(self.backoff_s, 1),
            "session_age_s": round(now_ts - self.session_started_at) if self.session_started_at else None,
            "latency_ms_p50": round(lat[len(lat) // 2], 1) if lat else None,
            "latency_ms_p95": round(lat[int(len(lat) * 0.95) - 1], 1) if len(lat) >= 20 else None,
            "redis_commands": self.r.commands, "redis_bytes_out": self.r.bytes_out,
            **{k: v for k, v in self.stats.items() if k != "session_lifetimes_s"},
            "session_lifetimes_s": self.stats["session_lifetimes_s"][-10:],
        }
        self._write_private(self.status_file, hb)
        if self.r.configured and self.cfg.publish:
            try:
                ttl = int(max(180, self.cfg.heartbeat_s * 4))
                self.r.cmd("SET", self.k_hb, json.dumps(hb, separators=(",", ":")), "EX", ttl)
            except Exception as e:  # noqa: BLE001
                log("heartbeat_failed", "warning", error=repr(e)[:200])
        log("heartbeat", **{k: hb[k] for k in ("state", "next_wake_utc", "lease_held", "polls", "ok", "logins", "publishes",
                                              "refreshes", "book_ticks", "book_tick_failures", "session_age_s",
                                              "latency_ms_p50", "redis_commands")})

    # ── main loop ────────────────────────────────────────────────────────────
    def run(self) -> int:
        log("worker_start", engine=ENGINE, worker=self.cfg.worker_id, prefix=self.cfg.key_prefix or "(production)",
            interval_s=self.cfg.interval_s, publish=self.cfg.publish, redis=self.r.configured,
            session_restored=bool(self.cookies))
        self.heartbeat(force=True)
        while not self.stop.is_set():
            started = self.clock()
            try:
                delay = self.poll_once()
            except Exception as e:  # noqa: BLE001 - the loop must survive anything
                log("iteration_crashed", "error", error=repr(e)[:300])
                delay = self._fail("crash", base=30)
            self.heartbeat()
            self._wait_until(started + delay)
        self.shutdown()
        return 0

    def _wait_until(self, deadline: float) -> None:
        """Fixed-rate scheduling without overlap: the next request starts
        `delay` after this one started, or immediately if it ran long.

        Long waits (idle 300 s, backoff up to 900 s) are cut into slices of
        at most `heartbeat_s` with a heartbeat after each, so the heartbeat
        key (TTL 180 s) and the lease (90 s) never lapse between polls: a
        quiet night must read as "closed", not "disconnected"."""
        while not self.stop.is_set():
            remaining = deadline - self.clock()
            if remaining <= 0:
                return
            self._sleep(min(remaining, self.cfg.heartbeat_s))
            if self.clock() < deadline:
                self.heartbeat()

    def shutdown(self) -> None:
        log("worker_stop", polls=self.stats["polls"], logins=self.stats["logins"])
        if self.cookies:
            self._write_private(self.cookie_file, self.cookies)
        self.heartbeat(force=True, final_state="stopped")
        if self.lease_held and self.r.configured:
            try:
                self.r.cmd("EVAL", LEASE_RELEASE, 1, self.k_lease, self.cfg.worker_id)
            except Exception:  # noqa: BLE001
                pass


class SingleInstance:
    """Exclusive, non-blocking lock on a file in the state dir (POSIX)."""

    def __init__(self, path: Path):
        self.path = path
        self.fh = None

    def __enter__(self):
        import fcntl
        self.fh = open(self.path, "w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("already_running", "error", lock=str(self.path))
            sys.exit(3)
        self.fh.write(str(os.getpid()))
        self.fh.flush()
        return self

    def __exit__(self, *exc):
        self.fh.close()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    cfg = Config.from_env()
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg.state_dir, 0o700)
    redis = Upstash(ap.UPSTASH_URL, ap.UPSTASH_TOKEN)
    if not redis.configured:
        log("redis_not_configured", "warning", note="running without publishing")
    retired = [k for k in RETIRED_ENV if os.environ.get(k)]
    if retired:
        log("config_ignored", "warning", keys=retired, note="the schedule is acaphe_schedule's (exchange hours)")
    with SingleInstance(cfg.state_dir / "worker.lock"):
        w = AcapheWorker(cfg, redis)
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: w.stop.set())
        return w.run()


if __name__ == "__main__":
    sys.exit(main())
