"""Ingest watchdog: Discord alert when a source stops pulling new items.

A sync can "succeed" with 0 new items forever (Substack's Dec 2026 archive API
change 400ed every request and each run still logged OK), so job status alone
can't catch a dead ingester. This checks the newest stored item per source.
"""
import logging
from datetime import datetime, timedelta, timezone

from . import config, db, notify

log = logging.getLogger("stackdock.watchdog")

# service -> (display name, message_id/guid prefix)
SOURCES = {"substack": ("Substack", "substack:"), "patreon": ("Patreon", "patreon:")}


def _parse(ts: str | None) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None
    if dt and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def run() -> int:
    """Returns the number of alerts sent. Per source: alert once it has gone
    INGEST_STALL_DAYS without a new item, re-alert every STALE_REMINDER_HOURS,
    go quiet (and reset) as soon as something new lands."""
    if config.INGEST_STALL_DAYS <= 0:
        return 0
    now = datetime.now(timezone.utc)
    sent = 0
    for service, (name, prefix) in SOURCES.items():
        accounts = db.list_accounts(service=service)
        # no working account: nothing to pull (dead cookies have their own alert)
        if not any(not (a["status"] or "").startswith("STALE") for a in accounts):
            continue
        last = _parse(db.last_ingest_at(prefix))
        if last is None:
            continue  # never ingested anything: not a stall
        if last > now - timedelta(days=config.INGEST_STALL_DAYS):
            db.clear_watchdog_alert(service)
            continue
        alerted = _parse(db.get_watchdog_alert(service))
        if alerted and alerted > last:
            if config.STALE_REMINDER_HOURS <= 0:
                continue
            if alerted > now - timedelta(hours=config.STALE_REMINDER_HOURS):
                continue
        days = (now - last).total_seconds() / 86400
        log.warning("%s: no new items for %.1f days", name, days)
        if notify.notify_ingest_stall(name, days, last, reminder=bool(alerted and alerted > last)):
            db.set_watchdog_alert(service, now.isoformat())
            sent += 1
    return sent
