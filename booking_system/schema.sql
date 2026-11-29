-- Campus Learning Resource Booking System - relational schema (SQLite)
-- Third normal form: lookup tables for departments, resource types and
-- booking statuses; bookings reference users and resources by foreign key.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS departments (
    department_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS users (
    user_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    university_id   TEXT NOT NULL UNIQUE,          -- student / staff number
    full_name       TEXT NOT NULL,
    email           TEXT NOT NULL UNIQUE,
    password_hash   TEXT NOT NULL DEFAULT '',     -- empty for guests (cannot log in)
    is_guest        INTEGER NOT NULL DEFAULT 0 CHECK (is_guest IN (0, 1)),
    role            TEXT NOT NULL DEFAULT 'student'
                    CHECK (role IN ('student', 'staff', 'admin')),
    department_id   INTEGER REFERENCES departments(department_id) ON DELETE SET NULL,
    course          TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS resource_types (
    type_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS resources (
    resource_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    type_id         INTEGER NOT NULL REFERENCES resource_types(type_id),
    department_id   INTEGER REFERENCES departments(department_id) ON DELETE SET NULL,
    location        TEXT NOT NULL DEFAULT '',
    capacity        INTEGER NOT NULL DEFAULT 1 CHECK (capacity > 0),
    accessible      INTEGER NOT NULL DEFAULT 1 CHECK (accessible IN (0, 1)),
    active          INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
);

CREATE TABLE IF NOT EXISTS booking_statuses (
    status_id       INTEGER PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS bookings (
    booking_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    resource_id     INTEGER NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
    booking_date    TEXT NOT NULL,                 -- YYYY-MM-DD
    start_time      TEXT NOT NULL,                 -- HH:MM
    end_time        TEXT NOT NULL,                 -- HH:MM
    status_id       INTEGER NOT NULL DEFAULT 1 REFERENCES booking_statuses(status_id),
    reason          TEXT NOT NULL,
    attendees       INTEGER NOT NULL DEFAULT 1 CHECK (attendees > 0),
    manage_token    TEXT UNIQUE,                   -- secret link for guests to manage a booking
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (end_time > start_time)
);

CREATE INDEX IF NOT EXISTS idx_bookings_resource_date ON bookings(resource_id, booking_date);
CREATE INDEX IF NOT EXISTS idx_bookings_user ON bookings(user_id);
CREATE INDEX IF NOT EXISTS idx_bookings_date ON bookings(booking_date);

-- Weekly opening hours (0 = Monday ... 6 = Sunday)
CREATE TABLE IF NOT EXISTS opening_hours (
    day_of_week     INTEGER PRIMARY KEY CHECK (day_of_week BETWEEN 0 AND 6),
    open_time       TEXT NOT NULL,
    close_time      TEXT NOT NULL,
    is_closed       INTEGER NOT NULL DEFAULT 0 CHECK (is_closed IN (0, 1))
);

-- One-off closures: whole campus (resource_id NULL) or a single resource
CREATE TABLE IF NOT EXISTS closures (
    closure_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    closure_date    TEXT NOT NULL,
    resource_id     INTEGER REFERENCES resources(resource_id) ON DELETE CASCADE,
    reason          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS settings (
    key             TEXT PRIMARY KEY,
    value           TEXT NOT NULL
);
