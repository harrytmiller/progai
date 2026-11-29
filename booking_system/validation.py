"""Input validation helpers.

Every value that arrives from a form passes through one of these functions
before it reaches the database. They raise ValidationError with a message
that is safe to show to the user.
"""

import re
from datetime import date, datetime


class ValidationError(ValueError):
    """Raised when user input is missing or malformed."""


BOOKING_REASONS = [
    "Individual study",
    "Group project work",
    "Revision / exam preparation",
    "Coursework or assignment",
    "Practical / lab work",
    "Academic support appointment",
    "Accessibility requirement",
    "Other",
]

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_UNI_ID_RE = re.compile(r"^\d{7}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def require(value, field):
    """Return the stripped value, or raise if it is empty."""
    value = (value or "").strip()
    if not value:
        raise ValidationError(f"{field} is required.")
    return value


def parse_date(value, field="Date"):
    value = require(value, field)
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValidationError(f"{field} must be a valid date (YYYY-MM-DD).") from None


def parse_time(value, field="Time"):
    """Validate an HH:MM string and return it unchanged."""
    value = require(value, field)
    if not _TIME_RE.match(value):
        raise ValidationError(f"{field} must be in 24-hour HH:MM format.")
    return value


def to_minutes(hhmm):
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def from_minutes(total):
    return f"{total // 60:02d}:{total % 60:02d}"


def parse_int(value, field, minimum=None, maximum=None):
    value = require(str(value) if value is not None else "", field)
    try:
        number = int(value)
    except ValueError:
        raise ValidationError(f"{field} must be a whole number.") from None
    if minimum is not None and number < minimum:
        raise ValidationError(f"{field} must be at least {minimum}.")
    if maximum is not None and number > maximum:
        raise ValidationError(f"{field} must be no more than {maximum}.")
    return number


def validate_email(value):
    value = require(value, "Email").lower()
    if not _EMAIL_RE.match(value) or len(value) > 254:
        raise ValidationError("Enter a valid email address.")
    return value


def validate_university_id(value):
    value = require(value, "University ID")
    if not _UNI_ID_RE.match(value):
        raise ValidationError("University ID must be exactly 7 digits.")
    return value


def validate_password(value):
    if not value or len(value) < 8:
        raise ValidationError("Password must be at least 8 characters.")
    if not re.search(r"[A-Za-z]", value) or not re.search(r"\d", value):
        raise ValidationError("Password must contain letters and numbers.")
    return value


def validate_name(value, field="Full name", max_len=100):
    value = require(value, field)
    if len(value) > max_len:
        raise ValidationError(f"{field} must be {max_len} characters or fewer.")
    return value


def validate_reason(value):
    value = require(value, "Reason for booking")
    if value not in BOOKING_REASONS:
        raise ValidationError("Choose a reason for booking from the list.")
    return value


def iso(d):
    """Format a date as YYYY-MM-DD."""
    return d.isoformat() if isinstance(d, date) else d
