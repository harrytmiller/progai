"""Housekeeping: the jobs that keep the data honest over time.

Run it with ``flask --app run housekeeping`` (e.g. from cron / Task Scheduler
every 5 minutes). The web app also runs it at most every few minutes from an
ordinary request, so the prototype works without a scheduler. It is safe to
run as often as you like: every step only changes rows that still need it.

1. Attendance: a confirmed booking with no check-in by start + grace minutes
   becomes a No-show (and the person is told); a checked-in booking that has
   ended becomes Completed. If check-in is switched off, ended bookings are
   simply Completed.
2. Reminders: one reminder per booking, `reminder_hours` before it starts.
3. Waiting list: entries whose time has passed expire.
4. Data retention: people with no bookings or logins for `retention_days`
   are anonymised; their (anonymous) booking history is kept for statistics.
5. Clean-up: old login attempts, expired codes, used form tokens and old read
   notifications are deleted.
"""

import logging
from datetime import datetime, timedelta

from ..db import Status, transaction
from ..repositories import (EmailRepository, FormTokenRepository, LoginAttemptRepository,
                            NotificationRepository, SettingsRepository, UserRepository,
                            VerificationCodeRepository)
from .accounts import AccountService
from .booking import BookingService, _ends_at, _starts_at, short_slot

log = logging.getLogger("booking.housekeeping")


class Housekeeping:
    def __init__(self, conn, clock=datetime.now, base_url=""):
        self.conn = conn
        self.clock = clock
        self.service = BookingService(conn, clock, base_url)
        self.settings = SettingsRepository(conn)

    def run(self):
        now = self.clock()
        today, time_now = now.date().isoformat(), now.strftime("%H:%M")
        summary = {"no_shows": 0, "completed": 0, "reminders": 0, "waitlist_expired": 0,
                   "anonymised": 0, "purged": 0}
        bookings = self.service.bookings
        with transaction(self.conn):
            required = self.settings.get_bool("checkin_required")
            grace = timedelta(minutes=self.settings.get_int("checkin_grace_minutes", 15))
            for b in bookings.confirmed_started_before(today, time_now):
                ended = _ends_at(b) <= now
                if b["checked_in_at"] or not required:
                    if ended:
                        bookings.update(b["booking_id"], status_id=Status.COMPLETED)
                        self.service.events.add(b["booking_id"], None, "status_changed",
                                                "Confirmed -> Completed")
                        summary["completed"] += 1
                elif _starts_at(b) + grace < now:      # check-in is allowed until then
                    self.service._record_no_show(b, None)
                    summary["no_shows"] += 1

            until = now + timedelta(hours=self.settings.get_int("reminder_hours", 24))
            for b in bookings.due_reminders(today, time_now, until.date().isoformat(),
                                            until.strftime("%H:%M")):
                self.service.notifier.notify(
                    b["user_id"], f"Reminder: {b['resource_name']} {short_slot(b)}",
                    f"This is a reminder of your booking #{b['booking_id']}: "
                    f"{b['resource_name']} ({b['location'] or 'location TBC'}), "
                    f"{short_slot(b)}. Check in when you arrive, or cancel it if you no longer "
                    "need it so someone else can use the space.",
                    self.service._manage_link(b))
                bookings.update(b["booking_id"], reminder_sent_at=now.isoformat(timespec="minutes"))
                summary["reminders"] += 1

            summary["waitlist_expired"] = self.service.waitlist.expire_before(today, time_now)

            cutoff = (now.date() - timedelta(days=self.settings.get_int("retention_days", 730)))
            accounts = AccountService(self.conn, self.clock)
            for row in UserRepository(self.conn).inactive_since(cutoff.isoformat()):
                accounts.anonymise(row["user_id"], actor_id=None)
                summary["anonymised"] += 1

            month_ago = (now - timedelta(days=30)).isoformat(timespec="seconds")
            summary["purged"] += LoginAttemptRepository(self.conn).delete_before(month_ago)
            summary["purged"] += VerificationCodeRepository(self.conn).delete_expired(
                now.isoformat(timespec="seconds"))
            summary["purged"] += FormTokenRepository(self.conn).delete_before(
                (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"))
            summary["purged"] += EmailRepository(self.conn).delete_sent_before(
                (now - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S"))
            summary["purged"] += NotificationRepository(self.conn).delete_read_before(
                (now - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S"))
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
