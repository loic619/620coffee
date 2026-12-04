"""ACAPHE poller -> trade book tick (frontend/app/api/watch/book/tick).

After a healthy live_quotes push the poller nudges the site to evaluate the
fixation orders. Pinned here: no call unless both env values are set; the
bearer is the tick token; a failure never breaks the tick and never prints the
URL or the token; degraded and VN-only ticks do not nudge.

Ported from 619 backend/scraper/tests/test_acaphe_book_tick.py (619 #2151)
with the poller change itself, so the two copies stay in step.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "fetch"))

from scraper import acaphe_poller as m  # noqa: E402

URL = "https://site.invalid/api/watch/book/tick"
TOKEN = "fake-tick-token-not-real"


class _Resp:
    def __init__(self, ok=True, status_code=200):
        self.ok = ok
        self.status_code = status_code


def test_no_call_when_not_configured(monkeypatch):
    calls = []
    monkeypatch.setattr(m.requests, "post", lambda *a, **k: calls.append((a, k)))
    for url, token in (("", ""), (URL, ""), ("", TOKEN)):
        monkeypatch.setattr(m, "BOOK_TICK_URL", url)
        monkeypatch.setattr(m, "BOOK_TICK_TOKEN", token)
        m._tick_book()
    assert calls == []


def test_posts_with_the_tick_bearer(monkeypatch):
    calls = []
    monkeypatch.setattr(m, "BOOK_TICK_URL", URL)
    monkeypatch.setattr(m, "BOOK_TICK_TOKEN", TOKEN)
    monkeypatch.setattr(m.requests, "post", lambda url, **k: calls.append((url, k)) or _Resp())
    m._tick_book()
    assert len(calls) == 1
    url, kw = calls[0]
    assert url == URL
    assert kw["headers"] == {"Authorization": f"Bearer {TOKEN}"}
    assert kw["timeout"] <= 5


def test_failure_is_swallowed_and_secrets_not_printed(monkeypatch, capsys):
    monkeypatch.setattr(m, "BOOK_TICK_URL", URL)
    monkeypatch.setattr(m, "BOOK_TICK_TOKEN", TOKEN)

    def boom(url, **k):
        raise ConnectionError(f"cannot reach {url} with {k['headers']}")

    monkeypatch.setattr(m.requests, "post", boom)
    m._tick_book()
    monkeypatch.setattr(m.requests, "post", lambda url, **k: _Resp(ok=False, status_code=503))
    m._tick_book()
    out = capsys.readouterr().out
    assert "ConnectionError" in out and "503" in out  # positive control: it did report
    assert TOKEN not in out and URL not in out


def _run_tick(monkeypatch, tmp_path, rows, vn_only=False):
    ticks = []
    monkeypatch.setattr(m, "OUTPUT", tmp_path / "acaphe_live.json")
    monkeypatch.setattr(m, "VIETNAM_LAST", tmp_path / "vietnam_last.json")
    monkeypatch.setattr(m, "DATABASE_URL", "")
    monkeypatch.setattr(m, "VN_ONLY", vn_only)
    monkeypatch.setattr(m, "_push_redis", lambda data, key=m.REDIS_KEY, ttl_s=None: None)
    monkeypatch.setattr(m, "_get_redis", lambda key: None)
    monkeypatch.setattr(m, "_tick_book", lambda: ticks.append(1))

    class _Get:
        status_code = 200
        text = ""

        def raise_for_status(self):
            return None

        def json(self):
            return rows

    monkeypatch.setattr(m.requests, "get", lambda *a, **k: _Get())
    assert m.fetch_and_save({}) is True
    return ticks


PRICED_ROWS = [
    {"stt": 0, "Month": "RF 01/27", "Last": "4000", "Change": "10"},
    {"stt": 1, "Month": "AH 03/27", "Last": "300.5", "Change": "1"},
]


def test_healthy_push_nudges_the_book(monkeypatch, tmp_path):
    assert _run_tick(monkeypatch, tmp_path, PRICED_ROWS) == [1]


def test_degraded_or_vn_only_tick_does_not(monkeypatch, tmp_path):
    unpriced = [{"stt": 0, "Month": "RF 01/27", "Last": ""}, {"stt": 1, "Month": "AH 03/27", "Last": ""}]
    assert _run_tick(monkeypatch, tmp_path, unpriced) == []
    assert _run_tick(monkeypatch, tmp_path, PRICED_ROWS, vn_only=True) == []
