# Acaphe live quotes

620 polls acaphe.com and pushes each snapshot to Upstash Redis. 619's frontend
reads Redis and is unchanged by this move.

## Why it moved

It is acquisition, and it is the highest-frequency job either repository runs —
roughly 50 ticks a week, each capable of launching a browser. Free on a public
repository, metered on a private one. Redis is reached identically from either,
so the live path does not change.

## What runs

`.github/workflows/poll-acaphe-quotes.yml` → `fetch/scraper/acaphe_poller.py
--once`. Both cron blocks are 619's, unchanged, and cron-job.org dispatches the
workflow externally as well because GitHub's scheduler has throttled this
workflow twice.

`acaphe_poller.py`'s code differs from 619's copy in **three** places, all
marked `PORTED TO 620`: the path anchors (`ACAPHE_STAGE`, `OUTPUT`,
`VIETNAM_LAST`), the no-VN alert (register #262): a tick with no VN bids
fails with `::error::` when `vietnam_last` is older than 26 weekday hours, and
warns inside the 00:00-07:59 UTC weekday VN window otherwise; and the session
jar's TTL (`COOKIE_TTL_S`, below), a fix 619's copy should take too. Prose (docstring,
comments) is not held identical. Any other code difference is drift — Redis is
the live path for both, so a difference in what arrives there would have to
mean the poll differed, not the code. 619's `check_620_fetch_parity.py` reports
it. `validate_export.py` is byte-identical.

## The session cache, and why it rarely helps

Only the login needs a browser; the quotes come over plain HTTP with the
session cookie (`SSID`, the only cookie acaphe sets). The cookie jar is cached
in Upstash under `acaphe_cookies`, but **acaphe expires the session itself
within about 3-4 minutes of login**. Measured over 620's 400 poll runs of
2026-11-18 to 2026-11-27: a cached jar was accepted at ages up to 2.9 min
(6 runs) and refused with `No Permission` from 4.2 min on (391 runs). It is not
bound to the runner's IP: a jar written from a `westus3` runner was accepted
from an `eastus` one 2.2 min later (runs 46046252400 and 46046541266).

Ticks are 15-20 minutes apart, so no jar can survive from one ordinary tick to
the next. Until 2026-11-27 the jar's TTL was 12 h, and nearly every tick read a
dead jar, sent a request certain to be refused, printed `ERROR ... No
Permission`, and logged in anyway. `COOKIE_TTL_S` is now 150 s: the jar leaves
Redis before acaphe kills it, a later tick logs in directly, and only a tick
that lands within 150 s of a login (a cron-job.org dispatch next to a GitHub
schedule) skips the browser. A refusal inside that window is still replaced
once per tick by the relogin in `main()`. The login costs about 4 s of the poll
step (median 6 s on a relogin tick against 2 s on a reused one), so the cache's
value is small either way; its TTL also bounds how long a live credential sits
in Upstash. Pinned by `tests/test_acaphe_cookie_cache.py`.

## What is deliberately NOT here

**The quote files are not committed.** 619 writes `acaphe_live.json` and
`vietnam_last.json` into its frontend's public data directory, where the panel
reads them as a last-resort fallback. Here they are written to a git-ignored
`_stage/acaphe/` and die with the runner.

That is a redistribution decision, not an oversight. Every other dataset in this
repository comes from a document its publisher serves openly; acaphe is behind a
**login**. Committing login-gated quotes to a public repository is a call for
the owner to make explicitly, and the switch does not need it: Redis carries the
live path, and the `vietnam_last` Redis key carries the VN fallback.

What is lost is only the third-level fallback — the committed file 619 reads
when Redis itself is empty. 619's panel already degrades honestly there
(`FALLBACK_MAX_AGE_S`, the `DELAYED — fallback snapshot` badge), so the failure
mode is visible rather than silent. If that file should keep updating, the fix
is for 620 to publish it under `data/acaphe/` and 619 to consume it the way it
consumes the ICE window — not for the poller to commit into a frontend that does
not exist here.

**`DATABASE_URL` is not set, and must not be.** The Postgres behind it is 619's
private history. `_save_vn_prices_to_db` is guarded by `if DATABASE_URL:`, so
with the variable unset that path is never entered — which is why this workflow
installs `requests playwright` and not 619's additional `sqlalchemy` and
`psycopg2-binary`. 619's comment warns those are *not* optional there, and that
reasoning does not carry over: unset means never called, rather than called and
failing silently.

The consequence is real and worth stating: **the VN daily Postgres row is not
written by 620.** While 619's own poller still runs, 619 keeps writing it. Once
619's poller is switched off, that history stops accruing unless 619 persists it
from the `vietnam_last` Redis key on its own schedule.

## Secrets

`UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN`, `ACAPHE_USER`,
`ACAPHE_PASS`.

This repository is public, so the workflow triggers on `schedule` and
`workflow_dispatch` only — never `pull_request` — and reads secrets through
`env:`, never a step-level `if:`. Both are asserted in
`tests/test_workflows.py`. The `if: ${{ secrets.X != '' }}` form is not a soft
failure: GitHub rejects the entire workflow file and creates no jobs at all.

## Quote Engine V2: the permanent VPS worker

`fetch/scraper/acaphe_worker.py`, run by systemd on the VPS
(`deploy/vps/acaphe-worker.service`), replaces the `--once` tick above once
cut over. It is a loop around the same parsing and validation: `transform`,
`classify`, the VN parsing and the stale-VN rule are imported from
`acaphe_poller.py`, which is unchanged, so the 619 parity check
(`check_620_fetch_parity.py`) is unaffected.

### What it adds over the cron tick

| Concern | `--once` tick (GitHub Actions) | V2 worker |
|---|---|---|
| Session | new runner every tick; cached cookie in Redis, rejected on practically every tick (PR #28), so ~1 Playwright login per tick | one `requests.Session` (keep-alive); login only when acaphe answers `No Permission`; cookie kept in a 0600 file on the VPS, not in Redis |
| Cadence | 15 min (cron + cron-job.org) | `ACAPHE_POLL_INTERVAL_S` (default 30 s) from the first ICE open to the NY close, one close read, one 11:00 VN read; silent otherwise (see "Market-hours schedule") |
| Failures | exit 1 | 429 honours `Retry-After`; 403 backs off without re-login (WAF/geo is not a session problem); 5xx/network capped exponential backoff with jitter; login spaced >= 120 s; rejection right after a login = credentials/account problem, backs off 5 min+ |
| Publication | every tick | on a meaningful change (technical timestamps excluded), plus an unchanged re-publish every `ACAPHE_REFRESH_UNCHANGED_S` (60 s) so `fetched_at` keeps meaning "feed alive" for 619's 7.02 checker and the panel |
| Ordering | n/a | `seq` (fetch time, ms) written with a Lua guard: Redis refuses a snapshot older than the stored one |
| Liveness | run status | `acaphe_worker_heartbeat` key (TTL 180 s) every 30 s: state, last fetch OK, last change, last publish, latency, counters |
| Single writer | GitHub concurrency group | `acaphe_writer_lease` (Redis, 90 s TTL, renewed by the heartbeat) + local `flock`; a second worker stays in `standby` and writes nothing |
| Trade book tick | `_tick_book()` after each healthy push (619 #2151, ported unchanged) | `_tick_book()` after each publish whose quotes changed, never from a shadow run; `ACAPHE_BOOK_TICK_MIN_INTERVAL_S` caps the rate |

### Trade book tick

619's trade book evaluates its working fixation orders against
`live_quotes`. When `BOOK_TICK_URL` and `BOOK_TICK_TOKEN` are set in
`/etc/coffee-vps/acaphe.env`, the worker POSTs the URL (619's
`/api/watch/book/tick`) with that bearer right after writing a snapshot whose
quotes changed. An unchanged re-publish does not tick: it cannot touch an order
the previous tick did not. Failures are logged as `book_tick_failed` with a
status code or exception type only, never the URL or token, and never stop
the feed. Counters `book_ticks` / `book_tick_failures` are in the heartbeat.
Unset (the default) means no call; 619 then evaluates the orders whenever the
book is read.

Cost: one tick reads the book (2 `HGETALL`) and `live_quotes` on 619's side,
about 3 Upstash commands. Worst case at a 30 s poll (quotes change on every
poll for the whole futures window) is ~31k ticks, ~94k commands a month, on
top of the figures in "Upstash cost by polling rate". Set
`ACAPHE_BOOK_TICK_MIN_INTERVAL_S` (e.g. 60) to halve that, or before raising
the poll rate.

The `--once` poller carries the same nudge (`_tick_book`, 619 #2151), ported
unchanged so the 619 parity check stays quiet.

### Payload contract (`live_quotes`)

Unchanged fields: `fetched_at` (last successful fetch, UTC), `now_time`
(acaphe's own clock, **Vietnam time, UTC+7**, e.g. `Fri 04 Dec 2026 -
00:20:35`), `robusta[]`, `arabica[]`, `vietnam`, `spreads`, `arb_ratio`,
`equities`, `status`. Missing cells stay `null`. Added (additive):
`last_change_at`, `published_at`, `seq`, `engine`. `vietnam_last` is
unchanged; it is re-written on a change or every 15 min while acaphe
publishes VN bids (the old tick wrote it every 15 min too), and the
`vietnam_stale_alerted` once-per-weekday marker keeps its meaning.

`vietnam_last:<YYYY-MM-DD>` (added 2026-12-21): the same payload as
`vietnam_last`, keyed by the quote's VN trading date (from acaphe's
`local_time`), TTL 21 days, written with every `vietnam_last` write. 619's
2.04 persists every dated key it has not stored yet, so a day its once-a-day
sample misses is no longer lost when the next quote overwrites the key.

### Market-hours schedule (owner decision 2026-12-21)

`fetch/scraper/acaphe_schedule.py`, exchange-local times through zoneinfo,
full holidays from `fetch/scraper/ice_calendar.py` (ported from 619's
`backend/contract_dates.py`; early closes not modelled):

| Event | Rule | Winter (UTC) | Summer (UTC) |
|---|---|---|---|
| VN read | 11:00 Asia/Ho_Chi_Minh, once | 04:00 | 04:00 |
| VN recheck | 14:00 Asia/Ho_Chi_Minh, only if 11:00 still showed an older day's VN quote | 07:00 | 07:00 |
| Active (30 s) | earlier of 09:00 London / 04:15 New York → 13:30 New York | 09:00-18:30 | 08:00-17:30 |
| Close read | 30 min after the close, once | 19:00 | 18:00 |

New York on EDT while London is still on GMT (mid-March, late October):
active 08:15-17:30, close read 18:00. A day with one exchange shut keeps the
other's hours (London only: 09:00-17:30 London). Saturday: the VN read and
VN recheck only (acaphe publishes Saturday VN quotes), no futures polling,
no close read. Sunday, and weekdays with both exchanges shut: nothing. Outside these events the worker sends **no request and no login**,
and re-publishes nothing (`live_quotes` keeps the close read's true
`fetched_at`). The heartbeat keeps going every 30 s with state `sleeping`,
`next_wake_utc` and `next_event`. `live_quotes` is written in the active
window and by the close read; the VN reads write only `vietnam_last` (the old
VN-only semantics). A scheduled read stays pending for
`ACAPHE_SCHEDULED_READ_GRACE_S` (3600 s), retried with the normal backoff,
and done reads are persisted (`schedule.json`) so a restart never repeats
one. Waking after silence, a session idle for more than
`ACAPHE_SESSION_DEAD_AFTER_IDLE_S` (300 s) is dropped and the worker logs in
directly instead of spending a request on a certain refusal.

Why a VN recheck: in 619's `acaphe_quotes_archive.json` (48 weekday quotes,
Aug-Dec 2026, read at ~15:30 VN) the day's last VN update was at or before
11:00 VN 20 times, 14:00 37 times, 15:00 47 times; Monday reads often still
showed Saturday's quote. The active window (from 15:00/16:00 VN) also reads
the VN block, so later updates still reach `vietnam_last` and the dated key.

`1.10 tradespread` (619, 09:55, 14:05, 18:50 UTC): the first two fall in the
active window and the worker yields to them as before. In winter 18:50 UTC
falls between the NY close (18:30) and the close read (19:00): the worker
is not logged in then, and its 19:00 login would only cut a tradespread run
GitHub delivered more than 10 min late. Overnight the worker holds no
session at all, so late-delivered tradespread runs are no longer kicked.

### Deployment

Prerequisite: 619coffee `infra/vps/bootstrap-base.sh` (users, firewall,
`/etc/coffee-vps`). Then on the VPS:

```bash
sudo REF=main bash deploy/vps/install-acaphe-worker.sh   # creates /etc/coffee-vps/acaphe.env from the template
sudoedit /etc/coffee-vps/acaphe.env                        # fill ACAPHE_USER/PASS, UPSTASH_*
sudo REF=main bash deploy/vps/install-acaphe-worker.sh   # starts it
journalctl -u acaphe-worker -o cat -f | jq -c .
```

The env file is root 0600 and read by systemd, so neither the worker's own
code directory nor the GitHub runner user (`ghrunner`) can read it. The unit
runs as the `acaphe` system user with `ProtectSystem=strict`, no capabilities,
and CPU/IO/memory priority over CI jobs.

### Shadow, cutover, rollback

1. **Shadow** (`ACAPHE_KEY_PREFIX=shadow:`): writes `shadow:live_quotes`,
   `shadow:vietnam_last`, `shadow:acaphe_worker_heartbeat`, ... and never a
   production key (unit-tested). Compare with production:
   `python deploy/vps/compare_shadow.py` (same contract months, last, bid/ask,
   volume, VN prices, at matching observation times). With a single acaphe
   account keep shadow runs short (see "Concurrent sessions"): the
   2026-12-03 run (27 min) gave a structurally identical payload (same 14
   contracts, no null/number mismatches, 106/112 fields equal at a 26 s
   observation gap).
2. **Cutover** (one coordinated change, market closed preferably):
   1. disable `poll-acaphe-quotes.yml` (`gh workflow disable`) and pause the
      cron-job.org jobs that dispatch it;
   2. set `ACAPHE_KEY_PREFIX=` (empty) and restart the worker;
   3. check `acaphe_worker_heartbeat` (production key) and that
      `live_quotes.engine.name` is `acaphe_worker/2.0`;
   4. 619: the Live Quotes "Refresh" button stops dispatching the workflow as
      soon as a heartbeat is present (619 `AcapheLiveQuotes.tsx`).
3. **Rollback** (minutes): `sudo systemctl stop acaphe-worker` (releases the
   lease), `gh workflow enable poll-acaphe-quotes.yml`, resume cron-job.org.
   The `--once` path is untouched by V2 and keeps working. Never run both
   writers against production keys at once.

### Upstash cost by polling rate

Worker commands, from the code's cadences: heartbeat `SET` + lease `EVAL`
every 30 s whatever the market (4/min, 24/7 = ~175k/month); one `live_quotes`
write per changed snapshot (at least one per 60 s) inside the futures window
(Mon-Fri 08:00-20:00 UTC, ~15,640 min/month); `vietnam_last` a few per hour
in the VN window (negligible). Cross-check: the 2026-12-03 shadow run
measured 6.8 commands/min at 30 s (210 commands in 31 min, worker counter).

Worst case (prices change at every poll), per month:

| Poll | Worker commands | `live_quotes` writes x ~4 kB | Browser `/api/live` poll per visible tab |
|---|---|---|---|
| 30 s | ~207k | ~0.13 GB | 15 s (240 `MGET`/tab-hour) |
| 10 s | ~270k | ~0.4 GB | 5 s (720/tab-hour) |
| 5 s | ~363k | ~0.75 GB | 5 s (720/tab-hour) |
| 1 s | ~1.11M | ~3.8 GB | 5 s (720/tab-hour) |

Readers: each open, visible 619 Live Quotes tab costs one `MGET` per poll
(hidden tabs pause). Example: 5 people x 4 h/day x 21.7 weekdays = 434
tab-hours = ~104k commands/month at a 30 s worker, ~312k at 10 s or faster.

Upstash list prices (upstash.com/pricing/redis, read 2026-12-03): free tier
500k commands/month and 10 GB bandwidth; pay-as-you-go $0.20 per 100k
commands, 200 GB bandwidth/month included, then $0.03/GB. So a 30 s worker
plus the example readers (~311k) fits the free tier; at 1 s it is ~1.4M
commands, about $2.85/month pay-as-you-go. Bandwidth is not a cost driver at
any rate. Check the account's plan and the existing consumers (GitHub
poller, other keys) before raising the rate. To poll fast without writing
fast, set `ACAPHE_MIN_PUBLISH_INTERVAL_S` (e.g. 5): writes are then capped
whatever the poll rate.

### Concurrent sessions

Acaphe answers a rejected session with HTTP 200 `No Permission`.

**Measured 2026-12-03: an account holds one session at a time; a new login
invalidates the previous one.** During the shadow run (VPS worker, 30 s,
17:20-17:47 UTC) the worker's session was rejected twice, at 17:31:56 and
17:46:31, each time within one second of the end of a production
`poll-acaphe-quotes.yml` tick (17:31:55, 17:46:30), which logs in afresh.
Session ages at rejection were 605 s and 875 s, and another session lived
631 s+ untouched, so a fixed lifetime does not explain it. This is also the
mechanism behind the PR #28 session-reuse failures.

Consequences:

- the VPS worker and the GitHub poller (and 619's `1.10 tradespread`
  workflow, and a person logged in with the same account in a browser) knock
  each other out. A long shadow run against production is not possible with
  one account: every worker re-login degrades production's own session;
- cut over directly (below), market closed preferably, rollback ready;
- `1.10 tradespread` (3 reads per weekday) reads pages the worker does not
  (the traded tape), so it keeps its own login. The worker yields to it:
  when a session that was working is rejected, it waits
  `ACAPHE_YIELD_ON_TAKEOVER_S` (90 s) before logging back in, so the
  tradespread read completes instead of being kicked in turn (cost: about
  2 min without updates, 3 times a day). A second acaphe account for 1.10
  would remove the gap;
- with a second acaphe account, a parallel shadow becomes possible again.

**Measured 2026-12-04: acaphe also ends sessions on its own.** In the first
14 h after the cutover the worker saw 56 rejections with no other client
running. Polled every 30 s, every session was rejected at an age of
1845-1860 s after 61-62 good polls: a maximum lifetime of about 30 min.
Polled every 300 s (20:00-24:00 UTC, idle), every session was rejected at the
first poll after login: an idle timeout under 5 min. The worker had read each
of them as a takeover and yielded 90 s, so live quotes paused about 2 min
every 32 min during the session.

So the worker now tells them apart:

- `ACAPHE_SESSION_MAX_AGE_S` (1800): a session that old is renewed (fresh
  login) before the next poll, so acaphe never gets to end it. A failed or
  deferred renewal keeps the old cookies for that poll;
- a rejection at that age, or more than `ACAPHE_SESSION_IDLE_EXPIRY_S` (120)
  after the last good poll, is an expiry (`session_expired`, counter
  `expiries`): log back in at once, no yield;
- any other rejection of a working session is a takeover and yields as above.

The login count does not change (one per ~30 min while polling); what goes
away is the 90 s pause and the failed poll before each re-login.

**Restart (fixed 2026-12-21).** Measured at 11:31 UTC that day: one minute
after a restart, the session inherited from the previous run was rejected,
read as a takeover, and the worker yielded 90 s. A restart reset the
session's age to zero, so neither expiry rule could fire. Now the login time
and last good poll are persisted (`session.json`), so the max-age renewal
still fires on time, and any rejection of an inherited session is
`session_expired` (`inherited: true`): re-login at once, never a yield.

### Licensing and permitted use - to confirm before production and before raising the rate

The code does not decide these; the owner must confirm them in writing with
acaphe (and, for redistribution, with ICE):

1. **Automated access**: does the acaphe subscription allow programmatic
   access (scripted login + `iquote.php` polling) at all, and from a server?
2. **Rate**: maximum permitted request rate. The site's own page polls every
   1 s per open browser tab; that is not a licence for a server to do the same
   24/5. Start at 30 s; 10 s / 5 s / 1 s only after written confirmation.
3. **Concurrent sessions / shared account**: one account used by a worker,
   by 619's tradespread job and by a person in a browser.
4. **Display and redistribution**: who may see these prices in 619coffee
   (internal staff only? clients?) - acaphe re-publishes ICE Futures Europe /
   US data; ICE market-data policies distinguish internal display from
   external redistribution, and delayed from real-time. Showing them to third
   parties may require an ICE licence (vendor/redistributor agreement) even if
   acaphe's terms allow personal viewing.
5. **Real-time vs delayed**: whether acaphe's prices are real-time or
   delayed (and by how much). 619 labels them "acaphe.com · delayed source",
   never "exchange real-time", until this is confirmed.
6. **Storage**: whether keeping history (619's Postgres VN rows, raw samples)
   is permitted.

The login-gated quotes are never committed to this public repository; the
VPS keeps raw samples only in `/srv/acaphe/state` (0700), capped at 200 files.
