"""In-app notifications plus emails, written to the notification log in the
same transaction as the change that caused them (the "transactional outbox"
pattern): if the change rolls back, no email is ever sent. A logged email is
queued ('pending') until the mail server accepts it - creating the row is not
delivery (services/mail.py sends after the transaction commits).

Each email has a plain-text part and an HTML part (autoescaped, so names and
titles people typed can't inject markup), with the booking's reference,
resource and times, and calendar links for a confirmed booking.
"""

from pathlib import Path

from flask import current_app, has_app_context
from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..calendar import google_calendar_url, has_calendar
from ..permissions import admin_emails
from ..repositories import (
    BookingRepository,
    EmailRepository,
    NotificationRepository,
    SettingsRepository,
    UserRepository,
)
from ..security import outbox_cipher

SIGN_OFF = "\nCampus Resource Booking - Learning Resources team\n"

# Every notification the system sends, by notification_type (the `kind`): each
# is an email (to a deliverable address) and, for an account, an in-app
# notification. A test checks the code sends no kind that isn't listed here.
NOTIFICATION_TYPES = {
    # bookings and requests
    "booking_confirmed": "Booking confirmed",
    "booking_rescheduled": "Booking moved",
    "booking_cancelled": "Booking cancelled (by the person or the team)",
    "resource_closure": "Booking cancelled by a closure or availability change",
    "reminder": "Upcoming booking (or event place) reminder",
    "request_received": "Booking request received",
    "request_approved": "Request approved",
    "request_rejected": "Request declined, or not decided before it started",
    "request_released": "Computer request released unanswered (if switched on)",
    "series_created": "Recurring series booked",
    # staff events
    "event_signup": "Event place confirmed",
    "event_signup_cancelled": "Event place cancelled",
    "event_update": "Event cancelled or moved",
    # device loans
    "device_collected": "Device collected (with when it is due back)",
    "device_returned": "Device returned",
    "collection_reminder": "Device not collected yet",
    "device_released": "Uncollected device released",
    "device_held": "Device kept for the person (admin hold)",
    "return_reminder": "Device due back tomorrow",
    "overdue_reminder": "Device overdue (daily)",
    "extension_requested": "Loan extension requested",
    "extension_approved": "Loan extension approved",
    "extension_declined": "Loan extension declined",
    # no-shows, restrictions and appeals
    "no_show": "No-show warning",
    "restriction_notice": "Booking suspended after no-shows on two days",
    "restriction": "Booking restricted or suspended by an admin",
    "restriction_lifted": "Restriction or suspension lifted",
    "appeal_submitted": "Appeal received",
    "appeal_approved": "Appeal approved",
    "appeal_rejected": "Appeal rejected",
    # accounts and security
    "register_code": "Code to finish registering (OTP)",
    "invite_code": "University account invitation code",
    "login_code": "Two-step sign-in code (OTP)",
    "register_notice": "Registration attempt: details didn't match, or already registered",
    "guest_code": "Code to confirm a guest booking (OTP)",
    "guest_notice": "Guest booking attempt: details didn't match, or has an account",
    "password_reset": "Password reset token",
    "account_created": "Account ready (and guest bookings linked)",
    "password_changed": "Password changed or reset",
    "security_notice": "Sign-in paused, password or two-step sign-in changed",
    "account_moved": "Account moved to a new university record",
    # admins
    "admin_request": "To admins: a request, extension or appeal is waiting",
    "overdue_conflict": "To admins: an overdue device blocks the next booking",
}

_templates = Environment(
    loader=FileSystemLoader(Path(__file__).resolve().parent.parent / "templates" / "email"),
    autoescape=select_autoescape(default=True, default_for_string=True))


def deliverable(address):
    return bool(address) and not address.endswith("@invalid")


class Notifier:
    def __init__(self, conn, base_url=""):
        self.conn = conn
        self.base_url = (base_url or "").rstrip("/")
        self.notifications = NotificationRepository(conn)
        self.emails = EmailRepository(conn)
        self.users = UserRepository(conn)

    def url(self, path):
        return f"{self.base_url}{path}" if path else ""

    def _booking_parts(self, booking_id, recipient_id=None):
        """Reference, resource and times for the email, and calendar links when
        the booking is a real commitment (never a pending request). Only the
        booking's owner gets its private link; someone with an event place gets
        the event's calendar file, which needs them to log in."""
        booking = BookingRepository(self.conn).get(booking_id) if booking_id else None
        if booking is None:
            return [], None
        when = f"{booking['booking_date']} {booking['start_time']}"
        if booking["end_date"] != booking["booking_date"]:
            when += f" to {booking['end_date']} {booking['end_time']}"
        else:
            when += f"-{booking['end_time']}"
        details = [("Reference", f"#{booking['booking_id']}"),
                   ("Resource", ", ".join(x for x in (booking["resource_name"],
                                                       booking["location"]) if x)),
                   ("When", when), ("Status", booking["status"])]
        if booking["booking_type"] == "staff_event" and booking["event_title"]:
            details.insert(1, ("Event", booking["event_title"]))
        calendar = None
        if has_calendar(booking) and booking["status_id"] in (1, 6):
            if booking["user_id"] == recipient_id:
                ics = f"/booking/{booking['manage_token']}/calendar.ics"
            elif booking["booking_type"] == "staff_event":
                ics = f"/events/{booking['booking_id']}/calendar.ics"
            else:
                return details, None
            calendar = {"ics": self.url(ics),
                        "google": google_calendar_url(booking, self.base_url)}
        return details, calendar

    def notify(self, user_id, subject, body, link=None, email=True, kind="general",
               dedup_key=None, booking_id=None, appeal_id=None):
        """Show a notification in the person's account and (optionally) email it.
        ``kind`` is stored as the notification_type (one of NOTIFICATION_TYPES).
        With a ``dedup_key`` it is sent at most once, however often a job runs.
        Returns True if it was sent."""
        # One line, whatever a title or name contained: a line break in an email
        # header would make the mail library refuse to send it.
        subject = " ".join(str(subject).split())[:200]
        user = self.users.get(user_id) if user_id else None
        if user is None or user["anonymised_at"]:
            return False
        if dedup_key and self.emails.has_key(dedup_key):
            return False
        if email and deliverable(user["email"]):
            details, calendar = self._booking_parts(booking_id, user_id)
            text = f"Hello {user['full_name']},\n\n{body}\n"
            if details:
                text += "\n" + "\n".join(f"{label}: {value}" for label, value in details) + "\n"
            if link:
                text += f"\n{self.url(link)}\n"
            if calendar:
                text += (f"\nAdd it to your calendar: {calendar['ics']}\n"
                         f"Google Calendar: {calendar['google']}\n")
            html = _templates.get_template("notification.html").render(
                subject=subject, name=user["full_name"], paragraphs=body.split("\n\n"),
                details=details, link=self.url(link), link_label="Open in Campus Resource Booking",
                calendar=calendar)
            self.emails.queue(user["email"], subject, text + SIGN_OFF, kind,
                              dedup_key=dedup_key, booking_id=booking_id, appeal_id=appeal_id,
                              html_body=html)
        # shortcut: the dedup key lives on the email row, so an account with no
        # deliverable address can see an in-app repeat; add a key to
        # notifications if such accounts appear.
        if not user["is_guest"]:
            self.notifications.add(user_id, subject, body, link)
        return True

    def notify_admins(self, subject, body, link=None, kind="admin_request", booking_id=None,
                      appeal_id=None, exclude_user=None, dedup_key=None, optional=True):
        """Tell every admin (staff accounts listed in ADMIN_EMAILS), in the app and
        by email - never the person the news is about (an admin's own request is
        decided by another admin). ``optional`` alerts (something new waiting for a
        decision) follow the admin_request_alerts setting. Returns how many."""
        if optional and not SettingsRepository(self.conn).get_bool("admin_request_alerts"):
            return 0
        sent = 0
        for admin_id in self.users.admin_ids(admin_emails()):
            if admin_id != exclude_user:
                sent += self.notify(admin_id, subject, body, link, kind=kind,
                                    dedup_key=f"{dedup_key}:{admin_id}" if dedup_key else None,
                                    booking_id=booking_id, appeal_id=appeal_id)
        return sent

    def email(self, address, subject, body, kind="general"):
        """An email to an address that may not belong to an account (codes)."""
        if deliverable(address):
            text = body + "\n" + SIGN_OFF
            encrypt = (kind.endswith("_code") and has_app_context()
                       and (kind == "login_code" or current_app.config["MAIL_BACKEND"] == "smtp"))
            if encrypt:
                text = outbox_cipher(current_app.secret_key).encrypt(text.encode()).decode()
            self.emails.queue(address, subject, text, kind, encrypted=encrypt)
