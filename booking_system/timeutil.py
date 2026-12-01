"""Time: the institution's clock, and the clock-change (DST) rules.

Bookings are local events ("Room 2, Thursday 10:00"), so they are stored as a
local date plus local HH:MM times in the institution's time zone
(``INSTITUTION_TZ``, default Europe/London). That is the right model for
future local events: storing them in UTC would move every booking an hour if
the clock-change rules ever changed. Times on a booking's own timeline (check-in,
collection, return, an admin hold, a loan extension's times) are local too, as
they are compared with the booking's times.

Every other timestamp - when the system recorded or did something (created_at,
updated_at, reviews, sign-ins, codes, emails, the audit log) - is stored in UTC
in ONE format, 'YYYY-MM-DDTHH:MM:SSZ' (version 12; see ``utc_stamp``). In SQL
that is strftime('%Y-%m-%dT%H:%M:%SZ', 'now'); the format sorts in time order.

The one thing that must never happen is reading the *server's* local clock:
on a server set to UTC, every check-in window and no-show would be an hour out
all summer. ``make_clock`` always converts real UTC time to the institution's
time zone and returns a naive local datetime, which is what the booking code
compares against.

Windows has no built-in time-zone database, hence the ``tzdata`` dependency.
"""

import os
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Europe/London"


def institution_tz_name():
    return os.environ.get("APP_TIMEZONE") or os.environ.get("INSTITUTION_TZ", DEFAULT_TZ)


def _utc_now():
    return datetime.now(UTC)


def make_clock(tz_name=None, utc_now=_utc_now):
    """A function returning the current naive local time in the institution."""
    zone = ZoneInfo(tz_name or institution_tz_name())

    def clock():
        return utc_now().astimezone(zone).replace(tzinfo=None)
    return clock


def institution_now():
    return make_clock()()


def local_time_problem(day, hhmm, tz_name=None):
    """Why a local date + time is unusable around a clock change, or None.

    * Spring forward: 01:00-01:59 does not exist on that day in the UK.
    * Fall back: 01:00-01:59 happens twice, so a booking there is ambiguous.
    """
    zone = ZoneInfo(tz_name or institution_tz_name())
    if hhmm == "24:00":
        local = datetime.combine(day + timedelta(days=1), datetime.min.time())
    else:
        hours, minutes = (int(x) for x in hhmm.split(":"))
        local = datetime(day.year, day.month, day.day, hours, minutes)
    first = local.replace(tzinfo=zone, fold=0)
    second = local.replace(tzinfo=zone, fold=1)
    round_trip = first.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
    if round_trip != local:
        return f"{hhmm} does not exist on {day:%d %b %Y} (the clocks go forward)."
    if first.utcoffset() != second.utcoffset():
        return f"{hhmm} happens twice on {day:%d %b %Y} (the clocks go back)."
    return None


UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"                # in SQL: strftime('%Y-%m-%dT%H:%M:%SZ', 'now')


def local_to_utc(local, tz_name=None):
    """A naive institution-local datetime (what the app clock returns) as an
    aware UTC datetime."""
    return local.replace(tzinfo=ZoneInfo(tz_name or institution_tz_name())).astimezone(UTC)


def utc_stamp(local=None, tz_name=None):
    """A record-keeping timestamp as stored: UTC 'YYYY-MM-DDTHH:MM:SSZ'.
    ``local`` is a naive institution-local datetime from the app clock (so tests
    with a fixed clock stay exact); None means now."""
    moment = datetime.now(UTC) if local is None else local_to_utc(local, tz_name)
    return moment.strftime(UTC_FORMAT)


def parse_utc(value):
    """A stored UTC timestamp ('...Z', or the older '... HH:MM:SS') as an aware
    datetime."""
    return datetime.fromisoformat(str(value).strip().replace(" ", "T").rstrip("Z")
                                  ).replace(tzinfo=UTC)


def utc_text_to_local(value, tz_name=None):
    """'2026-11-25T14:03:00Z' or '2026-11-25 14:03:00' (UTC) -> local 'YYYY-MM-DD HH:MM'."""
    if not value:
        return ""
    text = str(value).strip().replace(" ", "T").rstrip("Z")
    try:
        moment = datetime.fromisoformat(text).replace(tzinfo=UTC)
    except ValueError:
        return str(value)
    zone = ZoneInfo(tz_name or institution_tz_name())
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M")


def shift(local, hours=0, days=0, tz_name=None):
    """A naive local time plus real elapsed time, as naive local time. Across a
    clock change, "24 hours after Saturday 10:00" is Sunday 11:00, not 10:00."""
    zone = ZoneInfo(tz_name or institution_tz_name())
    moved = local.replace(tzinfo=zone).astimezone(UTC) + timedelta(hours=hours, days=days)
    return moved.astimezone(zone).replace(tzinfo=None)


def elapsed(earlier, later, tz_name=None):
    """Real time between two naive local times (a timedelta)."""
    zone = ZoneInfo(tz_name or institution_tz_name())
    return (later.replace(tzinfo=zone).astimezone(UTC)
            - earlier.replace(tzinfo=zone).astimezone(UTC))
