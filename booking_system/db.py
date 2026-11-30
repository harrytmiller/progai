"""Database connection, transactions and schema migrations.

SQLite is used because it is a full relational database that ships with
Python, so the prototype runs anywhere without a separate server.

Transactions
    Connections run in autocommit mode: a single statement commits on its
    own. Anything that must be all-or-nothing runs inside ``transaction(conn)``,
    which starts ``BEGIN IMMEDIATE`` (taking SQLite's write lock straight away,
    so two requests can't both check a slot and then both book it) and commits
    or rolls back as a unit. Nested calls become SAVEPOINTs.

Migrations
    ``PRAGMA user_version`` records the schema version. ``init_db`` creates a
    fresh database at the latest version, or upgrades an older one (after
    taking a backup copy). Migrations only ever move forward.
"""

import itertools
import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger("booking.db")

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_VERSION = 4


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

    NAMES = {CONFIRMED: "Confirmed", CANCELLED: "Cancelled",
             COMPLETED: "Completed", NO_SHOW: "No-show",
             PENDING_APPROVAL: "Pending approval", CHECKED_OUT: "Checked out",
             RETURNED: "Returned", RELEASED: "Released"}
    INACTIVE = (CANCELLED, RELEASED)


RESOURCE_TYPES = [
    "Study room",
    "Computer lab",
    "Specialist equipment",
    "Academic support session",
    "Group-work space",
]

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
    "max_no_shows": "3",                # this many no-shows ...
    "no_show_window_days": "30",        # ... within this many days pauses booking
    # notifications, waiting list, retention, security
    "reminder_hours": "24",
    "waitlist_enabled": "1",
    "retention_days": "730",            # anonymise people inactive this long
    "lockout_threshold": "5",           # failed logins before a temporary lock
    "lockout_minutes": "15",
    "require_admin_mfa": "0",
}

# (day_of_week, open, close, is_closed); 0 = Monday
DEFAULT_HOURS = [
    (0, "08:00", "21:00", 0),
    (1, "08:00", "21:00", 0),
    (2, "08:00", "21:00", 0),
    (3, "08:00", "21:00", 0),
    (4, "08:00", "19:00", 0),
    (5, "10:00", "17:00", 0),
    (6, "10:00", "17:00", 1),
]


def connect(db_path):
    """Open a connection: autocommit, named-column rows, foreign keys enforced,
    WAL journal (readers don't block the writer) and a 5 s wait for the lock."""
    conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None,
                           timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if db_path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


_savepoints = itertools.count(1)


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
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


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
    conn.executemany("INSERT OR IGNORE INTO booking_statuses (status_id, name) VALUES (?, ?)",
                     list(Status.NAMES.items()))
    conn.executemany("INSERT OR IGNORE INTO resource_types (name) VALUES (?)",
                     [(name,) for name in RESOURCE_TYPES])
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


def _convert_phase_one_data(conn, old):
    if "resources" in old:
        conn.execute("""
            UPDATE resources SET category = 'lab_classroom', sub_type = 'Lab'
            WHERE type_id IN (SELECT type_id FROM resource_types WHERE name = 'Computer lab')
        """)
        conn.execute("""
            UPDATE resources SET opening_hours = coalesce((
                SELECT json_group_object(day_of_week,
                    json_object('open', open_time, 'close', close_time, 'closed', is_closed))
                FROM resource_hours WHERE resource_id = resources.resource_id
            ), '{}')
        """)
    if "bookings" in old:
        conn.execute("""
            UPDATE bookings AS b
            SET booker_role = CASE WHEN u.role = 'staff' THEN 'staff' ELSE 'student' END,
                user_id = CASE WHEN u.is_guest = 1 THEN NULL ELSE u.user_id END,
                guest_profile_id = CASE WHEN u.is_guest = 1 THEN u.user_id END,
                guest_name = CASE WHEN u.is_guest = 1 THEN u.full_name END,
                guest_email = CASE WHEN u.is_guest = 1 THEN u.email END,
                guest_institutional_id = CASE WHEN u.is_guest = 1 THEN u.university_id END
            FROM users u WHERE b.user_id = u.user_id
        """)
    if "booking_events" in old:
        conn.execute("""
            INSERT INTO audit_logs (id, actor_id, actor_role, action, target_type, target_id,
                                    metadata, created_at)
            SELECT e.event_id, e.actor_id, coalesce(u.role, 'system'), e.action,
                   CASE WHEN e.action = 'series_created' THEN 'series' ELSE 'booking' END,
                   e.booking_id, json_object('details', e.details), e.created_at
            FROM _old_booking_events e LEFT JOIN users u ON u.user_id = e.actor_id
        """)
    if "emails" in old:
        conn.execute("""
            INSERT INTO notification_logs (id, recipient_email, notification_type, subject, body,
                                           created_at, sent_at, attempts, last_error)
            SELECT email_id, to_address, 'legacy', subject, body,
                   created_at, sent_at, attempts, last_error FROM _old_emails
        """)


def _rebuild(conn):
    """Recreate every table from schema.sql and copy the old rows across.

    SQLite can't add CHECK constraints or change foreign keys on an existing
    table, so the standard approach is: rename old tables, create new ones,
    copy the columns both have in common, drop the old ones. Rows that break
    the new constraints (e.g. corrupt times) are skipped and logged.
    """
    tables, others = _schema_parts()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with transaction(conn):
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version >= SCHEMA_VERSION:
                return
            old = _existing_tables(conn)
            for name in old:
                conn.execute(f'ALTER TABLE "{name}" RENAME TO "_old_{name}"')
            for kind, name in conn.execute(
                    "SELECT type, name FROM sqlite_master WHERE type IN ('index', 'trigger')"
                    " AND sql IS NOT NULL").fetchall():
                conn.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')
            for stmt in tables:
                conn.execute(stmt)
            _insert_reference_data(conn)
            # schema.sql lists tables parents-first, so copying in that order
            # keeps foreign keys valid. Every table both versions share is copied.
            for name in [_table_name(t) for t in tables]:
                if name not in old:
                    continue
                new_cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{name}")')}
                old_cols = [r[1] for r in conn.execute(f'PRAGMA table_info("_old_{name}")')]
                cols = ", ".join(f'"{c}"' for c in old_cols if c in new_cols)
                before = conn.execute(f'SELECT COUNT(*) FROM "_old_{name}"').fetchone()[0]
                # Version 3 already enforced the shared constraints. Refuse to
                # drop records while upgrading that version.
                allow_ignored = version < 3 or name in {
                    "booking_statuses", "resource_types", "booking_reasons", "opening_hours", "settings"
                }
                insert = "INSERT OR IGNORE" if allow_ignored else "INSERT"
                conn.execute(f'{insert} INTO "{name}" ({cols}) SELECT {cols} FROM "_old_{name}"')
                after = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                if after < before:
                    log.warning("Migration skipped %d invalid row(s) in %s", before - after, name)
            _convert_phase_one_data(conn, old)
            for name in old:
                conn.execute(f'DROP TABLE "_old_{name}"')
            for stmt in others:
                conn.execute(stmt)
            problems = conn.execute("PRAGMA foreign_key_check").fetchall()
            if problems:
                raise sqlite3.IntegrityError(f"Migration left {len(problems)} broken references")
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
    if version < SCHEMA_VERSION:
        log.info("Upgrading database schema from version %d to %d", version, SCHEMA_VERSION)
        _backup(conn, version)
        _rebuild(conn)
    with transaction(conn):
        _insert_reference_data(conn)
