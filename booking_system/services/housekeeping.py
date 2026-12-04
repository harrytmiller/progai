"""Housekeeping: the jobs that keep the data honest over time.

Run it with ``flask --app run housekeeping`` (e.g. from cron / Task Scheduler
every 5 minutes). The web app also runs it at most every few minutes from an
ordinary request, so the prototype works without a scheduler. It is safe to
run as often as you like: every step only changes rows that still need it.

1. Attendance (rooms, labs, classrooms): a confirmed booking with no check-in
   by start + grace minutes becomes a No-show (one penalty; the no-show rule);
   a checked-in booking that has ended becomes Completed. If check-in is
   switched off, ended bookings are simply Completed.
   Devices instead: a collection reminder 24 h after the start, released as a
   no-show at 48 h (or when an admin's hold ends); return reminders the day
   before the due date and each day it is overdue. Pending computer requests
   are released unanswered only if `computer_request_auto_release` is on.
2. Reminders: one per booking, and one per event place, `reminder_hours`
   before it starts (only for what is still to come: a missed run never sends
   reminders for the past).
3. Data retention: people with no bookings or logins for `retention_days`
   are anonymised; their (anonymous) booking history is kept for statistics.
4. Clean-up: old login attempts, expired codes, used form tokens, old read
   notifications, sent and undeliverable emails after 90 days, and audit
   records older than `audit_retention_days` (at least a year) are deleted.
   The cron/Task Scheduler run does all of this with no website traffic.
"""

import logging
from datetime import datetime, timedelta

from ..db import transaction
from ..permissions import admin_emails
from ..repositories import (
    AuditRepository,
    EmailRepository,
    FormTokenRepository,
    LoginAttemptRepository,
    NotificationRepository,
    PasswordResetRepository,
    SettingsRepository,
    UserRepository,
    VerificationCodeRepository,
)
from ..security import epoch_ms
from ..timeutil import institution_now, utc_stamp
from .accounts import AccountService
from .booking import BookingService
from .common import DEVICE_TYPES, _ends_at, _starts_at, short_slot

log = logging.getLogger("booking.housekeeping")


class Housekeeping:
    def __init__(self, conn, clock=institution_now, base_url=""):
        self.conn = conn
        self.clock = clock
        self.service = BookingService(conn, clock, base_url)
        self.settings = SettingsRepository(conn)

    def run(self):
        now = self.clock()
        today, time_now = now.date().isoformat(), now.strftime("%H:%M")
        summary = {"no_shows": 0, "completed": 0, "reminders": 0,
                   "anonymised": 0, "purged": 0}
        bookings = self.service.bookings
        with transaction(self.conn):
            required = self.settings.get_bool("checkin_required")
            grace = timedelta(minutes=self.settings.get_int("checkin_grace_minutes", 15))
            # Every status change goes through the BookingService state machine,
            # which also audits it and keeps the directory's no-show count in step.
            summary["released"] = self.service.release_expired_holds()
            summary["suspensions_ended"] = self.service.lift_expired_restrictions()
            summary["requests_expired"] = self.service.expire_requests()
            started = bookings.confirmed_started_before(today, time_now)
            summary["bookings_evaluated"] = len(started)
            for b in started:
                if b["booking_type"] in DEVICE_TYPES:
                    continue                   # collection_checks / return_checks below
                ended = _ends_at(b) <= now
                if b["checked_in_at"] or not required:
                    if ended:
                        self.service.complete(b)
                        summary["completed"] += 1
                elif _starts_at(b) + grace < now:      # check-in is allowed until then
                    self.service.record_no_show(b, reason="did not check in")
                    summary["no_shows"] += 1
            summary.update(self.service.collection_checks())
            summary.update(self.service.return_checks())

            until = now + timedelta(hours=self.settings.get_int("reminder_hours", 24))
            for b in bookings.due_reminders(today, time_now, until.date().isoformat(),
                                            until.strftime("%H:%M")):
                arrive = ("Collect it from the desk at the start" if b["booking_type"]
                          in DEVICE_TYPES else "Check in when you arrive")
                self.service.notifier.notify(
                    b["user_id"], f"Reminder: {b['resource_name']} {short_slot(b)}",
                    f"This is a reminder of your booking #{b['booking_id']}: "
                    f"{b['resource_name']} ({b['location'] or 'location TBC'}), "
                    f"{short_slot(b)}. {arrive}, or cancel it if you no longer "
                    "need it so someone else can use it.",
                    self.service.manage_link(b), kind="reminder",
                    booking_id=b["booking_id"])
                self.service.mark_reminded(b["booking_id"])
                summary["reminders"] += 1
            for e in bookings.events_starting(now.isoformat(timespec="minutes"),
                                              until.isoformat(timespec="minutes")):
                for a in self.service.attendees.for_event(e["booking_id"]):
                    if a["status"] == "confirmed" and self.service.notifier.notify(
                            a["user_id"], f"Reminder: {e['event_title'] or 'event'} "
                            f"{short_slot(e)}",
                            f"This is a reminder of your place at "
                            f"{e['event_title'] or 'the event'} in {e['resource_name']} "
                            f"({e['location'] or 'location TBC'}), {short_slot(e)}. Give up "
                            "your place on the Events page if you can't come.", "/events",
                            kind="reminder",
                            dedup_key=f"event_reminder:{a['attendee_id']}:{e['sequence']}",
                            booking_id=e["booking_id"]):
                        summary["reminders"] += 1

            cutoff = (now.date() - timedelta(days=self.settings.get_int("retention_days", 730)))
            accounts = AccountService(self.conn, self.clock)
            for row in UserRepository(self.conn).inactive_since(cutoff.isoformat(),
                                                                admin_emails()):
                accounts.anonymise(row["user_id"], actor_id=None)
                summary["anonymised"] += 1

            # record-keeping timestamps are all UTC 'YYYY-MM-DDTHH:MM:SSZ' (v12)
            summary["purged"] += LoginAttemptRepository(self.conn).delete_before(
                utc_stamp(now - timedelta(days=30)))
            summary["purged"] += VerificationCodeRepository(self.conn).delete_expired(
                utc_stamp(now))
            summary["purged"] += PasswordResetRepository(self.conn).delete_expired(epoch_ms())
            summary["purged"] += FormTokenRepository(self.conn).delete_before(
                utc_stamp(now - timedelta(days=2)))
            summary["purged"] += EmailRepository(self.conn).delete_sent_before(
                utc_stamp(now - timedelta(days=90)))
            summary["purged"] += EmailRepository(self.conn).delete_failed_before(
                utc_stamp(now - timedelta(days=90)))
            audit_days = self.settings.get_int("audit_retention_days", 2190)
            if audit_days >= 365:
                summary["purged"] += AuditRepository(self.conn).delete_before(
                    utc_stamp(now - timedelta(days=audit_days)))
            summary["purged"] += NotificationRepository(self.conn).delete_read_before(
                utc_stamp(now - timedelta(days=90)))
            # the record of scheduled runs (one every few minutes) is kept for 90 days
            summary["purged"] += self.conn.execute(
                "DELETE FROM scheduler_runs WHERE status != 'running' AND started_at <"
                " strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-90 days')").rowcount
            self.settings.set("last_housekeeping", now.isoformat(timespec="seconds"))
        if any(summary.values()):
            log.info("Housekeeping: %s", summary)
        return summary

    def due(self, interval_minutes):
        last = self.settings.get("last_housekeeping")
        if not last:
            return True
        try:
            return self.clock() - datetime.fromisoformat(last) >= timedelta(minutes=interval_minutes)
        except ValueError:
            return True
