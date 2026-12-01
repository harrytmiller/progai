"""Calendar files (RFC 5545) and "Add to Google Calendar" links for bookings.

Times are stored as the institution's local wall clock; here they become UTC
(``...Z``), so no VTIMEZONE block is needed and a clock change can't shift an
event. The UID is stable per booking and SEQUENCE is the booking's, which goes
up whenever it is moved, so calendars update the same entry. A cancelled
booking gives a file with STATUS:CANCELLED (and a higher SEQUENCE).
"""

from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlencode, urlsplit
from zoneinfo import ZoneInfo

from .db import Status
from .timeutil import institution_tz_name
from .validation import to_minutes

PRODID = "-//Campus Resource Booking//Bookings//EN"
# Never a calendar entry: a request still waiting for approval, or one declined
NO_CALENDAR = (Status.PENDING_APPROVAL, Status.REJECTED)


def has_calendar(booking):
    return booking["status_id"] not in NO_CALENDAR


def _utc(day, hhmm, tz_name=None):
    local = datetime.fromisoformat(f"{day}T00:00") + timedelta(minutes=to_minutes(hhmm))
    return local.replace(tzinfo=ZoneInfo(tz_name or institution_tz_name())).astimezone(
        UTC)


def _stamp(moment):
    return moment.strftime("%Y%m%dT%H%M%SZ")


def _times(booking, tz_name=None):
    start = _utc(booking["booking_date"], booking["start_time"], tz_name)
    if booking["end_date"] == "9999-12-31":       # an open-ended loan: the collection only
        return start, start + timedelta(minutes=30)
    return (start,
            _utc(booking["end_date"] or booking["booking_date"], booking["end_time"], tz_name))


def _escape(text):
    return (str(text or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\n").replace("\n", "\\n"))


def _fold(line):
    """RFC 5545 3.1: at most 75 octets a line; a continuation starts with a
    space. Never splits a UTF-8 character."""
    parts, current = [], ""
    for ch in line:
        limit = 75 if not parts else 74
        if len((current + ch).encode("utf-8")) > limit:
            parts.append(current)
            current = ch
        else:
            current += ch
    parts.append(current)
    return "\r\n ".join(parts)


def summary(booking):
    if booking["booking_type"] == "staff_event":
        return booking["event_title"] or f"Event in {booking['resource_name']}"
    if booking["booking_type"] in ("device_loan", "computer_request"):
        return f"{booking['resource_name']} loan"
    return f"{booking['resource_name']} booking"


def _location(booking):
    return ", ".join(x for x in (booking["resource_name"], booking["location"]) if x)


def _details(booking, base_url=""):
    lines = [f"Reference #{booking['booking_id']}"]
    if booking["booking_type"] == "staff_event" and booking["event_description"]:
        lines.append(booking["event_description"])
    elif booking["reason"]:
        lines.append(booking["reason"])
    if booking["booking_type"] in ("device_loan", "computer_request"):
        lines.append("Collect it from the desk at the start; return it by the end.")
    if base_url:
        lines.append(f"Manage it: {base_url.rstrip('/')}/account/")
    return "\n".join(lines)


def ics_for(booking, base_url, now_local, tz_name=None):
    """The booking as a one-event iCalendar file (UTF-8 bytes, CRLF lines)."""
    host = urlsplit(base_url or "").hostname or "campus-booking.invalid"
    start, end = _times(booking, tz_name)
    stamp = now_local.replace(tzinfo=ZoneInfo(tz_name or institution_tz_name())).astimezone(
        UTC)
    cancelled = booking["status_id"] in Status.NON_BLOCKING
    sequence = (booking["sequence"] or 0) + (1 if cancelled else 0)
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", "BEGIN:VEVENT",
             f"UID:booking-{booking['booking_id']}@{host}",
             f"DTSTAMP:{_stamp(stamp)}", f"DTSTART:{_stamp(start)}", f"DTEND:{_stamp(end)}",
             f"SUMMARY:{_escape(summary(booking))}",
             f"DESCRIPTION:{_escape(_details(booking, base_url))}",
             f"LOCATION:{_escape(_location(booking))}",
             f"STATUS:{'CANCELLED' if cancelled else 'CONFIRMED'}", f"SEQUENCE:{sequence}",
             "END:VEVENT", "END:VCALENDAR"]
    return ("\r\n".join(_fold(line) for line in lines) + "\r\n").encode("utf-8")


def google_calendar_url(booking, base_url="", tz_name=None):
    """A pre-filled Google Calendar page (no sign-in to Google needed to build it)."""
    start, end = _times(booking, tz_name)
    params = {"action": "TEMPLATE", "text": summary(booking),
              "dates": f"{_stamp(start)}/{_stamp(end)}",
              "details": _details(booking, base_url), "location": _location(booking)}
    return ("https://calendar.google.com/calendar/render?"
            + urlencode(params, quote_via=lambda value, *_: quote(value, safe="")))
