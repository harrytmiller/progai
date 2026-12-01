"""Input validation: the one place that turns raw form text into safe values.

Every value that arrives from a form or query string passes through one of
these functions before it reaches a service or the database. They raise
ValidationError with a message that is safe to show to the user. Routes
never call int() or strptime() themselves.
"""

import re
from datetime import date, datetime, timedelta

from .db import BOOKING_REASONS


class ValidationError(ValueError):
    """Raised when user input is missing or malformed. ``code`` is the stable
    machine-readable reason (see codes.py)."""

    def __init__(self, message, code="VALIDATION_FAILED"):
        super().__init__(message)
        self.code = code


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_INSTITUTIONAL_ID_RE = re.compile(r"^[0-9A-Z]{4,20}$")
ROLES = ("student", "staff")         # the only roles anyone can ask for; admins are made by an admin
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
DAY_MINUTES = 24 * 60

# A short list of the most common passwords (full lists have millions; this
# blocks the obvious ones without shipping a large file).
COMMON_PASSWORDS = {
    "password", "password1", "password12", "password123", "password1234", "passw0rd",
    "qwerty123", "qwertyuiop", "1q2w3e4r5t", "letmein123", "welcome123", "iloveyou1",
    "abc123456", "abcd1234", "abcdefg1", "admin1234", "administrator", "student123",
    "student1234", "university1", "changeme123", "monkey1234", "football1", "dragon1234",
    "sunshine1", "princess1", "trustno1", "baseball1", "superman1", "123456789a",
}


def require(value, field):
    """Return the stripped value, or raise if it is empty."""
    value = (value or "").strip() if isinstance(value, str) or value is None else str(value)
    if not value:
        raise ValidationError(f"{field} is required.")
    return value


def parse_date(value, field="Date"):
    if isinstance(value, date):
        return value
    value = require(value, field)
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValidationError(f"{field} must be a valid date (YYYY-MM-DD).") from None


def parse_optional_date(value, field="Date"):
    return None if not (value or "").strip() else parse_date(value, field)


def parse_time(value, field="Time"):
    """Validate an HH:MM string (00:00-23:59) and return it unchanged."""
    value = require(value, field)
    if not _TIME_RE.match(value):
        raise ValidationError(f"{field} must be in 24-hour HH:MM format.")
    return value


def parse_end_time(value, field="End time"):
    """Like parse_time, but also accepts 24:00 (midnight at the end of the day)."""
    value = require(value, field)
    return value if value == "24:00" else parse_time(value, field)


def to_minutes(hhmm):
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def from_minutes(total):
    return f"{total // 60:02d}:{total % 60:02d}"


def validate_time_range(start, end):
    """Both times valid and 00:00 <= start < end <= 24:00."""
    start = parse_time(start, "Start time")
    end = parse_end_time(end, "End time")
    if to_minutes(end) <= to_minutes(start):
        raise ValidationError("End time must be after start time.")
    return start, end


def end_after(day, start, duration_minutes):
    """(end date, end time) of a booking starting at `start` on `day`. It may
    end after midnight; whether the space is open then is a booking rule."""
    end = to_minutes(start) + duration_minutes
    if end <= DAY_MINUTES:
        return day, from_minutes(end)
    if end - DAY_MINUTES > DAY_MINUTES:
        raise ValidationError("A booking can last at most 24 hours.")
    return day + timedelta(days=1), from_minutes(end - DAY_MINUTES)



def parse_int(value, field, minimum=None, maximum=None):
    value = require(str(value) if value is not None else "", field)
    try:
        number = int(value)
    except ValueError:
        raise ValidationError(f"{field} must be a whole number.") from None
    if not -(2 ** 63) <= number < 2 ** 63:       # beyond what the database can store
        raise ValidationError(f"{field} is out of range.")
    if minimum is not None and number < minimum:
        raise ValidationError(f"{field} must be at least {minimum}.")
    if maximum is not None and number > maximum:
        raise ValidationError(f"{field} must be no more than {maximum}.")
    return number


def parse_optional_int(value, field, minimum=None, maximum=None):
    if value is None or str(value).strip() in ("", "0"):
        return None
    return parse_int(value, field, minimum, maximum)


def parse_choice(value, choices, field):
    value = (value or "").strip()
    if value not in choices:
        raise ValidationError(f"Choose a valid {field.lower()}.")
    return value


def parse_bool(value):
    return str(value or "").strip().lower() in ("1", "on", "true", "yes")


def parse_id_in(value, allowed_ids, field):
    """An optional foreign-key choice that must exist (e.g. a department)."""
    number = parse_optional_int(value, field, 1)
    if number is not None and number not in allowed_ids:
        raise ValidationError(f"Choose a {field.lower()} from the list.")
    return number


def validate_email(value):
    value = require(value, "Email").lower()
    if not _EMAIL_RE.match(value) or len(value) > 254:
        raise ValidationError("Enter a valid email address.")
    return value



def validate_institutional_id(value, field="Student number or staff ID"):
    """A university identifier: kept as text (leading zeros matter), upper-cased."""
    value = require(value, field).upper().replace(" ", "")
    if not _INSTITUTIONAL_ID_RE.match(value):
        raise ValidationError(f"{field} must be 4-20 letters or digits.")
    return value


def parse_role(value):
    """Student or staff. Anything else (e.g. 'admin') is refused, never assumed."""
    value = (value or "").strip().lower()
    if value not in ROLES:
        raise ValidationError("Choose whether you are a student or a member of staff.")
    return value


def validate_password(value, email="", full_name=""):
    """At least 10 characters, letters and numbers, not a common password and
    not built from the person's own email or name."""
    if not value or len(value) < 10:
        raise ValidationError("Password must be at least 10 characters.")
    if len(value) > 256:   # long passphrases welcome; Argon2 never truncates
        raise ValidationError("Password must be 256 characters or fewer.")
    if not re.search(r"[A-Za-z]", value) or not re.search(r"\d", value):
        raise ValidationError("Password must contain letters and numbers.")
    lowered = value.lower()
    if lowered in COMMON_PASSWORDS:
        raise ValidationError("That password is too common. Choose something less guessable.")
    personal = [email.split("@")[0].lower()] if email else []
    personal += [part.lower() for part in (full_name or "").split() if len(part) >= 4]
    if any(p and len(p) >= 4 and p in lowered for p in personal):
        raise ValidationError("Password must not contain your name or email.")
    return value


def validate_name(value, field="Full name", max_len=100):
    value = require(value, field)
    if len(value) > max_len:
        raise ValidationError(f"{field} must be {max_len} characters or fewer.")
    return value


def validate_optional_text(value, field, max_len=120):
    value = (value or "").strip()
    if len(value) > max_len:
        raise ValidationError(f"{field} must be {max_len} characters or fewer.")
    return value


def validate_reason(value):
    value = require(value, "Reason for booking")
    if value not in BOOKING_REASONS:
        raise ValidationError("Choose a reason for booking from the list.")
    return value


def safe_csv_cell(value):
    """Stop spreadsheet apps running a cell as a formula (CSV injection)."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def iso(d):
    """Format a date as YYYY-MM-DD."""
    return d.isoformat() if isinstance(d, date) else d
