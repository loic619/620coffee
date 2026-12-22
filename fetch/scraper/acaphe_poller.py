"""
acaphe_poller.py — poll iquote.php, write cleaned JSON to a scratch directory
and push it to Redis.

PORTED TO 620 — this file is kept in step with 619's copy
(backend/scraper/acaphe_poller.py), and its code differs from it in three places
only, each marked `PORTED TO 620` below:

  1. path anchors — ACAPHE_STAGE, OUTPUT and VIETNAM_LAST point at a per-run
     scratch directory here; 619 writes into its frontend's public data
     directory. That also costs the `timedelta` in the datetime import line.
  2. the no-VN alert (VN_MAX_AGE_H and its helpers, register #262), which
     fails a --once tick when vietnam_last goes stale.
  3. COOKIE_TTL_S = 150 (was 12 h), the measured acaphe session lifetime.
     A fix, not a 620 particularity: 619's copy should take the same value,
     and then this item goes away.

Prose (this docstring, comments) is not held identical. Redis is the live path
for both repositories, so any other code difference is drift: port it, or name
it here. 619's check_620_fetch_parity.py reports drift in this file.

Usage (from repo root):
    python fetch/scraper/acaphe_poller.py              # persistent loop
    python -m scraper.acaphe_poller --once             # one tick (CI cron)

Two things are worth knowing before changing this file.

Only the LOGIN needs a browser; the quotes themselves come over plain HTTP
with the resulting cookies. Those cookies are cached in Redis (see
get_cookies), but only for COOKIE_TTL_S = 150 s, because acaphe kills the
session itself within about 3-4 minutes. Ticks are 15-20 minutes apart, so in
practice nearly every --once tick logs in: the cache only spares the browser
when two ticks land within 150 s of each other. A browser starts on a cache
miss, or once when cached cookies are rejected.

A successful fetch is not the same as usable data. acaphe answers HTTP 200
with an empty or unpriced payload often enough that publishing whatever parsed
would blank the live panel — and refresh the key's timestamp, hiding the
outage from the 1.8 freshness checker. classify() gates the publish: degraded
payloads are logged and the last good snapshot is left in place.
"""

import asyncio
import json
import os
import re
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import requests

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# PORTED TO 620 — path anchors. 619 writes these into frontend/public/data,
# where its panel reads them as a last-resort fallback behind Redis. 620 has no
# frontend, and these quotes come from a LOGIN-GATED source, so they are not
# committed to this public repository: they are per-run scratch that dies with
# the runner. The live path is the Upstash push, which is unchanged. See
# docs/ACAPHE.md for what that costs and what it does not.
ACAPHE_STAGE  = Path(os.environ.get(
    "ACAPHE_STAGE_DIR", Path(__file__).parents[2] / "_stage" / "acaphe")).resolve()
ACAPHE_STAGE.mkdir(parents=True, exist_ok=True)
OUTPUT        = ACAPHE_STAGE / "acaphe_live.json"
VIETNAM_LAST  = ACAPHE_STAGE / "vietnam_last.json"
UPSTASH_URL   = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
REDIS_KEY     = "live_quotes"
# Session jar, cached so Playwright is not launched on every tick. Stored in
# Upstash (token-gated, not public like this repo).
#
# PORTED TO 620 — the TTL is acaphe's session lifetime, not a convenience.
# acaphe expires its SSID session server-side minutes after login. Across 620's
# 400 poll runs of 2026-11-18..27, a cached jar was accepted at ages up to
# 2.9 min (6 runs) and refused with "No Permission" from 4.2 min on (391 runs).
# It is not bound to the runner: a jar written from westus3 was accepted from
# eastus 2.2 min later (runs 46046252400 -> 46046541266). Ticks are 15-20 min
# apart, so the old 12 h TTL made almost every tick read a dead jar, send a
# doomed request, print an ERROR, and log in anyway. 150 s takes the jar out of
# Redis before acaphe kills it: a later tick finds no jar and logs in directly,
# and the rare tick inside the window (a cron-job.org dispatch and a GitHub
# schedule a couple of minutes apart) still skips the browser. A refusal inside
# the window is still replaced once, by the relogin in main().
COOKIE_KEY    = "acaphe_cookies"
COOKIE_TTL_S  = 150
DATABASE_URL  = os.environ.get("DATABASE_URL", "")

# VN-only mode, set by the 01:00-04:00 UTC cron block in poll-acaphe-quotes.yml.
# Those ticks exist purely to catch the Vietnamese morning, when acaphe publishes
# the Dak Lak / HCM bid-offer and the R2 FOB differential. London and New York
# are both closed at that hour, so the futures half of the payload is off-session
# — pushing it to the `live_quotes` key would overwrite a good snapshot with an
# out-of-session one and refresh its timestamp, which would also blind the 1.8
# freshness checker to a genuinely dead feed. In this mode we still write the VN
# snapshot (file + `vietnam_last` Redis key + DB) and skip only the live_quotes
# push.
VN_ONLY       = os.environ.get("ACAPHE_VN_ONLY", "").lower() in ("1", "true", "yes")

# The trade book's fixation orders (frontend/lib/book) are evaluated against
# live_quotes. After each healthy push the poller nudges the site to evaluate
# them now: POST BOOK_TICK_URL (https://<site>/api/watch/book/tick) with
# Bearer BOOK_TICK_TOKEN. Both unset = no call (the orders are then evaluated
# whenever the book is read). The token is the tick route's own, not the
# watch's, and the answer is counts only. Neither URL nor token is ever printed.
BOOK_TICK_URL   = os.environ.get("BOOK_TICK_URL", "")
BOOK_TICK_TOKEN = os.environ.get("BOOK_TICK_TOKEN", "")


def _tick_book() -> None:
    """Ask the site to evaluate working fixation orders. Never raises."""
    if not BOOK_TICK_URL or not BOOK_TICK_TOKEN:
        return
    try:
        r = requests.post(
            BOOK_TICK_URL,
            headers={"Authorization": f"Bearer {BOOK_TICK_TOKEN}"},
            timeout=5,
        )
        if not r.ok:
            print(f"[acaphe][book] tick answered HTTP {r.status_code}")
    except Exception as exc:
        print(f"[acaphe][book] tick failed: {type(exc).__name__}")


def _push_redis(data: dict, key: str = REDIS_KEY, ttl_s: int | None = None) -> None:
    """Push data to Upstash Redis via REST API. Silent no-op if not configured.

    `ttl_s` sets an expiry (Redis SET ... EX). Used for the cookie jar so a
    session credential cannot outlive its usefulness in the store.
    """
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return
    try:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        cmd = ["SET", key, payload]
        if ttl_s:
            cmd += ["EX", str(int(ttl_s))]
        resp = requests.post(
            UPSTASH_URL,
            headers={
                "Authorization": f"Bearer {UPSTASH_TOKEN}",
                "Content-Type":  "application/json",
            },
            json=cmd,
            timeout=5,
        )
        resp.raise_for_status()
    except Exception as exc:
        print(f"[acaphe][redis] push failed ({key}): {exc}")


def _get_redis(key: str):
    """Read a JSON value back from Upstash. None when unset/unreachable."""
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return None
    try:
        r = requests.get(
            f"{UPSTASH_URL}/get/{key}",
            headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
            timeout=5,
        )
        if not r.ok:
            return None
        result = r.json().get("result")
        if not result:
            return None
        return json.loads(result) if isinstance(result, str) else result
    except Exception as exc:
        print(f"[acaphe][redis] get failed ({key}): {exc}")
        return None
API_URL       = "https://acaphe.com/iquote.php?v="
LOGIN_URL     = "https://acaphe.com/"
# Credentials come from the environment (ACAPHE_USER / ACAPHE_PASS), set as
# GitHub secrets on the poll-acaphe-quotes workflow. Never hardcode them — this
# repo is public. The old default was rotated out; there is no in-code fallback.
USERNAME      = os.environ.get("ACAPHE_USER", "")
PASSWORD      = os.environ.get("ACAPHE_PASS", "")
POLL_INTERVAL = 30   # seconds between polls
RELOGIN_AFTER = 3    # consecutive failures before re-login

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer":          "https://acaphe.com/",
    "X-Requested-With": "XMLHttpRequest",
    "Accept":           "application/json, text/plain, */*",
}


# ── Parsing helpers ────────────────────────────────────────────────────────────

def _strip_html(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "").strip()


def _parse_oi(s: str) -> tuple[int | None, int | None]:
    """'10898 (-1177)' → (10898, -1177)"""
    m = re.match(r"([\d,]+)\s*\(([+-]?[\d,]+)\)", str(s or ""))
    if not m:
        return None, None
    return int(m.group(1).replace(",", "")), int(m.group(2).replace(",", ""))


def _parse_52wk(s: str) -> tuple[float | None, float | None]:
    """'5029 / 3084' → (5029.0, 3084.0)"""
    parts = str(s or "").split(" / ")
    if len(parts) != 2:
        return None, None
    try:
        return float(parts[0].strip()), float(parts[1].strip())
    except ValueError:
        return None, None


def _parse_chg_pct(s: str) -> float | None:
    """'<span ...>(2.77%)</span>' → 2.77"""
    m = re.search(r"\(([\d.]+)%\)", s or "")
    return float(m.group(1)) if m else None


_VCB_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# VND/USD has traded roughly 23,000–26,500 over recent years. A generous
# 10,000–40,000 band rejects parse artefacts — e.g. a decimal-formatted
# "8.7794" whose dot is stripped by re.sub(r"\D", …) → 87794 — without ever
# clipping a real rate.
USD_VND_MIN = 10_000
USD_VND_MAX = 40_000


def _parse_vcb_date(low: str, today: date | None = None) -> str | None:
    """'26,070 (11:26 Jul 15)' → '2026-07-15'.

    The source gives only month/day; resolve the year to the most recent past
    occurrence of that month/day (so Jul 15 seen in Oct 2026 is 2026, but Dec
    20 seen in Jan 2027 is 2026). Returns None when no date is present or the
    month/day cannot be parsed, rather than guessing.
    """
    m = re.search(r"\((?:\d{1,2}:\d{2}\s+)?([A-Za-z]{3})\s+(\d{1,2})\)", low)
    if not m:
        return None
    mon = _VCB_MONTHS.get(m.group(1).lower())
    if not mon:
        return None
    today = today or datetime.now(UTC).date()
    for yr in (today.year, today.year - 1):
        try:
            d = date(yr, mon, int(m.group(2)))
        except ValueError:
            return None
        if d <= today:
            return d.isoformat()
    return None


# What row14.High holds when acaphe has not published the Vietnamese block: the
# literal stub `acaphe()`, not a price and not a new format. Every run log kept
# for this workflow (2026-09-08 onwards) shows it on each tick outside VN
# publication, and the VN block parses on the ticks where it is published. It
# used to be logged as "unrecognised", which reads like a parser break; it is
# named here so that word is kept for a format the patterns below genuinely
# miss. 619 carries the same constant and log line (619 PR #1773).
VN_PLACEHOLDER = "acaphe()"


def _parse_vietnam(row14: dict) -> dict:
    raw = row14.get("High", "")
    # Diagnostic: when the BMT/HCM patterns stop matching (acaphe rewords the
    # free-text block now and then), log what the row actually carries so the
    # scheduled runs document the new format instead of failing silently.
    if raw.strip() == VN_PLACEHOLDER:
        print("[acaphe] VN block not published this tick "
              f"(row14.High is acaphe's placeholder {VN_PLACEHOLDER!r})")
    elif raw and "BMT bid" not in raw:
        print(f"[acaphe] VN row14.High unrecognised: {raw[:300]!r}")
    elif not raw:
        print(f"[acaphe] VN row14 empty High; row keys/preview: "
              f"{ {k: str(v)[:60] for k, v in row14.items()} }")

    # Local time: "09:46 21/04 (...)"
    tm = re.match(r"(\d{2}:\d{2}\s+\d{2}/\d{2})", raw)
    local_time = tm.group(1) if tm else None

    # BMT bid/offer
    bmt = re.search(r"BMT bid ([\d]+-[\d]+)\s*/\s*offer\s+([\d]+-[\d]+)", raw)
    # HCM bid/offer
    hcm = re.search(r"HCM bid ([\d]+-[\d]+)\s*/\s*offer\s+([\d]+-[\d]+)", raw)
    # R2 FOB differential
    r2  = re.search(r"R2 FOB.*?bid\s*([+-]?\d+)\s*/\s*offer\s*([+-]?\d+)", raw)
    # Pepper. Non-greedy gap so [^(]* doesn't swallow the leading digits of the
    # first number (greedy "Pepper[^(]*" turned "136-138000" into "6-138000").
    pep = re.search(r"Pepper[^(]*?([\d]+-[\d,]+)", raw)

    # USD/VND (VCB) rate lives in row14['Low']: "26,070 (11:26 Jul 15)" → 26070.
    # (The old source, whenldclose="105615(166760)", is NOT the FX rate — its
    # first number is a VND figure ~4x too high, which is what put 105,615 in
    # the Vietnam Local Prices panel.)
    low = str(row14.get("Low", "") or "")
    vcm = re.match(r"\s*([\d.,]+)", low)
    usd_vnd = int(re.sub(r"\D", "", vcm.group(1))) if vcm and re.sub(r"\D", "", vcm.group(1)) else None

    # Plausibility guard: an out-of-band value is a parse artefact, not a rate
    # (see USD_VND_MIN/MAX). Drop both the number and its date rather than
    # publish an aberration like 87794.
    if usd_vnd is not None and not (USD_VND_MIN <= usd_vnd <= USD_VND_MAX):
        print(f"[acaphe] implausible USD/VND {usd_vnd!r} from Low={low[:60]!r}; dropping")
        usd_vnd = None

    # The parenthetical "(HH:MM Mon DD)" is the VCB quote time, previously
    # discarded. Capture it only when the number itself is usable.
    usd_vnd_date = _parse_vcb_date(low) if usd_vnd is not None else None

    return {
        "local_time":  local_time,
        "bmt_bid":     bmt.group(1) if bmt else None,
        "bmt_offer":   bmt.group(2) if bmt else None,
        "hcm_bid":     hcm.group(1) if hcm else None,
        "hcm_offer":   hcm.group(2) if hcm else None,
        "r2_fob_bid":  r2.group(1)  if r2  else None,
        "r2_fob_offer":r2.group(2)  if r2  else None,
        "pepper_faq":  pep.group(1) if pep else None,
        "usd_vnd":     usd_vnd,
        "usd_vnd_date": usd_vnd_date,
    }


def _safe_float(s) -> float | None:
    # A missing/empty cell is ABSENT, not a real 0.0: coercing it to zero
    # publishes a fake price (and, for `last`, sneaks an unpriced row past
    # classify(), which gates the publish on `last is not None`). Return None
    # for absent input; still parse a genuine "0".
    if s is None:
        return None
    t = str(s).strip().replace(",", "")
    if not t:
        return None
    try:
        return float(t)
    except (ValueError, TypeError):
        return None


def _safe_int(s) -> int | None:
    if s is None:
        return None
    t = str(s).strip().replace(",", "")
    if not t:
        return None
    try:
        return int(t)
    except (ValueError, TypeError):
        return None


def transform(raw: list) -> dict:
    """Convert the 15-row iquote.php response into a clean dict."""
    robusta: list[dict] = []
    arabica: list[dict] = []
    row14: dict | None  = None

    for row in raw:
        stt = int(row.get("stt", -1))
        if stt == 14:
            row14 = row
            continue

        month = row.get("Month", "")
        is_arabica = month.startswith("A")

        change = _safe_float(row.get("Change")) or 0.0
        chg_pct = _parse_chg_pct(row.get("Change_per", ""))
        if chg_pct is not None and change < 0:
            chg_pct = -chg_pct

        oi, oi_chg = _parse_oi(row.get("OpInt", ""))
        w52h, w52l = _parse_52wk(row.get("Time", ""))

        entry = {
            "month":       month,
            "change":      change,
            "change_pct":  chg_pct,
            "last":        _safe_float(row.get("Last")),
            "vol":         _safe_int(row.get("Vol")),
            "high":        _safe_float(row.get("High")),
            "low":         _safe_float(row.get("Low")),
            "open":        _safe_float(row.get("Open")),
            "prev":        _safe_float(row.get("Prev")),
            "oi":          oi,
            "oi_chg":      oi_chg,
            "week52_high": w52h,
            "week52_low":  w52l,
            # Only front months carry LTD/FND dates
            "opt_ltd":     row.get("Opt_LTD") or None,
            "fut_fnd":     row.get("Fut_FND") or None,
        }

        (arabica if is_arabica else robusta).append(entry)

    result: dict = {
        "fetched_at": datetime.now(UTC).isoformat(),
        "now_time":   raw[0].get("now_time", "") if raw else "",
        "robusta":    robusta,
        "arabica":    arabica,
    }

    if row14:
        result["vietnam"] = _parse_vietnam(row14)
        result["spreads"] = {
            "robusta": row14.get("Time", ""),
            "arabica": row14.get("Date", ""),
        }
        result["arb_ratio"] = row14.get("TimeV", "")
        result["equities"]  = _strip_html(row14.get("timelife") or row14.get("nyld", ""))

    return result


# ── Source validation ─────────────────────────────────────────────────────────

def classify(data: dict) -> tuple[str, list[str]]:
    """Is this payload usable market data, or merely a successful HTTP call?

    HTTP 200 + parseable JSON is NOT the same as "acaphe published quotes".
    acaphe intermittently serves the bare stub `acaphe()` in place of the
    block, and can return the row scaffolding with every price field empty.
    Both used to sail through: fetch_and_save returned True for anything that
    parsed, so an empty payload was pushed over a good snapshot in Redis and
    the panel went blank with a fresh timestamp on it — which also blinded the
    1.8 freshness checker, since the key had just been written.

    Returns (status, reasons):
      healthy  — at least one priced contract on each board
      degraded — parsed, but the futures are missing or unpriced

    "dead" is not returned here: a timeout, HTTP error or unparseable body
    raises before this is reached and is handled by the caller.
    """
    reasons: list[str] = []
    for board in ("robusta", "arabica"):
        rows = data.get(board) or []
        if not rows:
            reasons.append(f"{board}: no rows")
            continue
        if not any(r.get("last") is not None for r in rows):
            reasons.append(f"{board}: {len(rows)} rows, none priced")
    return ("degraded" if reasons else "healthy"), reasons


# ── Network helpers ────────────────────────────────────────────────────────────

async def playwright_login() -> dict:
    """Login via Playwright, return session cookies."""
    from playwright.async_api import async_playwright

    if not USERNAME or not PASSWORD:
        raise RuntimeError(
            "ACAPHE_USER / ACAPHE_PASS not set — configure them as workflow "
            "secrets (see poll-acaphe-quotes.yml). Refusing to log in without "
            "credentials.")

    print("[acaphe] Logging in via Playwright …")
    last_err = None
    async with async_playwright() as pw:
        for attempt in (1, 2, 3):
            browser = await pw.chromium.launch(headless=True)
            try:
                ctx = await browser.new_context(user_agent=HEADERS["User-Agent"])
                page = await ctx.new_page()

                # domcontentloaded, NOT networkidle: the logged-in page streams
                # live quotes and never goes network-idle, so `networkidle` timed
                # out (Timeout Nms exceeded) even on a perfectly good login. The
                # DOM-ready signal settles fast and reliably.
                await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30_000)

                inputs = await page.query_selector_all("input")
                input_types = [await i.get_attribute("type") or "text" for i in inputs]
                print(f"[acaphe] Form inputs found: {input_types}")

                await page.fill('input[type="text"]',     USERNAME)
                await page.fill('input[type="password"]', PASSWORD)

                async with page.expect_navigation(wait_until="domcontentloaded", timeout=15_000):
                    await page.click('input[type="submit"]')

                final_url = page.url
                title = await page.title()
                cookie_dict = {c["name"]: c["value"] for c in await ctx.cookies()}
                logged_in = await page.query_selector('input[type="password"]') is None
                print(f"[acaphe] Post-login — url={final_url} | title={title!r} | "
                      f"logged_in={logged_in} | cookies={list(cookie_dict.keys())}")
                if not logged_in:
                    print("[acaphe] WARNING: password field still present — creds may be wrong or form changed")
                return cookie_dict
            except Exception as e:  # noqa: BLE001 — retry transient acaphe/browser hiccups
                last_err = repr(e)
                print(f"[acaphe] login attempt {attempt}/3 failed: {last_err}")
            finally:
                await browser.close()
            if attempt < 3:
                await asyncio.sleep(3 * attempt)   # 3s, 6s backoff

    raise RuntimeError(f"acaphe login failed after 3 attempts: {last_err}")


async def get_cookies(force_login: bool = False) -> tuple[dict, bool]:
    """Session cookies for iquote.php, preferring the cached jar.

    Under GitHub Actions every tick is a fresh container, so "log in once then
    poll" — the shape the persistent worker uses — has nothing to hold the
    session in. Caching the jar in Redis (already provisioned for the quotes
    themselves) carries it across runs, but only as far as acaphe lets it:
    the session dies server-side within about 3-4 minutes, so the jar's TTL
    (COOKIE_TTL_S) removes it from Redis before that. A tick inside the TTL
    skips the browser; a later one finds no jar and logs in without first
    sending a request that is certain to be refused.

    The caller re-logs in once when a fetch fails on cached cookies.

    Returns (cookies, from_cache) — the flag tells the caller whether a
    failure is worth retrying with a fresh login.
    """
    if not force_login:
        cached = _get_redis(COOKIE_KEY)
        if cached:
            print(f"[acaphe] reusing cached session ({len(cached)} cookies) — no browser needed")
            return cached, True
    cookies = await playwright_login()
    _push_redis(cookies, key=COOKIE_KEY, ttl_s=COOKIE_TTL_S)
    return cookies, False


def _save_vn_prices_to_db(viet: dict, fetched_at: str) -> None:
    """Store VN local prices to Postgres — one row per calendar day (UTC).
    Subsequent appearances of VN data within the same day are skipped so the
    DB accumulates one clean daily record for trend analysis."""
    import os
    import sys
    backend_dir = str(Path(__file__).parents[1])
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    try:
        os.environ.setdefault("DATABASE_URL", DATABASE_URL)
        from datetime import datetime

        from scraper.db import (
            create_vn_local_prices_table,
            get_latest_vn_local_price,
            upsert_vn_local_price,
        )
        create_vn_local_prices_table()
        recorded_at = datetime.fromisoformat(fetched_at.replace("Z", "+00:00")).replace(tzinfo=None)
        today_str   = recorded_at.date().isoformat()

        latest = get_latest_vn_local_price()
        if latest:
            last_date = (latest.get("saved_at") or "")[:10]
            if last_date == today_str:
                print(f"[acaphe] VN prices for {today_str} already saved — skipping")
                return

        upsert_vn_local_price(viet, recorded_at)
        print(f"[acaphe] Vietnam prices saved to DB ({today_str})")
    except Exception as exc:
        print(f"[acaphe][db] write failed: {exc}")


# PORTED TO 620 — the fourth divergence from 619's copy: the no-VN alert
# (register #262). A tick with no VN bids used to only print, so a whole VN
# morning could pass with no `vietnam_last` write and every run green; 619's
# check 2.04 (persist_vn_daily.py, MAX_AGE_H = 26) found it a day later, on
# 2026-09-29 and again on 2026-10-23. 620 is the production poller and owns the
# key, so the alarm belongs here.
#
# Two rules, deliberately different in scope:
#
#   ::error:: + exit 1 — the stored snapshot is older than VN_MAX_AGE_H,
#     counted in WEEKDAY hours (Sat/Sun UTC excluded). Not gated on the clock:
#     26 weekday hours always spans a whole weekday VN window, so the condition
#     itself proves an expected window produced nothing, whatever hour this tick
#     runs. Gating it on 00:00-07:59 UTC would delay the alarm by a day, because
#     the day's last VN save routinely lands at ~08:31 UTC (the first trading
#     tick) and so never reaches 26 h inside the next morning's window. The
#     weekday count is what keeps Monday mornings quiet: Friday 08:31 -> Monday
#     00:07 is 63.6 h of wall clock but 15.6 weekday hours.
#   ::warning:: — VN bids absent but the snapshot still fresh, and only inside
#     VN_WINDOW: weekdays 00:00-07:59 UTC, the same block as the workflow's
#     '7,27,47 0-7 * * 1-5' cron. The poller's only other notion of the window,
#     ACAPHE_VN_ONLY, is set for that scheduled cron alone, and most of the
#     window's coverage is cron-job.org dispatches that carry no schedule, so
#     the clock is the faithful test. Outside it acaphe strips VN prices by
#     design; a warning on every afternoon tick would bury the real ones.
#
# Once per UTC weekday, not once per tick. A stale snapshot stays stale until
# acaphe next publishes, so the error held true on every tick after the first —
# on 2026-11-25 that was a red run and a failure email every 15 minutes from
# 10:45 UTC on, for one fact already reported. The first stale tick of a UTC
# weekday still fails; it records the date under VN_ALERT_KEY in Upstash (where
# `vietnam_last` itself lives), and later stale ticks that same UTC day print
# ::warning:: and exit 0. The next weekday has a new date, so a snapshot still
# stale fails again then. Weekend ticks never fail: no weekday hours accrue on
# Sat/Sun, so the condition cannot be new there, and Friday already reported it.
# The marker fails toward alerting: if Upstash cannot be read or written, the
# marker is missing and the tick fails as before.
VN_MAX_AGE_H         = 26           # same bound as 619's 2.04 (persist_vn_daily.py)
VN_WINDOW_UTC_HOURS  = range(0, 8)  # mirrors the '7,27,47 0-7 * * 1-5' cron
VN_STALE             = False        # set by fetch_and_save; --once exits 1 on it
VN_ALERT_KEY         = "vietnam_stale_alerted"  # {"date": "YYYY-MM-DD", "saved_at": ...}
VN_ALERT_TTL_S       = 7 * 24 * 3600            # outlives any weekend; never needed longer


def _is_vn_holiday(d: date) -> bool:
    """Vietnamese public day off (619 register #454; table in vn_holidays.py).

    The VN window (00:00-07:59 UTC = 07:00-14:59 ICT) lies inside one calendar
    day in both zones, so the UTC date is the Vietnamese date for this purpose.
    """
    fetch_dir = str(Path(__file__).resolve().parents[1])
    if fetch_dir not in sys.path:
        sys.path.insert(0, fetch_dir)
    from scraper.vn_holidays import is_vn_holiday
    return is_vn_holiday(d)


def _is_vn_business_day(d: date) -> bool:
    return d.weekday() < 5 and not _is_vn_holiday(d)


def _weekday_hours_between(start: datetime, end: datetime) -> float:
    """Hours between two aware datetimes, not counting Saturday/Sunday (UTC)
    nor Vietnamese public holidays (Tet and the rest, register #454)."""
    if end <= start:
        return 0.0
    total = 0.0
    cursor = start
    while cursor < end:
        next_midnight = datetime.combine(cursor.date() + timedelta(days=1),
                                         datetime.min.time(), tzinfo=UTC)
        segment_end = min(next_midnight, end)
        if _is_vn_business_day(cursor.date()):
            total += (segment_end - cursor).total_seconds() / 3600
        cursor = segment_end
    return total


def _in_vn_window(now: datetime) -> bool:
    return _is_vn_business_day(now.date()) and now.hour in VN_WINDOW_UTC_HOURS


def _vn_absent_alert(last_vn: dict | None, now: datetime, alerted_on: str | None = None) -> str:
    """Classify a tick with no VN bids: 'error', 'warning' or 'quiet'.

    Prints the matching GitHub annotation; the caller turns 'error' into a
    non-zero exit and records today's date as `alerted_on` for later ticks.
    `alerted_on` is the UTC date (YYYY-MM-DD) on which a stale snapshot last
    failed a tick; a stale snapshot already alerted today, or on a weekend,
    is downgraded to 'warning'.
    """
    saved_raw = (last_vn or {}).get("saved_at")
    saved = None
    if saved_raw:
        try:
            saved = datetime.fromisoformat(str(saved_raw).replace("Z", "+00:00"))
            if saved.tzinfo is None:
                saved = saved.replace(tzinfo=UTC)
        except ValueError:
            saved = None

    if saved is not None:
        age_h = _weekday_hours_between(saved, now)
        if age_h > VN_MAX_AGE_H:
            today = now.date().isoformat()
            if alerted_on == today or not _is_vn_business_day(now.date()):
                why = (f"already failed a tick on {today}" if alerted_on == today
                       else "weekend or Vietnamese public holiday; the next VN "
                            "business day fails again if still stale")
                print(f"::warning::vietnam_last is {age_h:.1f} weekday hours old "
                      f"(saved_at {saved_raw}, limit {VN_MAX_AGE_H} h) and acaphe "
                      f"served no VN bids on this tick — not failing: {why}")
                return "warning"
            print(f"::error::vietnam_last is {age_h:.1f} weekday hours old "
                  f"(saved_at {saved_raw}, limit {VN_MAX_AGE_H} h) and acaphe "
                  "served no VN bids on this tick — a whole VN window has passed "
                  "with no VN prices")
            return "error"

    if not _in_vn_window(now):
        return "quiet"
    if saved is None:
        print("::warning::acaphe served no VN bids and vietnam_last is unreadable "
              f"(value: {saved_raw!r}) — its age cannot be checked")
    else:
        print(f"::warning::acaphe served no VN bids in the VN window; vietnam_last "
              f"is {_weekday_hours_between(saved, now):.1f} weekday hours old "
              f"(limit {VN_MAX_AGE_H} h)")
    return "warning"


def fetch_and_save(cookies: dict) -> bool:
    """Fetch iquote.php, transform, write to OUTPUT. Returns True on success."""
    global VN_STALE
    VN_STALE = False
    backend_dir = str(Path(__file__).parents[1])
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    from scraper.validate_export import safe_write_json
    url = f"{API_URL}{int(time.time() * 1000)}"
    try:
        resp = requests.get(url, cookies=cookies, headers=HEADERS, timeout=10)
        resp.raise_for_status()
        raw  = resp.json()
        data = transform(raw)
        safe_write_json(OUTPUT, data, ensure_ascii=False)

        # Vietnam persistence: save when live, inject last-known when absent
        viet = data.get("vietnam") or {}
        if viet.get("bmt_bid") or viet.get("hcm_bid"):
            # VN data present — save snapshot to file, Redis, and DB (once per day)
            snapshot = {**viet, "saved_at": data["fetched_at"]}
            safe_write_json(VIETNAM_LAST, snapshot, ensure_ascii=False)
            _push_redis(snapshot, key="vietnam_last")
            print("[acaphe] Vietnam snapshot saved (local + Redis)")
            if DATABASE_URL:
                _save_vn_prices_to_db(viet, data["fetched_at"])
        else:
            # VN data absent — inject the last-known snapshot into live_quotes
            # so the UI never shows an empty VN panel after morning data disappears
            last_vn = _get_redis("vietnam_last")
            if last_vn:
                data["vietnam"] = last_vn
                print("[acaphe] VN data absent — injected last-known snapshot")
            # PORTED TO 620 — see VN_MAX_AGE_H. The tick still publishes
            # normally; only the exit code of --once changes, and only on the
            # first stale tick of a UTC weekday (the VN_ALERT_KEY marker).
            now = datetime.now(UTC)
            marker = _get_redis(VN_ALERT_KEY)
            alerted_on = marker.get("date") if isinstance(marker, dict) else None
            VN_STALE = _vn_absent_alert(last_vn, now, alerted_on) == "error"
            if VN_STALE:
                _push_redis({"date": now.date().isoformat(),
                             "saved_at": (last_vn or {}).get("saved_at")},
                            key=VN_ALERT_KEY, ttl_s=VN_ALERT_TTL_S)

        # Validate before publishing: a degraded payload must not overwrite the
        # last good one (see classify()). The status travels with the data so
        # the frontend and the freshness checker can tell "acaphe answered" from
        # "acaphe published quotes".
        status, reasons = classify(data)
        data["status"] = status

        if VN_ONLY:
            print("[acaphe] VN-only tick — skipping live_quotes push (futures off-session)")
        elif status == "healthy":
            _push_redis(data)
            _tick_book()
        else:
            # Retained, not republished. Exit stays 0: acaphe serving a stub is
            # not this job failing, and turning every upstream hiccup red would
            # bury the real ones — staleness is already alerted on by 1.8, which
            # keeps working precisely because we did NOT refresh the key here.
            print(f"::warning::acaphe payload degraded ({'; '.join(reasons)}) — "
                  "keeping the last good live_quotes rather than overwriting it")

        viet     = data.get("vietnam", {}) or {}
        bmt_bid  = viet.get("bmt_bid", "?")
        bmt_off  = viet.get("bmt_offer", "?")
        usd_vnd  = viet.get("usd_vnd", "?")
        r_last   = data["robusta"][0]["last"]  if data["robusta"]  else "?"
        a_last   = data["arabica"][0]["last"]  if data["arabica"]  else "?"
        now_t    = data.get("now_time", "")
        print(
            f"[acaphe] {datetime.now().strftime('%H:%M:%S')} | {now_t} | {status} | "
            f"RC={r_last} KC={a_last} | BMT {bmt_bid}/{bmt_off} | VCB={usd_vnd}"
        )
        return True
    except Exception as exc:
        try:
            print(f"[acaphe] ERROR: {exc} | status={resp.status_code} | body={resp.text[:300]!r}")
        except Exception:
            print(f"[acaphe] ERROR: {exc}")
        return False


# ── Main loop ─────────────────────────────────────────────────────────────────

async def main():
    """
    Default: log in once via Playwright, then poll iquote.php every
    POLL_INTERVAL seconds forever (intended for a long-running worker
    on Render / your laptop / any always-on host).

    With --once: log in, fetch a single snapshot, push to Upstash, exit.
    Used by .github/workflows/poll-acaphe-quotes.yml so the dashboard
    stays fresh without paying for a 24/7 worker — GitHub Actions runs
    this on a 5-minute cron for free on public repos.
    """
    import argparse
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--once", action="store_true",
                        help="Single fetch + push then exit (cron-friendly).")
    args = parser.parse_args()

    cookies, from_cache = await get_cookies()

    if args.once:
        ok = fetch_and_save(cookies)
        if not ok and from_cache:
            # The cached jar is the only thing that could be stale here, and a
            # fresh login is exactly the recovery for it. Only worth a browser
            # when we had not already just used one.
            print("[acaphe] cached session rejected — logging in again …")
            cookies, _ = await get_cookies(force_login=True)
            ok = fetch_and_save(cookies)
        # Non-zero exit on failure so the workflow surfaces the problem.
        # PORTED TO 620 — a stale vietnam_last (see VN_MAX_AGE_H) fails the tick
        # too. Only here: the persistent loop counts False returns toward a
        # re-login, which a missing VN block is no reason to do.
        sys.exit(0 if ok and not VN_STALE else 1)

    print(f"[acaphe] Polling every {POLL_INTERVAL}s → {OUTPUT}")
    fails = 0
    while True:
        ok = fetch_and_save(cookies)
        if ok:
            fails = 0
        else:
            fails += 1
            if fails >= RELOGIN_AFTER:
                print(f"[acaphe] {fails} consecutive failures — re-logging in …")
                cookies, _ = await get_cookies(force_login=True)
                fails   = 0

        await asyncio.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    asyncio.run(main())
