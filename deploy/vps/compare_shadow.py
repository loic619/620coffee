#!/usr/bin/env python3
"""Compare the shadow worker's snapshot with production's, tick by tick.

Every time production `live_quotes` changes (a new `fetched_at` from the
GitHub Actions poller), read `shadow:live_quotes` at once and compare the two
observations that are closest in time: every contract month present on either
side, the price fields, and the Vietnamese physical prices. One JSON line per
comparison (stdout or --out), and a summary on exit / with --once.

Differences are expected when the two fetches are seconds apart and the market
moved in between; the report gives the time gap with each comparison so a
mismatch can be read against it. What must never differ: the set of contract
months, nulls vs numbers (a null on one side and a number on the other), and
VN prices fetched within the same publication.

Usage (on the VPS, reading the worker's env file for Redis access):
  sudo /srv/acaphe/venv/bin/python compare_shadow.py --env-file /etc/coffee-vps/acaphe.env --watch --out /srv/acaphe/state/shadow_compare.jsonl
  sudo /srv/acaphe/venv/bin/python compare_shadow.py --env-file /etc/coffee-vps/acaphe.env --summary /srv/acaphe/state/shadow_compare.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from datetime import datetime

import requests

FIELDS = ("last", "change", "vol", "high", "low", "open", "prev", "oi")
VN_FIELDS = ("bmt_bid", "bmt_offer", "hcm_bid", "hcm_offer", "r2_fob_bid", "r2_fob_offer", "usd_vnd")


def load_env(path: str) -> None:
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k, v)


class Redis:
    def __init__(self):
        self.url = os.environ["UPSTASH_REDIS_REST_URL"].rstrip("/")
        self.h = {"Authorization": f"Bearer {os.environ['UPSTASH_REDIS_REST_TOKEN']}"}
        self.s = requests.Session()

    def mget(self, *keys):
        r = self.s.get(f"{self.url}/mget/{'/'.join(keys)}", headers=self.h, timeout=10)
        r.raise_for_status()
        return [json.loads(v) if v else None for v in r.json()["result"]]


def ts(iso: str | None) -> float | None:
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def compare(prod: dict, shadow: dict) -> dict:
    gap = None
    if ts(prod.get("fetched_at")) and ts(shadow.get("fetched_at")):
        gap = round(ts(shadow["fetched_at"]) - ts(prod["fetched_at"]), 1)
    out = {"prod_fetched_at": prod.get("fetched_at"), "shadow_fetched_at": shadow.get("fetched_at"),
           "gap_s": gap, "prod_now_time": prod.get("now_time"), "shadow_now_time": shadow.get("now_time"),
           "months_mismatch": [], "null_mismatch": [], "value_diffs": [], "equal_fields": 0, "compared_fields": 0}
    for board in ("robusta", "arabica"):
        p = {r["month"]: r for r in prod.get(board) or []}
        s = {r["month"]: r for r in shadow.get(board) or []}
        if set(p) != set(s):
            out["months_mismatch"].append({"board": board, "prod_only": sorted(set(p) - set(s)), "shadow_only": sorted(set(s) - set(p))})
        for m in sorted(set(p) & set(s)):
            for f in FIELDS:
                a, b = p[m].get(f), s[m].get(f)
                out["compared_fields"] += 1
                if (a is None) != (b is None):
                    out["null_mismatch"].append(f"{board}:{m}:{f} prod={a} shadow={b}")
                elif a == b:
                    out["equal_fields"] += 1
                else:
                    out["value_diffs"].append(f"{board}:{m}:{f} {a}->{b}")
    pv, sv = prod.get("vietnam") or {}, shadow.get("vietnam") or {}
    out["vn_equal"] = all(pv.get(f) == sv.get(f) for f in VN_FIELDS)
    if not out["vn_equal"]:
        out["vn_diffs"] = {f: [pv.get(f), sv.get(f)] for f in VN_FIELDS if pv.get(f) != sv.get(f)}
    out["structural_ok"] = not out["months_mismatch"] and not out["null_mismatch"]
    return out


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {"comparisons": 0}
    eq = sum(r["equal_fields"] for r in rows)
    tot = sum(r["compared_fields"] for r in rows) or 1
    return {
        "comparisons": n,
        "structural_ok": sum(r["structural_ok"] for r in rows),
        "field_equality_pct": round(100 * eq / tot, 2),
        "identical_snapshots": sum(1 for r in rows if not r["value_diffs"] and r["structural_ok"]),
        "vn_equal": sum(1 for r in rows if r["vn_equal"]),
        "median_gap_s": sorted(r["gap_s"] for r in rows if r["gap_s"] is not None)[n // 2] if n else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file")
    ap.add_argument("--prefix", default="shadow:")
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--interval", type=float, default=10)
    ap.add_argument("--out")
    ap.add_argument("--summary", help="summarise an existing JSONL file and exit")
    a = ap.parse_args()
    if a.summary:
        rows = [json.loads(line) for line in open(a.summary, encoding="utf-8") if line.strip()]
        print(json.dumps(summarize(rows), indent=1))
        return 0
    if a.env_file:
        load_env(a.env_file)
    r = Redis()
    stop = False
    signal.signal(signal.SIGTERM, lambda *_: globals().__setitem__("_stop", True))
    last_prod = None
    rows = []
    while True:
        prod, shadow = r.mget("live_quotes", f"{a.prefix}live_quotes")
        if prod and shadow and prod.get("fetched_at") != last_prod:
            if last_prod is not None or not a.watch:
                row = compare(prod, shadow)
                row["ts"] = datetime.now().astimezone().isoformat(timespec="seconds")
                rows.append(row)
                line = json.dumps(row, ensure_ascii=False)
                if a.out:
                    with open(a.out, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                print(line, flush=True)
            last_prod = prod.get("fetched_at")
        if not a.watch or stop or globals().get("_stop"):
            break
        time.sleep(a.interval)
    print(json.dumps(summarize(rows)), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
