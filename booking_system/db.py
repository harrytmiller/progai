"""Database connection, transactions and schema migrations.

SQLite is used because it is a full relational database that ships with
Python, so the prototype runs anywhere without a separate server.

Transactions
    Connections run in autocommit mode: a single statement commits on its
    own. Anything that must be all-or-nothing runs inside ``transaction(conn)``,
    which starts ``BEGIN IMMEDIATE`` (taking SQLite's write lock straight away,
    so two requests can't both check a slot and then both book it) and commits
    or rolls back as a unit. Nested calls become SAVEPOINTs. Within one
    process, writers wait one at a time on a blocking lock instead of
    racing for SQLite's (which polls, so some lose repeatedly); see
    ``_write_gate``.

Migrations
    ``PRAGMA user_version`` records the schema version. ``init_db`` creates a
    fresh database at the latest version, or upgrades an older one (after
    taking a backup copy). Migrations only ever move forward.
"""

import itertools
import logging
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar
from zoneinfo import ZoneInfo

from .timeutil import UTC_FORMAT, institution_tz_name

log = logging.getLogger("booking.db")

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_VERSION = 17          # 17: audit records past audit_retention_days can be deleted


class Status:
    """Booking status IDs. These mirror the rows in booking_statuses."""

    CONFIRMED = 1
    CANCELLED = 2
    COMPLETED = 3
    NO_SHOW = 4
    PENDING_APPROVAL = 5
    CHECKED_OUT = 6
    RETURNED = 7
    RELEASED = 8
    REJECTED = 9

    NAMES: ClassVar[dict] = {CONFIRMED: "Confirmed", CANCELLED: "Cancelled", COMPLETED: "Completed",
             NO_SHOW: "No-show", PENDING_APPROVAL: "Pending approval",
             CHECKED_OUT: "Checked out", RETURNED: "Returned", RELEASED: "Released",
             REJECTED: "Rejected"}
    CODES: ClassVar[dict] = {CONFIRMED: "confirmed", CANCELLED: "cancelled", COMPLETED: "completed",
             NO_SHOW: "no_show", PENDING_APPROVAL: "pending_approval",
             CHECKED_OUT: "checked_out", RETURNED: "returned", RELEASED: "released",
             REJECTED: "rejected"}
    # Bookings in these states no longer hold the resource. Every availability
    # query and the overlap triggers use this one definition.
    NON_BLOCKING = (CANCELLED, RELEASED, REJECTED)
    NON_BLOCKING_SQL = "(2, 8, 9)"
    # Still to happen (counted against fair-use limits, can be cancelled)
    UPCOMING = (CONFIRMED, PENDING_APPROVAL)


BOOKING_TYPES = ("standard", "staff_private", "staff_event", "device_loan", "computer_request",
                 "equipment_request")


# (name, category, sub_type). The type decides the category; resources copy it.
RESOURCE_TYPES = [
    ("Study room", "study_room", "Study room"),
    ("Computer lab", "lab_classroom", "Lab"),
    # used where it is (GPU workstations, 3D printer, booth): booked like a room,
    # with self check-in; only the numbered units below are lent out
    ("Specialist equipment", "specialist_equipment", "Specialist equipment"),
    ("Academic support session", "support_session", "Support session"),
    ("Group-work space", "study_room", "Group-work space"),
    ("Classroom", "lab_classroom", "Classroom"),
    ("Computer", "physical_device", "Computer"),
    ("Camera", "physical_device", "Camera"),
    ("Audio kit", "physical_device", "Audio Kit"),
    # specialist equipment that can be lent out: a numbered device like the others
    # (same loan, collection-day, desk-hours and devices-at-a-time rules)
    ("Phone recording kit", "physical_device", "Phone Recording Kit"),
]
DEVICE_TYPE_NAMES = [name for name, category, _ in RESOURCE_TYPES if category == "physical_device"]
SPECIALIST_DEVICE_TYPES = ("Phone recording kit",)
# How categories are named to people (admin tables and filters, the home page)
CATEGORY_LABELS = {"lab_classroom": "Labs and Classrooms", "study_room": "Study Rooms",
                   "physical_device": "Physical Devices", "support_session": "Support sessions",
                   "specialist_equipment": "Specialist equipment"}

BOOKING_REASONS = [
    "Individual study",
    "Group project work",
    "Revision / exam preparation",
    "Coursework or assignment",
    "Practical / lab work",
    "Academic support appointment",
    "Accessibility requirement",
    "Teaching or workshop",
    "Other",
]

DEFAULT_SETTINGS = {
    "registration_enabled": "1",        # admins can switch self-registration off
    # student fair-use limits
    "max_advance_days": "14",           # how far ahead students may book
    "max_active_bookings": "5",         # upcoming bookings per student
    "max_duration_minutes": "180",      # longest single booking a student can make
    "slot_minutes": "30",               # booking granularity
    # staff limits (looser than students, but not unlimited)
    "staff_max_advance_days": "90",
    "staff_max_active_bookings": "30",
    "staff_max_duration_minutes": "480",
    # attendance and no-shows
    "checkin_required": "1",            # no check-in by start + grace = no-show
    "checkin_opens_minutes": "15",      # check-in opens this long before the start
    "checkin_grace_minutes": "15",      # ... and closes this long after it
    # No-show rule: one no-show (or several on one day) -> a warning email; no-shows
    # on two different days -> booking is suspended this many days (0 = never),
    # upcoming bookings are cancelled and the person can appeal.
    "no_show_ban_days": "14",
    # notifications, retention, security
    "reminder_hours": "24",
    "retention_days": "730",            # anonymise people inactive this long
    "audit_retention_days": "2190",     # delete audit records older than this (min 365)
    "lockout_threshold": "5",           # failed logins before a temporary lock
    "lockout_minutes": "15",
    # Device loans: returned at most this many days after the collection day
    # (7: collect on a Monday morning, return by the next Monday evening).
    # Longer loans are extension requests an admin approves.
    "max_loan_days": "7",
    # Devices one person can have at once (collected, booked or requested for
    # overlapping times). Students: a firm limit. Staff: more is a request an
    # admin approves.
    "student_max_devices": "1",
    "staff_max_devices": "3",
    # Study rooms (students): each booking is 1 or 2 hours; at most this much a
    # day and a week. More than that is a request an admin approves.
    "study_room_daily_minutes": "120",
    "study_room_weekly_minutes": "420",
    "study_room_max_booking_minutes": "120",
    # Uncollected devices: reminder this long after the start, released after this long
    "collection_reminder_hours": "24",
    "collection_release_hours": "48",
    # Pending computer requests are released at their start only if switched on
    "computer_request_auto_release": "0",
    # Email the admins when something new waits for a decision (requests,
    # extensions, appeals)
    "admin_request_alerts": "1",
}

# (day_of_week, open, close, is_closed); 0 = Monday
# A new database has no availability until an admin (or seed.py) sets it: every
# day's campus opening hours start closed (the times are only what the Settings
# form shows first). Rooms use their slots and devices the desk hours instead.
DEFAULT_HOURS = [(dow, "09:00", "17:00", 1) for dow in range(7)]


LOCK_WAIT_SECONDS = 15


def connect(db_path):
    """Open a connection: autocommit, named-column rows, foreign keys enforced,
    WAL journal (readers don't block the writer) and up to LOCK_WAIT_SECONDS
    of waiting for another writer before giving up."""
    conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None,
                           timeout=LOCK_WAIT_SECONDS)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {LOCK_WAIT_SECONDS * 1000}")
    if db_path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


_savepoints = itertools.count(1)
# SQLite allows one writer at a time and its own lock wait is not first come,
# first served: in a burst some requests starve past the timeout. Writers in
# this process queue on this lock instead; SQLite's wait still covers other
# processes (cron housekeeping). Measured with scripts/load_test.py.
_write_gate = threading.RLock()


@contextmanager
def transaction(conn):
    """All-or-nothing block. Commits on success, rolls back on any exception."""
    if conn.in_transaction:
        name = f"sp_{next(_savepoints)}"
        conn.execute(f"SAVEPOINT {name}")
        try:
            yield conn
        except BaseException:
            conn.execute(f"ROLLBACK TO {name}")
            conn.execute(f"RELEASE {name}")
            raise
        conn.execute(f"RELEASE {name}")
        return
    # bounded, like SQLite's own wait: a stuck writer gives the 503 "busy" page
    if not _write_gate.acquire(timeout=LOCK_WAIT_SECONDS):
        raise sqlite3.OperationalError("database is locked")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        _write_gate.release()


# ---------------------------------------------------------------- schema
def _statements(sql):
    """Split a SQL script into complete statements (triggers contain ';')."""
    buffer = ""
    for line in sql.splitlines(keepends=True):
        if line.strip().startswith("--") and not buffer.strip():
            continue
        buffer += line
        if sqlite3.complete_statement(buffer):
            if buffer.strip():
                yield buffer.strip()
            buffer = ""


def _schema_parts():
    statements = list(_statements(SCHEMA_PATH.read_text(encoding="utf-8")))
    tables = [s for s in statements if s.upper().startswith("CREATE TABLE")]
    others = [s for s in statements if not s.upper().startswith("CREATE TABLE")]
    return tables, others


def _insert_reference_data(conn):
    """Lookup rows every database needs. Safe to run on every start (upserts)."""
    conn.executemany("INSERT INTO booking_statuses (status_id, name, code) VALUES (?, ?, ?)"
                     " ON CONFLICT(status_id) DO UPDATE SET name = excluded.name,"
                     " code = excluded.code",
                     [(sid, name, Status.CODES[sid]) for sid, name in Status.NAMES.items()])
    conn.executemany("INSERT INTO resource_types (name, category, sub_type) VALUES (?, ?, ?)"
                     " ON CONFLICT(name) DO UPDATE SET category = excluded.category,"
                     " sub_type = excluded.sub_type", RESOURCE_TYPES)
    conn.executemany("INSERT OR IGNORE INTO booking_reasons (name) VALUES (?)",
                     [(name,) for name in BOOKING_REASONS])
    conn.executemany("INSERT OR IGNORE INTO opening_hours (day_of_week, open_time, close_time,"
                     " is_closed) VALUES (?, ?, ?, ?)", DEFAULT_HOURS)
    conn.executemany("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                     list(DEFAULT_SETTINGS.items()))


def _existing_tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")}


def _backup(conn, version):
    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    if not path:
        return None
    target = f"{path}.bak-v{version}"
    dest = sqlite3.connect(target)
    with dest:
        conn.backup(dest)
    dest.close()
    log.info("Backed up database to %s before migrating", target)
    return target


def _table_name(create_statement):
    return create_statement.split("EXISTS", 1)[1].split("(", 1)[0].strip()


class MigrationError(RuntimeError):
    """An upgrade would lose data; nothing was changed."""


# Tables renamed in a later version: new name -> (old name, copy statement).
# The statement reads from "_old_<old name>" and must keep every row.
RENAMED_TABLES = {
    # v4: booking_events (booking-only, free text) became the general audit log.
    # Names written into old "deleted" entries are cut off (no personal data in audit).
    "audit_logs": ("booking_events", """
        INSERT INTO audit_logs (audit_id, actor_id, actor_role, action, target_type, target_id,
                                metadata, created_at)
        SELECT e.event_id, e.actor_id,
               CASE WHEN e.actor_id IS NULL THEN 'system'
                    WHEN u.is_guest = 1 THEN 'guest'
                    -- the role they had then (v9 turns stored admins into staff)
                    ELSE COALESCE((SELECT o.role FROM "_old_users" o
                                   WHERE o.user_id = e.actor_id), u.role, 'system') END,
               e.action,
               CASE WHEN e.booking_id IS NULL THEN 'series' ELSE 'booking' END,
               CAST(e.booking_id AS TEXT),
               json_object('details',
                   CASE WHEN e.action = 'deleted' AND instr(e.details, ' for ') > 0
                        THEN substr(e.details, 1, instr(e.details, ' for ') - 1)
                        ELSE e.details END,
                   'migrated_from', 'booking_events'),
               replace(e.created_at, ' ', 'T') || 'Z'
        FROM "_old_booking_events" e LEFT JOIN users u ON u.user_id = e.actor_id"""),
    # v4: the email outbox became the notification log with an explicit status.
    "notification_logs": ("emails", """
        INSERT INTO notification_logs (log_id, recipient_email, notification_type, subject, body,
                                       status, attempts, last_error, created_at, sent_at)
        SELECT email_id, to_address, 'general', subject, body,
               CASE WHEN sent_at IS NOT NULL THEN 'sent'
                    WHEN attempts >= 5 THEN 'failed' ELSE 'pending' END,
               attempts, last_error, created_at, sent_at
        FROM "_old_emails" """),
}


# New NOT NULL columns whose value comes from other old columns (a column
# DEFAULT can't refer to another column). Used when the old table lacks them.
# v7: a restriction says which rule set it; one with no recorded source was an admin's.
_RESTRICTED_BY_V5 = "CASE WHEN is_restricted = 1 THEN 'admin' END"
_RESTRICTED_BY = ("CASE WHEN is_restricted = 0 THEN NULL WHEN restricted_by = 'three_strike'"
                  " THEN 'no_show_rule' ELSE COALESCE(restricted_by, 'admin') END")
# v8: "role + ID" pairs became role-specific foreign keys (the pair is generated);
# an ID no longer on the records is kept as NULL rather than a dangling value.
def _record_key(role, table, key):
    def expression(old_columns):
        if "institutional_id" not in old_columns:
            return "NULL"
        role_column = "role" if "role" in old_columns else "applicant_role"
        return (f"CASE WHEN {role_column} = '{role}' AND EXISTS (SELECT 1 FROM {table} r"
                f" WHERE r.{key} = institutional_id) THEN institutional_id END")
    return expression


def _local_id(old_columns):
    """v8: an account's own ID only when it has no university record."""
    if "student_number" in old_columns:
        return "CASE WHEN student_number IS NULL AND staff_id IS NULL THEN university_id END"
    return "university_id"


# v12: every booking records the role of the person it is for. An older booking
# without one takes its account's role then (a former admin was staff), else what
# its type implies.
_OLD_ACCOUNT_ROLE = ("(SELECT CASE WHEN o.role = 'admin' THEN 'staff'"
                     " WHEN o.role IN ('student', 'staff') THEN o.role END"
                     ' FROM "_old_users" o WHERE o.user_id = "_old_bookings".user_id)')


def _booker_role(old_columns):
    by_type = ("CASE WHEN booking_type IN ('staff_private', 'staff_event') THEN 'staff'"
               " ELSE 'student' END" if "booking_type" in old_columns else "'student'")
    known = "booker_role, " if "booker_role" in old_columns else ""
    return f"COALESCE({known}{_OLD_ACCOUNT_ROLE}, {by_type})"


def _cancelled_at(old_columns):
    """v12: a cancelled event place says when (the last change, if not recorded)."""
    when = [c for c in ("cancelled_at", "updated_at", "created_at") if c in old_columns]
    when.append("strftime('%Y-%m-%dT%H:%M:%SZ', 'now')")
    return f"CASE WHEN status = 'cancelled' THEN COALESCE({', '.join(when)}) END"


def _no_show_source(kind, table, key):
    """v12: an older no-show's source becomes a foreign key - only if that booking
    or event place exists (one that doesn't is quarantined, never kept dangling)."""
    def expression(old_columns):
        if "source_type" not in old_columns:
            return "NULL"
        return (f"CASE WHEN source_type = '{kind}' AND EXISTS (SELECT 1 FROM {table} t"
                f' WHERE t.{key} = "_old_no_show_events".source_id)'
                f' THEN "_old_no_show_events".source_id END')
    return expression


# Values may be SQL text, or a function of the old table's columns returning it.
COPY_EXPRESSIONS = {"bookings": {"end_date": "booking_date", "booker_role": _booker_role},
                    "event_attendees": {"cancelled_at": _cancelled_at},
                    "institutional_students": {"restricted_by": _RESTRICTED_BY_V5},
                    "institutional_staff": {"restricted_by": _RESTRICTED_BY_V5},
                    "users": {"local_id": _local_id},
                    "no_show_events": {
                        "student_number": _record_key("student", "institutional_students",
                                                      "student_number"),
                        "staff_id": _record_key("staff", "institutional_staff", "staff_id"),
                        "booking_id": _no_show_source("booking", "bookings", "booking_id"),
                        "attendee_id": _no_show_source("attendee", "event_attendees",
                                                       "attendee_id")},
                    "no_show_appeals": {
                        "student_number": _record_key("student", "institutional_students",
                                                      "student_number"),
                        "staff_id": _record_key("staff", "institutional_staff", "staff_id")}}
# Columns kept from the old table but whose values change meaning on the way in.
# v9: no account is stored as an admin (admin access comes from ADMIN_EMAILS for
# staff accounts), so a former admin account comes across as staff; _backfill_v9
# links it to the staff record with its email, when there is one.
# v12: a course is kept only on student accounts, emails are lower case, and a
# suspension is a real date (its reason goes with it); a booking's role is never
# empty; a cancelled event place has its time and an outcome only on a kept place.
_ROLE = "CASE WHEN role = 'admin' THEN 'staff' ELSE role END"
TRANSFORM_EXPRESSIONS = {"institutional_students": {"restricted_by": _RESTRICTED_BY},
                         "institutional_staff": {"restricted_by": _RESTRICTED_BY},
                         "users": {"role": _ROLE,
                                   "course": f"CASE WHEN {_ROLE} = 'student' THEN course END",
                                   "email": "lower(email)",
                                   "suspended_until": "date(suspended_until)",
                                   "suspension_reason": "CASE WHEN date(suspended_until)"
                                                        " IS NOT NULL THEN suspension_reason END"},
                         "bookings": {"booker_role": _booker_role},
                         "event_attendees": {"cancelled_at": _cancelled_at,
                                             "outcome": "CASE WHEN status = 'confirmed'"
                                                        " THEN outcome END"}}


def _pk_columns(conn, table):
    cols = sorted((r[5], r[1]) for r in conn.execute(f'PRAGMA table_info("{table}")') if r[5])
    return [name for _, name in cols]


def _quarantine_missing(conn, name, from_version):
    """Rows of the old table whose key is not in the new one are saved as JSON
    in migration_quarantine. Returns how many."""
    keys = _pk_columns(conn, name)
    old_cols = [r[1] for r in conn.execute(f'PRAGMA table_info("_old_{name}")')]
    if not keys or any(k not in old_cols for k in keys):
        return 0
    match = " AND ".join(f'n."{k}" IS o."{k}"' for k in keys)
    row_json = "json_object(" + ", ".join(f"'{c}', o.\"{c}\"" for c in old_cols) + ")"
    return conn.execute(
        f"INSERT INTO migration_quarantine (from_version, table_name, row_data, reason) "
        f'SELECT ?, ?, {row_json}, ? FROM "_old_{name}" o '
        f'WHERE NOT EXISTS (SELECT 1 FROM "{name}" n WHERE {match})',
        (from_version, name, "breaks a constraint of the new schema")).rowcount


def _old_columns(conn, table):
    return {r[1] for r in conn.execute(f'PRAGMA table_info("_old_{table}")')}


def _backfill_v4(conn):
    """Fill the columns version 4 added, from data the old version already had."""
    device_types = ",".join("?" * len(DEVICE_TYPE_NAMES))
    # 1. every existing device gets a unit number within its type
    conn.execute(f"""
        UPDATE resources SET device_number = (
            SELECT COUNT(*) FROM resources r2
            WHERE r2.type_id = resources.type_id AND r2.resource_id <= resources.resource_id)
        WHERE device_number IS NULL AND type_id IN (
            SELECT type_id FROM resource_types WHERE name IN ({device_types}))""",
                 DEVICE_TYPE_NAMES)
    # 2. category / sub_type follow the type (FK cascades are off during a rebuild)
    _insert_reference_data(conn)
    conn.execute("""UPDATE resources SET
                        category = (SELECT category FROM resource_types t
                                    WHERE t.type_id = resources.type_id),
                        sub_type = (SELECT sub_type FROM resource_types t
                                    WHERE t.type_id = resources.type_id)""")
    # 3. old bookings of equipment become device loans due back at the booked end
    conn.execute("""
        UPDATE bookings SET
            booking_type = CASE (SELECT sub_type FROM resources r
                                 WHERE r.resource_id = bookings.resource_id)
                           WHEN 'Computer' THEN 'computer_request' ELSE 'device_loan' END
        WHERE booking_type = 'standard' AND resource_id IN (
            SELECT resource_id FROM resources WHERE category = 'physical_device')""")
    # 4. who the booking was for, and whether it was made as a guest
    conn.execute("""
        UPDATE bookings SET booker_role = (
            SELECT CASE WHEN u.role IN ('student', 'staff') THEN u.role END
            FROM users u WHERE u.user_id = bookings.user_id)
        WHERE booker_role IS NULL""")
    conn.execute("UPDATE bookings SET booked_as_guest = 1"
                 " WHERE user_id IN (SELECT user_id FROM users WHERE is_guest = 1)")


def _backfill_v5(conn):
    """Columns v5 added. Pending requests no longer hold until their start;
    collection / release times come from what v4 recorded; recorded no-shows
    become no_show_events (forgiven ones marked), and the directory count is
    recounted from them. Nobody is restricted by the upgrade itself."""
    conn.execute("UPDATE bookings SET hold_until = NULL WHERE status_id IN (5, 8, 9)")
    conn.execute("UPDATE bookings SET collected_at = checked_in_at"
                 " WHERE status_id IN (6, 7) AND collected_at IS NULL")
    conn.execute("UPDATE bookings SET released_at = updated_at, release_reason = 'hold expired'"
                 " WHERE status_id = 8 AND released_at IS NULL")
    # (an old account's no_show_reset_at, removed in v7, marks the no-shows it forgave)
    reset = "o.no_show_reset_at" if "no_show_reset_at" in _old_columns(conn, "users") \
        else "NULL"
    conn.execute(f"""
        INSERT OR IGNORE INTO no_show_events (user_id, student_number, staff_id, booking_id,
                                             reason, created_at, forgiven_at)
        SELECT b.user_id, u.student_number, u.staff_id, b.booking_id,
               'recorded before v5', b.updated_at,
               CASE WHEN {reset} IS NOT NULL
                         AND b.booking_date || 'T' || b.start_time <= {reset}
                    THEN {reset} END
        FROM bookings b JOIN users u ON u.user_id = b.user_id
             LEFT JOIN "_old_users" o ON o.user_id = b.user_id
        WHERE b.status_id = 4""")
    # Accounts without a university record have no restriction flag: their count
    # restricts directly, so only no-shows the old rule still counted (its window,
    # 30 days by default) stay active - nobody is newly restricted by the upgrade.
    row = conn.execute("SELECT value FROM settings WHERE key = 'no_show_window_days'"
                       ).fetchone()
    window = int(row[0]) if row and str(row[0]).isdigit() else 30
    conn.execute("""UPDATE no_show_events SET forgiven_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                    WHERE role IS NULL AND forgiven_at IS NULL AND booking_id IS NOT NULL
                      AND (SELECT b.booking_date FROM bookings b
                           WHERE b.booking_id = no_show_events.booking_id)
                          < date('now', ?)""", (f"-{window} days",))
    # (the no-show count is no longer stored: it is counted from no_show_events)


def _backfill_v7(conn):
    """Version 7: bookings made as a guest keep that fact as a flag (the copied
    name/email/ID duplicated the user row); staff records point at departments;
    device loans may run 7 days; the no-show limit setting is replaced."""
    old = _old_columns(conn, "bookings")
    if "guest_email" in old:
        conn.execute("""UPDATE bookings SET booked_as_guest = 1 WHERE booking_id IN (
                            SELECT booking_id FROM "_old_bookings"
                            WHERE guest_email IS NOT NULL)""")
    if "department" in _old_columns(conn, "institutional_staff"):
        conn.execute("""INSERT OR IGNORE INTO departments (name)
                        SELECT DISTINCT trim(department) FROM "_old_institutional_staff"
                        WHERE trim(department) != ''""")
        conn.execute("""UPDATE institutional_staff SET department_id = (
                            SELECT d.department_id FROM "_old_institutional_staff" o
                            JOIN departments d ON d.name = trim(o.department)
                            WHERE o.staff_id = institutional_staff.staff_id)""")
    conn.execute("UPDATE settings SET value = '7' WHERE key = 'max_loan_days' AND value = '1'")
    conn.execute("DELETE FROM settings WHERE key = 'max_no_shows'")


def _backfill_v9(conn):
    """Version 9: a former admin account (now staff) is linked to the staff record
    with the same email when one exists and no other account has it, so that,
    once its email is in ADMIN_EMAILS, it keeps admin access. One with no
    matching staff record stays an unlinked (older-style) staff account without
    admin access: the upgrade log names it, to link or replace by hand."""
    old = _old_columns(conn, "users")
    if "role" not in old:
        return
    former = conn.execute('SELECT user_id, email FROM "_old_users" WHERE role = \'admin\''
                          + (" AND anonymised_at IS NULL" if "anonymised_at" in old else "")
                          ).fetchall()
    for user_id, email in former:
        record = conn.execute(
            """SELECT s.staff_id, s.full_name, s.department_id FROM institutional_staff s
               WHERE s.email = lower(?) AND NOT EXISTS (
                   SELECT 1 FROM users u WHERE u.university_id = s.staff_id
                                          AND u.user_id != ?)""",
            (email, user_id)).fetchone()
        if record is None:
            log.warning("Account %s (%s) was an admin. Admin access now comes from "
                        "ADMIN_EMAILS for staff accounts linked to a staff record, and no "
                        "staff record has this email: it is now an unlinked staff account "
                        "without admin access.", user_id, email)
            continue
        conn.execute("""UPDATE users SET staff_id = ?, local_id = NULL, full_name = ?,
                            department_id = ?,
                            identity_verified_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                        WHERE user_id = ?""",
                     (record[0], record[1], record[2], user_id))
        log.info("Former admin account %s linked to staff record %s; list %s in "
                 "ADMIN_EMAILS to keep its admin access.", user_id, record[0], email)


def _backfill_v11(conn):
    """Version 11: devices get collection days an admin sets. Before, a device
    could be collected and returned on any day, so every existing device keeps
    all seven days (an admin narrows them); a new device starts with none."""
    conn.execute("INSERT OR IGNORE INTO device_days (resource_id, day_of_week)"
                 " SELECT r.resource_id, d.dow FROM resources r,"
                 " (WITH RECURSIVE days(dow) AS (SELECT 0 UNION ALL SELECT dow + 1 FROM days"
                 "  WHERE dow < 6) SELECT dow FROM days) d"
                 " WHERE r.category = 'physical_device'")


# v12: every record-keeping timestamp (when the system recorded or did something)
# is UTC 'YYYY-MM-DDTHH:MM:SSZ'. Times on a booking's own timeline (check-in,
# collection, return, holds, extension times) stay local, like the booking.
# The audit log and scheduler runs already used the UTC format.
RECORD_TIMESTAMPS = {
    "institutional_students": ("created_at",), "institutional_staff": ("created_at",),
    "users": ("created_at", "identity_verified_at", "last_login_at", "anonymised_at"),
    "recurring_series": ("created_at",),
    "bookings": ("created_at", "updated_at", "reminder_sent_at"),
    "event_attendees": ("created_at", "updated_at", "cancelled_at"),
    "no_show_events": ("created_at", "voided_at", "forgiven_at"),
    "no_show_appeals": ("created_at", "reviewed_at"),
    "loan_extensions": ("created_at", "reviewed_at"),
    "closures": ("created_at",), "notifications": ("created_at", "read_at"),
    "notification_logs": ("created_at", "attempted_at", "sent_at"),
    "login_attempts": ("created_at",),
    "verification_codes": ("created_at", "expires_at", "used_at"),
    "form_tokens": ("created_at",), "migration_quarantine": ("created_at",),
}
_SQLITE_UTC = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d(:\d\d)?")
_APP_LOCAL = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?")


def _record_timestamp_to_utc(zone):
    """How an older stored value is read: '...Z' is already UTC; SQLite's
    datetime('now') wrote 'YYYY-MM-DD HH:MM:SS' (UTC); the application wrote its
    local clock as 'YYYY-MM-DDTHH:MM:SS' (no Z), which is converted from the
    institution's time zone. Anything else (e.g. 'superseded') is left alone."""
    def convert(value):
        text = str(value)
        if _SQLITE_UTC.fullmatch(text):
            moment = datetime.fromisoformat(text.replace(" ", "T")).replace(tzinfo=UTC)
        elif _APP_LOCAL.fullmatch(text):
            moment = datetime.fromisoformat(text).replace(tzinfo=zone).astimezone(UTC)
        else:
            return value
        return moment.strftime(UTC_FORMAT)
    return convert


_TIDIED_V12 = {
    "users": [("a course on a staff account (removed)",
               "course IS NOT NULL AND role != 'student'", {"course", "role"}),
              ("an email in capitals (stored in lower case)",
               "email != lower(email)", {"email"}),
              ("a suspension date that isn't a date (removed, with its reason)",
               "suspended_until IS NOT NULL AND date(suspended_until) IS NULL",
               {"suspended_until"}),
              ("a suspension reason with no suspension (removed)",
               "suspension_reason IS NOT NULL AND suspended_until IS NULL",
               {"suspended_until", "suspension_reason"})],
    "event_attendees": [("an attendance outcome on a cancelled place (removed)",
                         "status = 'cancelled' AND outcome IS NOT NULL", {"status", "outcome"})],
}


def _log_tidied_v12(conn):
    """Name each kind of older value the v12 checks changed on the way in."""
    present = _existing_tables(conn)
    for table, cases in _TIDIED_V12.items():
        if f"_old_{table}" not in present:
            continue
        columns = _old_columns(conn, table)
        for label, where, needs in cases:
            if needs <= columns:
                count = conn.execute(f'SELECT COUNT(*) FROM "_old_{table}" WHERE {where}'
                                     ).fetchone()[0]
                if count:
                    log.warning("Upgrade to v12: %d row(s) of %s had %s", count, table, label)


def _backfill_v12(conn):
    """Version 12: student records have a department, like staff records (until
    now only the account kept one, so each linked student record takes its
    account's department); every record-keeping timestamp is stored in one
    format, UTC 'YYYY-MM-DDTHH:MM:SSZ'. Values the new checks don't allow were
    tidied as rows were copied (see TRANSFORM_EXPRESSIONS): the log says how many."""
    _log_tidied_v12(conn)
    conn.execute("""UPDATE institutional_students SET department_id = (
                        SELECT u.department_id FROM users u
                        WHERE u.student_number = institutional_students.student_number
                          AND u.department_id IN (SELECT department_id FROM departments))
                    WHERE department_id IS NULL""")
    conn.create_function("v12_utc", 1,
                         _record_timestamp_to_utc(ZoneInfo(institution_tz_name())),
                         deterministic=True)
    present = _existing_tables(conn)
    for table, columns in RECORD_TIMESTAMPS.items():
        if table not in present:
            continue
        for column in columns:
            conn.execute(f'UPDATE "{table}" SET "{column}" = v12_utc("{column}")'
                         f" WHERE \"{column}\" IS NOT NULL AND \"{column}\" NOT GLOB '*Z'")


def _backfill_v13(conn):
    """Retire the old reset flow and remove legacy verification credentials from mail."""
    conn.execute("UPDATE verification_codes SET used_at = 'superseded', payload = NULL,"
                 " code_hash = 'retired' WHERE purpose = 'reset'")
    conn.execute("""UPDATE notification_logs SET body = '', html_body = NULL,
                    status = CASE WHEN status = 'sent' THEN status ELSE 'failed' END,
                    last_error = CASE WHEN status = 'sent' THEN NULL
                                      ELSE 'Legacy verification email retired' END
                    WHERE notification_type IN ('reset_code', 'register_code', 'guest_code')""")


def _backfill_v14(conn):
    """Classify existing equipment bookings while preserving their status."""
    conn.execute(
        "UPDATE bookings SET booking_type = 'equipment_request' WHERE booking_type = 'standard'"
        " AND resource_id IN (SELECT resource_id FROM resources"
        " WHERE category = 'specialist_equipment')")


def _backfill_v15(conn):
    """Version 15 removed the waiting list: forget its on/off setting. The old
    `waitlist` table is dropped by _rebuild (see DROPPED_TABLES)."""
    conn.execute("DELETE FROM settings WHERE key = 'waitlist_enabled'")


BACKFILLS = {4: _backfill_v4, 5: _backfill_v5, 7: _backfill_v7, 9: _backfill_v9,
             11: _backfill_v11, 12: _backfill_v12, 13: _backfill_v13, 14: _backfill_v14,
             15: _backfill_v15}

# Tables a later version removed on purpose. _rebuild drops their old copy
# instead of keeping it as _old_<name>. Version 15: the waiting list.
DROPPED_TABLES = frozenset({"waitlist"})

# Checks run before an upgrade commits: each must count 0 rows.
POST_MIGRATION_CHECKS = {
    "bookings whose type does not suit the resource": """
        SELECT COUNT(*) FROM bookings b JOIN resources r ON r.resource_id = b.resource_id
        WHERE NOT ((b.booking_type = 'standard'
                    AND r.category IN ('study_room', 'lab_classroom', 'support_session'))
                OR (b.booking_type = 'equipment_request' AND r.category = 'specialist_equipment')
                OR (b.booking_type IN ('staff_private', 'staff_event')
                    AND r.category = 'lab_classroom')
                OR (b.booking_type = 'device_loan' AND r.category = 'physical_device'
                    AND r.sub_type != 'Computer')
                OR (b.booking_type = 'computer_request' AND r.sub_type = 'Computer'))""",
    "overlapping active bookings": f"""
        SELECT COUNT(*) FROM bookings a JOIN bookings b
          ON a.resource_id = b.resource_id AND a.booking_id < b.booking_id
         AND a.booking_date || 'T' || a.start_time < b.end_date || 'T' || b.end_time
         AND a.end_date || 'T' || a.end_time > b.booking_date || 'T' || b.start_time
        WHERE a.status_id NOT IN {Status.NON_BLOCKING_SQL}
          AND b.status_id NOT IN {Status.NON_BLOCKING_SQL}""",
}


def _source_table(name, old):
    """The old table a new table's rows come from (itself, or its old name)."""
    if name in RENAMED_TABLES and RENAMED_TABLES[name][0] in old:
        return RENAMED_TABLES[name][0]
    return name if name in old else None


def _rebuild(conn):
    """Recreate every table from schema.sql and copy the old rows across.

    SQLite can't add CHECK constraints or change foreign keys on an existing
    table, so the standard approach is: rename old tables, create new ones,
    copy the data, drop the old ones - all in ONE transaction, so a failure
    leaves the database exactly as it was.

    Nothing is silently lost: a row the new constraints refuse is saved to
    migration_quarantine (as JSON) and logged; renamed tables are copied with
    an explicit statement; and the upgrade aborts if any table ends up with
    fewer rows than it had without the difference being in quarantine.
    """
    from_version = conn.execute("PRAGMA user_version").fetchone()[0]
    tables, others = _schema_parts()
    new_names = [_table_name(t) for t in tables]
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with transaction(conn):
            old = _existing_tables(conn)
            before = {name: conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                      for name in old}
            for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'"
                                        ).fetchall():   # views are recreated from schema.sql
                conn.execute(f'DROP VIEW IF EXISTS "{name}"')
            for name in old:
                conn.execute(f'ALTER TABLE "{name}" RENAME TO "_old_{name}"')
            for kind, name in conn.execute(
                    "SELECT type, name FROM sqlite_master WHERE type IN ('index', 'trigger')"
                    " AND sql IS NOT NULL").fetchall():
                conn.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')
            for stmt in tables:
                conn.execute(stmt)
            # schema.sql lists tables parents-first, so copying in that order
            # keeps foreign keys valid. Data is copied BEFORE reference rows are
            # added, so existing ids always keep their meaning.
            quarantined = {}
            for name in new_names:
                source = _source_table(name, old)
                if source is None:
                    continue
                if source != name:
                    copied = conn.execute(RENAMED_TABLES[name][1]).rowcount
                    if copied != before[source]:
                        raise MigrationError(f"{source} -> {name}: copied {copied} of "
                                             f"{before[source]} rows")
                    continue
                new_cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{name}")')}
                old_cols = [r[1] for r in conn.execute(f'PRAGMA table_info("_old_{name}")')]
                shared = [c for c in old_cols if c in new_cols]
                extra = {c: (e(old_cols) if callable(e) else e)
                         for c, e in COPY_EXPRESSIONS.get(name, {}).items()
                         if c in new_cols and c not in old_cols}
                cols = ", ".join(f'"{c}"' for c in [*shared, *extra])
                transform = {c: (e(old_cols) if callable(e) else e)
                             for c, e in TRANSFORM_EXPRESSIONS.get(name, {}).items()}
                values = ", ".join([transform.get(c, f'"{c}"') for c in shared]
                                   + list(extra.values()))
                conn.execute(f'INSERT OR IGNORE INTO "{name}" ({cols}) '
                             f'SELECT {values} FROM "_old_{name}"')
                missing = _quarantine_missing(conn, name, from_version)
                if missing and missing == before[name]:
                    # every row refused means the migration itself is wrong, not the data
                    raise MigrationError(f"none of the {missing} row(s) of {name} fit the new "
                                         "schema; nothing was changed")
                if missing:
                    quarantined[name] = missing
                    log.warning("Migration quarantined %d row(s) of %s (see the "
                                "migration_quarantine table)", missing, name)
            for version in range(from_version + 1, SCHEMA_VERSION + 1):
                if version in BACKFILLS:
                    BACKFILLS[version](conn)
            _insert_reference_data(conn)
            # Fail closed: every old row is in the new table or in quarantine.
            for name in new_names:
                source = _source_table(name, old)
                if source is None:
                    continue
                now_count = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                if now_count + quarantined.get(name, 0) < before[source]:
                    raise MigrationError(f"{name}: {before[source]} rows before, {now_count} "
                                         f"after and {quarantined.get(name, 0)} quarantined")
            carried = set(new_names) | {o for o, _ in RENAMED_TABLES.values()}
            for name in old:
                if name in carried or name in DROPPED_TABLES:
                    conn.execute(f'DROP TABLE "_old_{name}"')
                else:
                    log.warning("Table %s is not in the new schema; kept as _old_%s", name, name)
            for stmt in others:
                conn.execute(stmt)
            problems = conn.execute("PRAGMA foreign_key_check").fetchall()
            if problems:
                raise MigrationError(f"Migration left {len(problems)} broken references "
                                     f"(first: {tuple(problems[0])})")
            for label, sql in POST_MIGRATION_CHECKS.items():
                count = conn.execute(sql).fetchone()[0]
                if count:
                    raise MigrationError(f"Migration found {count} {label}")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")   # same transaction
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def init_db(conn):
    """Create the schema if needed, upgrade an older one, add reference data."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    existing = _existing_tables(conn)
    if not existing:
        tables, others = _schema_parts()
        with transaction(conn):
            for stmt in tables + others:
                conn.execute(stmt)
            _insert_reference_data(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        return
    if version > SCHEMA_VERSION:
        raise MigrationError(f"The database is version {version}, newer than this code "
                             f"({SCHEMA_VERSION}). Update the code instead.")
    if version < SCHEMA_VERSION:
        log.info("Upgrading database schema from version %d to %d", version, SCHEMA_VERSION)
        _backup(conn, version)
        _rebuild(conn)
    with transaction(conn):
        _insert_reference_data(conn)
