"""Database connection and initialisation.

SQLite is used because it is a full relational database that ships with
Python, so the prototype runs anywhere without a separate server. All SQL
lives in this package, so moving to PostgreSQL/MySQL later only means
changing the connection code and a few SQLite-specific functions.
"""

import sqlite3
from pathlib import Path

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class Status:
    """Booking status IDs. These mirror the rows in booking_statuses."""

    CONFIRMED = 1
    CANCELLED = 2
    COMPLETED = 3
    NO_SHOW = 4

    NAMES = {CONFIRMED: "Confirmed", CANCELLED: "Cancelled",
             COMPLETED: "Completed", NO_SHOW: "No-show"}


RESOURCE_TYPES = [
    "Study room",
    "Computer lab",
    "Specialist equipment",
    "Academic support session",
    "Group-work space",
]

DEFAULT_SETTINGS = {
    "registration_enabled": "1",    # admins can switch self-registration off
    "max_advance_days": "14",       # how far ahead students may book
    "max_active_bookings": "5",     # fairness cap on upcoming bookings per student
    "max_duration_minutes": "180",  # longest single booking a student can make
    "slot_minutes": "30",           # booking granularity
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
    """Open a connection with named-column rows and foreign keys enforced."""
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _add_missing_columns(conn):
    """Upgrade databases created by earlier versions of the schema."""
    upgrades = {
        "users": [("is_guest", "INTEGER NOT NULL DEFAULT 0")],
        "bookings": [("manage_token", "TEXT")],
    }
    for table, columns in upgrades.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_bookings_token ON bookings(manage_token)")


def init_db(conn):
    """Create tables (if missing) and insert the fixed reference data."""
    conn.executescript(SCHEMA_PATH.read_text())
    _add_missing_columns(conn)
    conn.executemany(
        "INSERT OR IGNORE INTO booking_statuses (status_id, name) VALUES (?, ?)",
        list(Status.NAMES.items()),
    )
    conn.executemany(
        "INSERT OR IGNORE INTO resource_types (name) VALUES (?)",
        [(name,) for name in RESOURCE_TYPES],
    )
    conn.executemany(
        "INSERT OR IGNORE INTO opening_hours (day_of_week, open_time, close_time, is_closed)"
        " VALUES (?, ?, ?, ?)",
        DEFAULT_HOURS,
    )
    conn.executemany(
        "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
        list(DEFAULT_SETTINGS.items()),
    )
    conn.commit()
