"""Who may do what. Every route checks permissions through ``can()`` or the
``permission_required`` decorator, so this table is the single source of truth.

| Permission               | Student | Staff | Admin |
|--------------------------|:-------:|:-----:|:-----:|
| book                     |   yes   |  yes  |  yes  |
| join_waitlist            |   yes   |  yes  |  yes  |
| view_department_bookings |         |  yes  |  yes  |
| mark_attendance          |         |  yes  |  yes  |
| create_recurring         |         |  yes  |  yes  |
| view_department_analytics|         |  yes  |  yes  |
| manage_bookings          |         |       |  yes  |
| manage_resources         |         |       |  yes  |
| manage_users             |         |       |  yes  |
| manage_settings          |         |       |  yes  |
| view_analytics           |         |       |  yes  |
| view_audit_log           |         |       |  yes  |

Admin is not a role stored on an account. An admin is a member of staff whose
email address is listed in ADMIN_EMAILS (set in the .env file, read when the
app starts), on an account linked to their staff record. They keep every staff
permission - they book as the staff they are, under staff limits - and gain the
admin ones on top. Removing an address from ADMIN_EMAILS (and restarting) takes
admin access away; nothing in the database has to change.

Staff see and act on bookings only for resources owned by their own
department; admins see everything. Students only ever see their own bookings.
"""

import re

from flask import has_request_context

STUDENT = frozenset({"book", "join_waitlist"})
STAFF = STUDENT | {"view_department_bookings", "mark_attendance", "create_recurring",
                   "view_department_analytics"}
# What admin access adds on top of a staff account
ADMIN_ONLY = frozenset({"manage_bookings", "manage_resources", "manage_users",
                        "manage_settings", "view_analytics", "view_audit_log"})

ROLE_PERMISSIONS = {"student": STUDENT, "staff": STAFF}


# What each role books (the booking service enforces it; pages use it to show
# people only what they can book). Admins book as staff.
BOOKABLE_CATEGORIES = {
    "student": ("study_room", "physical_device", "support_session", "specialist_equipment"),
    "staff": ("lab_classroom", "physical_device", "support_session", "specialist_equipment"),
}


def bookable_categories(role):
    return BOOKABLE_CATEGORIES.get(role, ())


# ------------------------------------------------------------------ admins
# The addresses in ADMIN_EMAILS. create_app() sets this once at start-up (every
# worker process does the same); tests set it for themselves.
_admin_emails = frozenset()


def parse_admin_emails(value):
    """ADMIN_EMAILS as written in .env: addresses separated by commas, semicolons
    or spaces (a list also works). Returns lower-case addresses; raises
    ValueError naming anything that isn't an email address, so a typo stops the
    app starting instead of silently leaving someone out."""
    from .validation import ValidationError, validate_email
    if value is None:
        return frozenset()
    items = value if isinstance(value, (list, tuple, set, frozenset)) \
        else re.split(r"[,;\s]+", str(value))
    emails, invalid = set(), []
    for item in items:
        item = str(item).strip()
        if not item:
            continue
        try:
            emails.add(validate_email(item))
        except ValidationError:
            invalid.append(item)
    if invalid:
        raise ValueError("not an email address: " + ", ".join(invalid))
    return frozenset(emails)


def configure_admins(emails):
    """Set who has admin access (create_app passes ADMIN_EMAILS)."""
    global _admin_emails
    _admin_emails = frozenset(e.lower() for e in emails)


def admin_emails():
    return _admin_emails


def _value(user, key):
    try:
        return user[key]
    except (KeyError, IndexError):
        return None


def is_admin(user):
    """Admin access: an account (not a guest, not erased) of a member of staff,
    linked to their staff record, whose email is listed in ADMIN_EMAILS. The
    link means the university's staff directory vouches for them, and signing
    up proved they own the address."""
    if not user or not _admin_emails:
        return False
    return (_value(user, "role") == "staff" and bool(_value(user, "staff_id"))
            and not _value(user, "is_guest") and not _value(user, "anonymised_at")
            and str(_value(user, "email") or "").lower() in _admin_emails)


# ------------------------------------------------------------- the checks
def admin_mfa_pending(user):
    return is_admin(user) and has_request_context() and not _value(user, "mfa_enabled")


def permissions_of(user):
    if not user:
        return frozenset()
    granted = ROLE_PERMISSIONS.get(_value(user, "role"), frozenset())
    return granted | ADMIN_ONLY if is_admin(user) and not admin_mfa_pending(user) else granted


def can(user, permission):
    return permission in permissions_of(user)


def role_can(role, permission):
    """The table for a role alone: the person a booking is FOR (an account,
    a verified guest or someone an admin books for) may not be logged in."""
    return permission in ROLE_PERMISSIONS.get(role, frozenset())


def policy_role(user):
    """Which fair-use limits apply: 'student' or 'staff' (guests follow the
    student rules). Admins book for themselves as staff, under staff limits;
    only booking for someone else from the admin pages skips the limits."""
    if user is None:
        return "student"
    return "staff" if user["role"] == "staff" else "student"


def can_record_attendance(user, booking):
    """Who may record whether people came. Admins: any booking. Staff: bookings
    of their department's resources, and the places at events they host. Nobody
    records whether they came to a booking of their own - someone else does, so
    a no-show can't be waved away. Used by the staff pages AND the services, so
    the two can never disagree."""
    if not user:
        return False
    if booking["booking_type"] == "staff_event":      # the places at the event
        return can(user, "manage_bookings") or (
            can(user, "mark_attendance") and booking["user_id"] == user["user_id"])
    if booking["user_id"] == user["user_id"]:
        return False
    if can(user, "manage_bookings"):
        return True
    if not can(user, "mark_attendance"):
        return False
    return can_manage_resource_bookings(user, booking["resource_department_id"])


def can_manage_resource_bookings(user, resource_department_id):
    """Admins: any resource. Staff: only resources owned by their department."""
    if can(user, "manage_bookings"):
        return True
    return (can(user, "view_department_bookings") and user["department_id"] is not None
            and user["department_id"] == resource_department_id)
