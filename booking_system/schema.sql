-- Campus Learning Resource Booking System - relational schema (SQLite), version 4
--
-- Third normal form: lookup tables for departments, resource types, booking
-- statuses and booking reasons; bookings reference users and resources by
-- foreign key. The database itself enforces the rules that must never be
-- broken, even by a bug in the Python code:
--   * times are HH:MM between 00:00 and 24:00 and the end is after the start
--   * dates are real YYYY-MM-DD dates
--   * a resource can never hold two active bookings that overlap (trigger)
--   * people and resources with booking history cannot be hard-deleted
--
-- Statements are run one at a time by db.py; triggers are created last.

CREATE TABLE IF NOT EXISTS departments (
    department_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS institutional_students (
    student_number TEXT PRIMARY KEY NOT NULL,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    full_name TEXT NOT NULL,
    course TEXT NOT NULL,
    department TEXT,
    no_show_count INTEGER NOT NULL DEFAULT 0 CHECK (no_show_count >= 0),
    is_restricted INTEGER NOT NULL DEFAULT 0 CHECK (is_restricted IN (0, 1))
);

CREATE TABLE IF NOT EXISTS institutional_staff (
    staff_id TEXT PRIMARY KEY NOT NULL,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    full_name TEXT NOT NULL,
    department TEXT NOT NULL,
    no_show_count INTEGER NOT NULL DEFAULT 0 CHECK (no_show_count >= 0),
    is_restricted INTEGER NOT NULL DEFAULT 0 CHECK (is_restricted IN (0, 1))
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
    institutional_id TEXT CHECK (institutional_id IS NULL OR
                                   (role != 'admin' AND institutional_id = university_id)),
    student_number TEXT GENERATED ALWAYS AS
        (CASE WHEN role = 'student' THEN institutional_id END) STORED
        REFERENCES institutional_students(student_number),
    staff_id TEXT GENERATED ALWAYS AS
        (CASE WHEN role = 'staff' THEN institutional_id END) STORED
        REFERENCES institutional_staff(staff_id),
    department_id   INTEGER REFERENCES departments(department_id) ON DELETE SET NULL,
    course          TEXT,
    session_version INTEGER NOT NULL DEFAULT 0,   -- bumped to log out every session
    mfa_secret      TEXT,                          -- base32 TOTP secret
    mfa_enabled     INTEGER NOT NULL DEFAULT 0 CHECK (mfa_enabled IN (0, 1)),
    suspended_until TEXT,                          -- YYYY-MM-DD, set by an admin
    suspension_reason TEXT,
    no_show_reset_at TEXT,                         -- no-shows before this are forgiven
    no_show_exempt  INTEGER NOT NULL DEFAULT 0 CHECK (no_show_exempt IN (0, 1)),
    last_login_at   TEXT,
    anonymised_at   TEXT,                          -- personal data erased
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
    active          INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    category TEXT NOT NULL DEFAULT 'study_room'
        CHECK (category IN ('lab_classroom', 'study_room', 'physical_device')),
    sub_type TEXT,
    device_number INTEGER,
    specs_or_attributes TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(specs_or_attributes)),
    opening_hours TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(opening_hours)),
    CHECK (CASE category
        WHEN 'lab_classroom' THEN sub_type IS NOT NULL AND sub_type IN ('Lab', 'Classroom')
                                  AND device_number IS NULL
        WHEN 'physical_device' THEN sub_type IS NOT NULL
                                    AND sub_type IN ('Computer', 'Camera', 'Audio Kit')
                                    AND typeof(device_number) = 'integer' AND device_number >= 1
        ELSE sub_type IS NULL AND device_number IS NULL END)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_resources_device_unit
    ON resources(sub_type, device_number) WHERE category = 'physical_device';
CREATE INDEX IF NOT EXISTS idx_resources_category_active ON resources(category, active);

CREATE TABLE IF NOT EXISTS booking_statuses (
    status_id       INTEGER PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS booking_reasons (
    name            TEXT PRIMARY KEY
);

-- Weekly or fortnightly repeating bookings (staff and admins)
CREATE TABLE IF NOT EXISTS recurring_series (
    series_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
    resource_id     INTEGER NOT NULL REFERENCES resources(resource_id) ON DELETE RESTRICT,
    created_by      INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    first_date      TEXT NOT NULL CHECK (date(first_date) IS first_date),
    start_time      TEXT NOT NULL,
    end_time        TEXT NOT NULL,
    occurrences     INTEGER NOT NULL CHECK (occurrences BETWEEN 2 AND 52),
    interval_weeks  INTEGER NOT NULL DEFAULT 1 CHECK (interval_weeks IN (1, 2)),
    reason          TEXT NOT NULL REFERENCES booking_reasons(name),
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS bookings (
    booking_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE DEFAULT (lower(hex(randomblob(16)))),
    submitted_by TEXT,
    user_id INTEGER REFERENCES users(user_id) ON DELETE RESTRICT,
    -- The profile preserves guest fair-use, history and notification behavior.
    guest_profile_id INTEGER REFERENCES users(user_id) ON DELETE RESTRICT,
    profile_id INTEGER GENERATED ALWAYS AS (coalesce(user_id, guest_profile_id)) VIRTUAL,
    guest_name TEXT,
    guest_email TEXT COLLATE NOCASE,
    guest_institutional_id TEXT,
    booker_role TEXT NOT NULL DEFAULT 'student' CHECK (booker_role IN ('student', 'staff')),
    booking_type TEXT NOT NULL DEFAULT 'standard'
        CHECK (booking_type IN ('standard', 'staff_private', 'staff_event',
                                'device_loan', 'computer_request')),
    expected_return_at TEXT,
    actual_return_at TEXT,
    days_late INTEGER NOT NULL DEFAULT 0 CHECK (days_late >= 0),
    hold_until TEXT CHECK (hold_until IS NULL OR datetime(hold_until) IS NOT NULL),
    event_capacity INTEGER CHECK (event_capacity > 0),
    resource_id     INTEGER NOT NULL REFERENCES resources(resource_id) ON DELETE RESTRICT,
    booking_date    TEXT NOT NULL CHECK (date(booking_date) IS booking_date),
    start_time      TEXT NOT NULL CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                         AND start_time < '24:00'),
    end_time        TEXT NOT NULL CHECK (end_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                         AND end_time <= '24:00'),
    status_id       INTEGER NOT NULL DEFAULT 1 REFERENCES booking_statuses(status_id),
    reason          TEXT NOT NULL REFERENCES booking_reasons(name),
    attendees       INTEGER NOT NULL DEFAULT 1 CHECK (attendees > 0),
    manage_token    TEXT UNIQUE,                   -- secret link for guests to manage a booking
    series_id       INTEGER REFERENCES recurring_series(series_id) ON DELETE SET NULL,
    checked_in_at   TEXT,                          -- when the person arrived
    reminder_sent_at TEXT,
    created_by      INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    status TEXT GENERATED ALWAYS AS (CASE status_id
        WHEN 1 THEN 'confirmed' WHEN 2 THEN 'cancelled' WHEN 3 THEN 'completed'
        WHEN 4 THEN 'no_show' WHEN 5 THEN 'pending_approval' WHEN 6 THEN 'checked_out'
        WHEN 7 THEN 'returned' WHEN 8 THEN 'released' END) VIRTUAL,
    CHECK (end_time > start_time),
    CHECK ((user_id IS NOT NULL AND guest_profile_id IS NULL AND guest_name IS NULL
            AND guest_email IS NULL AND guest_institutional_id IS NULL)
           OR (user_id IS NULL AND guest_profile_id IS NOT NULL AND guest_name IS NOT NULL
               AND guest_email IS NOT NULL AND guest_institutional_id IS NOT NULL)),
    CHECK (booking_type != 'staff_event' OR (booker_role = 'staff' AND event_capacity IS NOT NULL)),
    CHECK (event_capacity IS NULL OR booking_type = 'staff_event'),
    CHECK (status IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_bookings_resource_date ON bookings(resource_id, booking_date);
CREATE INDEX IF NOT EXISTS idx_bookings_user_date ON bookings(user_id, booking_date, status_id);
CREATE INDEX IF NOT EXISTS idx_bookings_status_date ON bookings(status_id, booking_date);
CREATE INDEX IF NOT EXISTS idx_bookings_date ON bookings(booking_date);
CREATE INDEX IF NOT EXISTS idx_bookings_series ON bookings(series_id);
CREATE INDEX IF NOT EXISTS idx_bookings_profile_date ON bookings(profile_id, booking_date, status_id);
CREATE INDEX IF NOT EXISTS idx_bookings_guest_identity
    ON bookings(booker_role, guest_institutional_id, guest_email) WHERE user_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_bookings_holds ON bookings(hold_until) WHERE status_id = 5;

CREATE TABLE IF NOT EXISTS event_attendees (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id INTEGER NOT NULL REFERENCES bookings(booking_id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    student_number TEXT NOT NULL REFERENCES institutional_students(student_number),
    student_email TEXT NOT NULL COLLATE NOCASE,
    student_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'cancelled')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (booking_id, student_number)
);
CREATE INDEX IF NOT EXISTS idx_event_attendees_user ON event_attendees(user_id);

CREATE TABLE IF NOT EXISTS no_show_appeals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    institutional_id TEXT NOT NULL,
    applicant_role TEXT NOT NULL CHECK (applicant_role IN ('student', 'staff')),
    student_number TEXT GENERATED ALWAYS AS
        (CASE WHEN applicant_role = 'student' THEN institutional_id END) STORED
        REFERENCES institutional_students(student_number),
    staff_id TEXT GENERATED ALWAYS AS
        (CASE WHEN applicant_role = 'staff' THEN institutional_id END) STORED
        REFERENCES institutional_staff(staff_id),
    applicant_email TEXT NOT NULL COLLATE NOCASE,
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    admin_notes TEXT,
    reviewed_by INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    reviewed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_appeals_applicant ON no_show_appeals(applicant_role, institutional_id);
CREATE INDEX IF NOT EXISTS idx_appeals_queue ON no_show_appeals(status, created_at);

-- Weekly opening hours for the whole campus (0 = Monday ... 6 = Sunday)
CREATE TABLE IF NOT EXISTS opening_hours (
    day_of_week     INTEGER PRIMARY KEY CHECK (day_of_week BETWEEN 0 AND 6),
    open_time       TEXT NOT NULL CHECK (open_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    close_time      TEXT NOT NULL CHECK (close_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                         AND close_time <= '24:00'),
    is_closed       INTEGER NOT NULL DEFAULT 0 CHECK (is_closed IN (0, 1)),
    CHECK (is_closed = 1 OR close_time > open_time)
);

-- Optional per-resource weekly hours that override the campus hours
CREATE TABLE IF NOT EXISTS resource_hours (
    resource_id     INTEGER NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
    day_of_week     INTEGER NOT NULL CHECK (day_of_week BETWEEN 0 AND 6),
    open_time       TEXT NOT NULL CHECK (open_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    close_time      TEXT NOT NULL CHECK (close_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                         AND close_time <= '24:00'),
    is_closed       INTEGER NOT NULL DEFAULT 0 CHECK (is_closed IN (0, 1)),
    PRIMARY KEY (resource_id, day_of_week),
    CHECK (is_closed = 1 OR close_time > open_time)
);

-- One-off closures: whole campus (resource_id NULL) or one resource,
-- for the whole day (no times) or part of it (start_time..end_time)
CREATE TABLE IF NOT EXISTS closures (
    closure_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    closure_date    TEXT NOT NULL CHECK (date(closure_date) IS closure_date),
    resource_id     INTEGER REFERENCES resources(resource_id) ON DELETE CASCADE,
    start_time      TEXT CHECK (start_time IS NULL OR start_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    end_time        TEXT CHECK (end_time IS NULL OR (end_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                                     AND end_time <= '24:00')),
    reason          TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK ((start_time IS NULL AND end_time IS NULL)
           OR (start_time IS NOT NULL AND end_time IS NOT NULL AND end_time > start_time))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_closures_unique
    ON closures(closure_date, IFNULL(resource_id, 0), IFNULL(start_time, ''));
CREATE INDEX IF NOT EXISTS idx_closures_date ON closures(closure_date);

CREATE TABLE IF NOT EXISTS settings (
    key             TEXT PRIMARY KEY,
    value           TEXT NOT NULL
);

-- Audit trail: one row per change to a booking. booking_id is deliberately not
-- a foreign key, so the record of a deletion survives the deleted booking.
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    actor_role TEXT NOT NULL CHECK (actor_role IN ('student', 'staff', 'admin', 'system')),
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id INTEGER,
    metadata TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_logs(target_type, target_id);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at);

CREATE VIEW IF NOT EXISTS booking_events AS
    SELECT id AS event_id, CASE WHEN target_type = 'booking' THEN target_id END AS booking_id,
           actor_id, actor_role, action, coalesce(json_extract(metadata, '$.details'), '') AS details,
           created_at
    FROM audit_logs WHERE target_type IN ('booking', 'series');

-- In-app notifications
CREATE TABLE IF NOT EXISTS notifications (
    notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    subject         TEXT NOT NULL,
    body            TEXT NOT NULL DEFAULT '',
    link            TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    read_at         TEXT
);
CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, read_at);

-- Email outbox: written inside the same transaction as the change that caused
-- it, delivered afterwards, so a rolled-back change never sends an email.
CREATE TABLE IF NOT EXISTS notification_logs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient_email TEXT NOT NULL,
    notification_type TEXT NOT NULL DEFAULT 'booking',
    subject         TEXT NOT NULL,
    body            TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    sent_at         TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    status TEXT GENERATED ALWAYS AS (CASE WHEN sent_at IS NOT NULL THEN 'sent'
        WHEN attempts >= 5 THEN 'failed' ELSE 'pending' END) VIRTUAL
);
CREATE INDEX IF NOT EXISTS idx_notifications_unsent ON notification_logs(sent_at);
CREATE INDEX IF NOT EXISTS idx_notifications_recipient ON notification_logs(recipient_email, id);
CREATE VIEW IF NOT EXISTS emails AS
    SELECT id AS email_id, recipient_email AS to_address, subject, body, created_at,
           sent_at, attempts, last_error FROM notification_logs;

-- Waiting list for a resource and time that is already taken
CREATE TABLE IF NOT EXISTS waitlist (
    waitlist_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    resource_id     INTEGER NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
    booking_date    TEXT NOT NULL CHECK (date(booking_date) IS booking_date),
    start_time      TEXT NOT NULL CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    end_time        TEXT NOT NULL CHECK (end_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                         AND end_time <= '24:00'),
    reason          TEXT NOT NULL REFERENCES booking_reasons(name),
    attendees       INTEGER NOT NULL DEFAULT 1 CHECK (attendees > 0),
    status          TEXT NOT NULL DEFAULT 'waiting'
                    CHECK (status IN ('waiting', 'booked', 'expired', 'left')),
    booking_id      INTEGER REFERENCES bookings(booking_id) ON DELETE SET NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (end_time > start_time)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_waitlist_unique_waiting
    ON waitlist(user_id, resource_id, booking_date, start_time) WHERE status = 'waiting';
CREATE INDEX IF NOT EXISTS idx_waitlist_slot ON waitlist(resource_id, booking_date, status);

-- Login attempts (brute-force protection that works across server processes)
CREATE TABLE IF NOT EXISTS login_attempts (
    attempt_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    email           TEXT NOT NULL,
    ip_address      TEXT NOT NULL DEFAULT '',
    success         INTEGER NOT NULL CHECK (success IN (0, 1)),
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_attempts_email ON login_attempts(email, created_at);
CREATE INDEX IF NOT EXISTS idx_login_attempts_ip ON login_attempts(ip_address, created_at);

-- One-time email codes (registration, returning guests)
CREATE TABLE IF NOT EXISTS verification_codes (
    code_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    email           TEXT NOT NULL,
    purpose         TEXT NOT NULL CHECK (purpose IN ('register', 'guest')),
    code_hash       TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    used_at         TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    payload         TEXT,                          -- pending registration / booking (JSON)
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_codes_email ON verification_codes(email, purpose);

-- Idempotency: each booking form carries a one-time token. A repeated submit
-- (double click, browser retry) finds the token already used and is sent to
-- the first result instead of creating a second booking.
CREATE TABLE IF NOT EXISTS form_tokens (
    token           TEXT PRIMARY KEY,
    result_url      TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TRIGGER IF NOT EXISTS trg_event_attendees_parent_insert
BEFORE INSERT ON event_attendees
BEGIN
    SELECT RAISE(ABORT, 'invalid_event_booking')
    WHERE NOT EXISTS (SELECT 1 FROM bookings b JOIN resources r USING (resource_id)
                      WHERE b.booking_id = NEW.booking_id AND b.booking_type = 'staff_event'
                        AND r.category = 'lab_classroom');
END;

CREATE TRIGGER IF NOT EXISTS trg_event_attendees_parent_update
BEFORE UPDATE OF booking_id ON event_attendees
BEGIN
    SELECT RAISE(ABORT, 'invalid_event_booking')
    WHERE NOT EXISTS (SELECT 1 FROM bookings b JOIN resources r USING (resource_id)
                      WHERE b.booking_id = NEW.booking_id AND b.booking_type = 'staff_event'
                        AND r.category = 'lab_classroom');
END;

CREATE VIEW IF NOT EXISTS resource_opening_hours AS
    SELECT resource_id, json_group_object(day_of_week,
        json_object('open', open_time, 'close', close_time, 'closed', is_closed)) AS hours
    FROM resource_hours GROUP BY resource_id;

CREATE TRIGGER IF NOT EXISTS trg_resource_hours_insert AFTER INSERT ON resource_hours
BEGIN
    UPDATE resources SET opening_hours = (SELECT hours FROM resource_opening_hours
                                          WHERE resource_id = NEW.resource_id)
    WHERE resource_id = NEW.resource_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_resource_hours_update AFTER UPDATE ON resource_hours
BEGIN
    UPDATE resources SET opening_hours = coalesce((SELECT hours FROM resource_opening_hours
                                                    WHERE resource_id = resources.resource_id), '{}')
    WHERE resource_id IN (OLD.resource_id, NEW.resource_id);
END;

CREATE TRIGGER IF NOT EXISTS trg_resource_hours_delete AFTER DELETE ON resource_hours
BEGIN
    UPDATE resources SET opening_hours = coalesce((SELECT hours FROM resource_opening_hours
                                                    WHERE resource_id = OLD.resource_id), '{}')
    WHERE resource_id = OLD.resource_id;
END;

-- A resource may never hold two overlapping reservations.
CREATE TRIGGER IF NOT EXISTS trg_bookings_no_overlap_insert
BEFORE INSERT ON bookings
WHEN NEW.status_id NOT IN (2, 8)
BEGIN
    SELECT RAISE(ABORT, 'booking_overlap')
    WHERE EXISTS (SELECT 1 FROM bookings b
                  WHERE b.resource_id = NEW.resource_id
                    AND b.booking_date = NEW.booking_date
                    AND b.status_id NOT IN (2, 8)
                    AND b.start_time < NEW.end_time
                    AND b.end_time > NEW.start_time);
END;

CREATE TRIGGER IF NOT EXISTS trg_bookings_no_overlap_update
BEFORE UPDATE OF resource_id, booking_date, start_time, end_time, status_id ON bookings
WHEN NEW.status_id NOT IN (2, 8)
BEGIN
    SELECT RAISE(ABORT, 'booking_overlap')
    WHERE EXISTS (SELECT 1 FROM bookings b
                  WHERE b.resource_id = NEW.resource_id
                    AND b.booking_date = NEW.booking_date
                    AND b.booking_id != NEW.booking_id
                    AND b.status_id NOT IN (2, 8)
                    AND b.start_time < NEW.end_time
                    AND b.end_time > NEW.start_time);
END;
