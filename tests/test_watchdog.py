"""Ingest watchdog: alert when a source stores nothing new for INGEST_STALL_DAYS."""
from datetime import datetime, timedelta, timezone

import pytest

from app import config, db, notify, watchdog


@pytest.fixture
def captured(monkeypatch):
    calls = []
    monkeypatch.setattr(notify, "_post", lambda payload: calls.append(payload) or True)
    return calls


def _ago(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


def _account(service="substack", status="OK"):
    with db.conn() as c:
        c.execute("INSERT INTO connected_accounts (user_id, service, label, cookie, status, created_at) "
                  "VALUES (1, ?, 'a', 'x', ?, ?)", (service, status, db.now_iso()))


def _article(mid, created):
    with db.conn() as c:
        c.execute("INSERT INTO articles (message_id, publication, title, html, created_at) "
                  "VALUES (?, 'P', 'T', '', ?)", (mid, created))


def test_quiet_when_recent(fresh_db, captured):
    _account(); _article("substack:1", _ago(hours=5))
    assert watchdog.run() == 0 and captured == []


def test_alerts_once_then_reminds(fresh_db, captured, monkeypatch):
    _account(); _article("substack:1", _ago(days=3))
    assert watchdog.run() == 1
    assert "Substack has stopped pulling" in captured[0]["embeds"][0]["title"]
    assert watchdog.run() == 0          # inside the reminder window
    db.set_watchdog_alert("substack", _ago(hours=25))
    assert watchdog.run() == 1
    assert "Reminder" in captured[1]["embeds"][0]["title"]


def test_recovery_resets(fresh_db, captured):
    _account(); _article("substack:1", _ago(days=3))
    watchdog.run()
    _article("substack:2", _ago(minutes=1))
    assert watchdog.run() == 0
    assert db.get_watchdog_alert("substack") is None


def test_other_source_does_not_mask(fresh_db, captured):
    """Patreon pulling fine must not hide a dead Substack (Dec 2026)."""
    _account(); _account("patreon")
    _article("substack:1", _ago(days=3)); _article("patreon:1", _ago(hours=1))
    assert watchdog.run() == 1 and len(captured) == 1


def test_skips_without_working_account_or_history(fresh_db, captured):
    _article("substack:1", _ago(days=9))            # no account at all
    _account("patreon", status="STALE: cookie")     # only a dead cookie
    _article("patreon:1", _ago(days=9))
    assert watchdog.run() == 0
    _account()                                      # working account, but...
    with db.conn() as c:
        c.execute("DELETE FROM articles")           # ...nothing ever ingested
    assert watchdog.run() == 0 and captured == []


def test_failed_delivery_retries_and_disable(fresh_db, monkeypatch):
    _account(); _article("substack:1", _ago(days=3))
    monkeypatch.setattr(notify, "_post", lambda p: False)
    assert watchdog.run() == 0 and db.get_watchdog_alert("substack") is None
    monkeypatch.setattr(config, "INGEST_STALL_DAYS", 0)
    monkeypatch.setattr(notify, "_post", lambda p: 1 / 0)
    assert watchdog.run() == 0
