"""Scheduled checks: one run of the housekeeping job, recorded in
scheduler_runs, with a lock so two runs never overlap.

Every trigger uses this - an ordinary web request (at most every few minutes),
``flask --app run housekeeping`` from cron / Task Scheduler, and the admin's
"Run Scheduled Checks Now" button - and they all run the same production
services (Housekeeping -> BookingService), never a separate copy of the rules.

The lock: starting a run inserts a 'running' row inside BEGIN IMMEDIATE, so
across processes only one can see "nothing running" and start. A run that
crashed leaves its row 'running'; after LOCK_MINUTES it no longer blocks and
is closed off as failed. The checks themselves are idempotent (dedup keys,
conditional status changes), so even a second run would add nothing.
"""

import json
import logging

from ..db import transaction
from ..repositories import AuditRepository
from .housekeeping import Housekeeping

log = logging.getLogger("booking.scheduler")
LOCK_MINUTES = 10
_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
CHECKS = ["upcoming reminders (bookings and event places)", "attendance and completion",
          "device collection (24 h reminder, 48 h release)", "device return reminders",
          "computer requests (auto-release if switched on)", "waiting list",
          "data retention", "clean-up"]


def _automatic_restrictions(conn):
    return sum(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE restricted_by = 'no_show_rule'"
                            ).fetchone()[0]
               for table in ("institutional_students", "institutional_staff"))


def run_scheduled_checks(conn, clock, base_url="", trigger="cli", actor_id=None):
    """Run the checks once (unless a run is already going). Returns the summary
    shown to admins and stored on the run."""
    with transaction(conn):
        busy = conn.execute("SELECT run_id FROM scheduler_runs WHERE status = 'running'"
                            " AND started_at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)",
                            (f"-{LOCK_MINUTES} minutes",)).fetchone()
        if busy:
            summary = {"status": "skipped", "errors": [], "checks": [],
                       "reason": f"run #{busy[0]} is still going"}
            conn.execute(f"INSERT INTO scheduler_runs (trigger, actor_id, started_at,"
                         f" finished_at, status, summary) VALUES (?, ?, {_NOW}, {_NOW},"
                         f" 'skipped', ?)", (trigger, actor_id, json.dumps(summary)))
            return summary
        conn.execute(f"UPDATE scheduler_runs SET status = 'failed', finished_at = {_NOW},"
                     " summary = json_object('errors', json_array('did not finish'))"
                     " WHERE status = 'running'")           # crashed runs, past the lock
        run_id = conn.execute(f"INSERT INTO scheduler_runs (trigger, actor_id, started_at)"
                              f" VALUES (?, ?, {_NOW})", (trigger, actor_id)).lastrowid
    restricted_before = _automatic_restrictions(conn)
    errors = []
    try:
        result = Housekeeping(conn, clock, base_url).run()
    except Exception as err:                       # recorded on the run, never swallowed
        log.exception("Scheduled checks failed (run %s)", run_id)
        result, errors = {}, [f"{type(err).__name__}: {' '.join(str(err).split())[:200]}"]
    summary = {
        "run_id": run_id, "trigger": trigger, "status": "failed" if errors else "ok",
        "checks": CHECKS,
        "bookings_evaluated": result.get("bookings_evaluated", 0)
        + result.get("collection_evaluated", 0) + result.get("loans_evaluated", 0),
        "reminders_queued": sum(result.get(k, 0) for k in (
            "reminders", "collection_reminders", "return_reminders", "overdue_reminders")),
        "devices_released": result.get("devices_released", 0) + result.get("released", 0),
        "completed": result.get("completed", 0), "no_shows": result.get("no_shows", 0),
        "restrictions_applied": max(0, _automatic_restrictions(conn) - restricted_before),
        "errors": errors, "detail": result}
    with transaction(conn):
        conn.execute(f"UPDATE scheduler_runs SET status = ?, finished_at = {_NOW}, summary = ?"
                     " WHERE run_id = ?", (summary["status"], json.dumps(summary), run_id))
        if trigger == "admin":
            AuditRepository(conn).add("scheduled_checks_run", "settings", None, actor_id,
                                      {k: summary[k] for k in (
                                          "run_id", "status", "bookings_evaluated",
                                          "reminders_queued", "devices_released", "completed",
                                          "restrictions_applied")})
    return summary


LATE_MINUTES = 15   # cron runs every 5 minutes; three missed runs is an outage


def health(conn):
    """When the checks last completed, and whether that is too long ago."""
    row = conn.execute("SELECT MAX(finished_at) FROM scheduler_runs WHERE status = 'ok'"
                       ).fetchone()
    minutes = conn.execute("SELECT (julianday('now') - julianday(?)) * 1440", (row[0],)
                           ).fetchone()[0] if row[0] else None
    return {"last_ok_run": row[0], "minutes_since": None if minutes is None else int(minutes),
            "late": minutes is None or minutes > LATE_MINUTES}


def recent_runs(conn, limit=20):
    rows = conn.execute("SELECT * FROM scheduler_runs ORDER BY run_id DESC LIMIT ?",
                        (limit,)).fetchall()
    return [{**dict(r), "summary": json.loads(r["summary"])} for r in rows]
