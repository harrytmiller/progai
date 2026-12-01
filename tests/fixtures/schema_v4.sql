-- Campus Learning Resource Booking System - relational schema (SQLite), version 4
--
-- Third normal form: lookup tables for departments, resource types, booking
-- statuses and booking reasons; bookings reference users and resources by
-- foreign key. The database itself enforces the rules that must never be
-- broken, even by a bug in the Python code:
--   * a registered identity comes from the institutional directory, through a
--     role-specific foreign key (students -> institutional_students, staff ->
--     institutional_staff); admins have neither
--   * times are HH:MM between 00:00 and 24:00 and the end is after the start
--   * dates are real YYYY-MM-DD dates
--   * a resource can never hold two active bookings that overlap (trigger)
--   * a booking type must suit the resource category (trigger)
--   * an event can never hold more confirmed attendees than its capacity (trigger)
--   * a device can only be checked out once at a time (partial unique index)
--   * people and resources with booking history cannot be hard-deleted
--   * the audit log can only be appended to (triggers)
--
-- Naming: every table's key is <entity>_id (booking_id, user_id ...), which is
-- what the specification calls "id". Statements are run one at a time by
-- db.py; indexes and triggers are created after the tables.

CREATE TABLE IF NOT EXISTS departments (
    department_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE
);

-- ------------------------------------------------------------------------
-- Institutional directory: the university's own records. The application
-- reads them to verify who someone is; registration never creates or edits
-- them. Identifiers are TEXT so leading zeros are kept.
CREATE TABLE IF NOT EXISTS institutional_students (
    student_number  TEXT PRIMARY KEY CHECK (length(student_number) BETWEEN 4 AND 20
                                            AND student_number NOT GLOB '*[^0-9A-Z]*'),
    email           TEXT NOT NULL UNIQUE CHECK (email = lower(email) AND email LIKE '%_@_%._%'),
    full_name       TEXT NOT NULL CHECK (length(trim(full_name)) > 0),
    course          TEXT NOT NULL DEFAULT '',
    no_show_count   INTEGER NOT NULL DEFAULT 0 CHECK (no_show_count >= 0),
    is_restricted   INTEGER NOT NULL DEFAULT 0 CHECK (is_restricted IN (0, 1)),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS institutional_staff (
    staff_id        TEXT PRIMARY KEY CHECK (length(staff_id) BETWEEN 4 AND 20
                                            AND staff_id NOT GLOB '*[^0-9A-Z]*'),
    email           TEXT NOT NULL UNIQUE CHECK (email = lower(email) AND email LIKE '%_@_%._%'),
    full_name       TEXT NOT NULL CHECK (length(trim(full_name)) > 0),
    department      TEXT NOT NULL DEFAULT '',
    no_show_count   INTEGER NOT NULL DEFAULT 0 CHECK (no_show_count >= 0),
    is_restricted   INTEGER NOT NULL DEFAULT 0 CHECK (is_restricted IN (0, 1)),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- People who use the system. A row is either an account (is_guest = 0) or a
-- guest identity (is_guest = 1, no password) that holds a guest's bookings.
-- Both point at the same directory record, so a guest who registers becomes
-- an account in place and keeps their history ("linking").
-- Accounts created before version 4 have no directory link ("legacy"); the
-- CLI command `link-legacy-accounts` links those whose ID and email match.
CREATE TABLE IF NOT EXISTS users (
    user_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    university_id   TEXT NOT NULL UNIQUE,          -- the institutional ID (display + search)
    full_name       TEXT NOT NULL,
    email           TEXT NOT NULL UNIQUE,
    password_hash   TEXT NOT NULL DEFAULT '',     -- empty for guests (cannot log in)
    is_guest        INTEGER NOT NULL DEFAULT 0 CHECK (is_guest IN (0, 1)),
    role            TEXT NOT NULL DEFAULT 'student'
                    CHECK (role IN ('student', 'staff', 'admin')),
    student_number  TEXT UNIQUE REFERENCES institutional_students(student_number)
                    ON DELETE RESTRICT ON UPDATE CASCADE,
    staff_id        TEXT UNIQUE REFERENCES institutional_staff(staff_id)
                    ON DELETE RESTRICT ON UPDATE CASCADE,
    institutional_id TEXT GENERATED ALWAYS AS (COALESCE(student_number, staff_id)) VIRTUAL,
    identity_verified_at TEXT,                     -- when the directory link was proven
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
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    -- the directory link must match the role (no polymorphic key)
    CHECK (student_number IS NULL OR role = 'student'),
    CHECK (staff_id IS NULL OR role = 'staff'),
    CHECK (student_number IS NULL OR university_id = student_number),
    CHECK (staff_id IS NULL OR university_id = staff_id),
    CHECK ((student_number IS NULL AND staff_id IS NULL) = (identity_verified_at IS NULL)),
    CHECK (role != 'admin' OR is_guest = 0),
    CHECK (is_guest = 0 OR password_hash = '')
);
CREATE INDEX IF NOT EXISTS idx_users_role ON users(role, anonymised_at);

-- category and sub_type are decided by the type, and copied onto each resource
-- through a composite foreign key, so the two can never disagree.
CREATE TABLE IF NOT EXISTS resource_types (
    type_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    category        TEXT NOT NULL DEFAULT 'study_room'
                    CHECK (category IN ('study_room', 'lab_classroom', 'physical_device',
                                        'support_session', 'specialist_equipment')),
    sub_type        TEXT NOT NULL DEFAULT 'Study room',
    CHECK (category != 'lab_classroom' OR sub_type IN ('Lab', 'Classroom')),
    UNIQUE (type_id, category, sub_type)
);

CREATE TABLE IF NOT EXISTS resources (
    resource_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    type_id         INTEGER NOT NULL REFERENCES resource_types(type_id),
    category        TEXT NOT NULL DEFAULT 'study_room',
    sub_type        TEXT NOT NULL DEFAULT 'Study room',
    device_number   INTEGER CHECK (device_number IS NULL OR device_number > 0),
    attributes      TEXT NOT NULL DEFAULT '{}'
                    CHECK (json_valid(attributes) AND json_type(attributes) = 'object'),
    department_id   INTEGER REFERENCES departments(department_id) ON DELETE SET NULL,
    location        TEXT NOT NULL DEFAULT '',
    capacity        INTEGER NOT NULL DEFAULT 1 CHECK (capacity > 0),
    accessible      INTEGER NOT NULL DEFAULT 1 CHECK (accessible IN (0, 1)),
    active          INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    CHECK (category != 'physical_device' OR device_number IS NOT NULL),
    CHECK (category != 'lab_classroom' OR sub_type IN ('Lab', 'Classroom')),
    FOREIGN KEY (type_id, category, sub_type)
        REFERENCES resource_types(type_id, category, sub_type) ON UPDATE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_resources_device_unit
    ON resources(sub_type, device_number) WHERE device_number IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_resources_category ON resources(category, active);

CREATE TABLE IF NOT EXISTS booking_statuses (
    status_id       INTEGER PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,         -- shown to people
    code            TEXT UNIQUE                   -- machine name (pending_approval, ...)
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

-- Status ids: 1 confirmed, 2 cancelled, 3 completed, 4 no_show,
-- 5 pending_approval, 6 checked_out, 7 returned, 8 released.
-- Cancelled (2) and released (8) bookings do not hold the resource.
CREATE TABLE IF NOT EXISTS bookings (
    booking_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT UNIQUE,                   -- the submission that created it
    user_id         INTEGER NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
    resource_id     INTEGER NOT NULL REFERENCES resources(resource_id) ON DELETE RESTRICT,
    booking_type    TEXT NOT NULL DEFAULT 'standard'
                    CHECK (booking_type IN ('standard', 'staff_private', 'staff_event',
                                            'device_loan', 'computer_request')),
    booker_role     TEXT CHECK (booker_role IS NULL OR booker_role IN ('student', 'staff')),
    -- what a guest gave when booking; kept unchanged if they register later
    guest_name      TEXT,
    guest_email     TEXT,
    guest_institutional_id TEXT,
    booking_date    TEXT NOT NULL CHECK (date(booking_date) IS booking_date),
    start_time      TEXT NOT NULL CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                         AND start_time < '24:00'),
    end_time        TEXT NOT NULL CHECK (end_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                         AND end_time <= '24:00'),
    status_id       INTEGER NOT NULL DEFAULT 1 REFERENCES booking_statuses(status_id),
    reason          TEXT NOT NULL REFERENCES booking_reasons(name),
    attendees       INTEGER NOT NULL DEFAULT 1 CHECK (attendees > 0),
    event_capacity  INTEGER CHECK (event_capacity IS NULL OR event_capacity > 0),
    expected_return_at TEXT,                       -- device loans (local time)
    actual_return_at TEXT,
    days_late       INTEGER NOT NULL DEFAULT 0 CHECK (days_late >= 0),
    hold_until      TEXT,                          -- a pending request holds the slot until then
    manage_token    TEXT UNIQUE,                   -- secret link for guests to manage a booking
    series_id       INTEGER REFERENCES recurring_series(series_id) ON DELETE SET NULL,
    checked_in_at   TEXT,                          -- when the person arrived
    reminder_sent_at TEXT,
    created_by      INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    -- both times are validated HH:MM above, so text order equals time order
    CHECK (end_time > start_time),
    CHECK ((guest_name IS NULL) = (guest_email IS NULL)
           AND (guest_email IS NULL) = (guest_institutional_id IS NULL)),
    CHECK ((booking_type = 'staff_event') = (event_capacity IS NOT NULL)),
    CHECK (booking_type NOT IN ('staff_private', 'staff_event')
           OR booker_role IS NULL OR booker_role = 'staff'),
    CHECK (booking_type IN ('device_loan', 'computer_request')
           OR (expected_return_at IS NULL AND actual_return_at IS NULL)),
    CHECK (status_id NOT IN (6, 7) OR booking_type IN ('device_loan', 'computer_request')),
    CHECK ((status_id = 7) = (actual_return_at IS NOT NULL)),
    CHECK (days_late = 0 OR status_id = 7),
    CHECK (status_id NOT IN (5, 8) OR booking_type = 'computer_request'),
    CHECK (hold_until IS NULL OR status_id IN (5, 8))
);

CREATE INDEX IF NOT EXISTS idx_bookings_resource_date ON bookings(resource_id, booking_date);
CREATE INDEX IF NOT EXISTS idx_bookings_user_date ON bookings(user_id, booking_date, status_id);
CREATE INDEX IF NOT EXISTS idx_bookings_status_date ON bookings(status_id, booking_date);
CREATE INDEX IF NOT EXISTS idx_bookings_date ON bookings(booking_date);
CREATE INDEX IF NOT EXISTS idx_bookings_series ON bookings(series_id);
CREATE INDEX IF NOT EXISTS idx_bookings_guest ON bookings(guest_institutional_id, guest_email)
    WHERE guest_institutional_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_bookings_hold ON bookings(hold_until) WHERE status_id = 5;
-- A device unit can be out with one person at a time
CREATE UNIQUE INDEX IF NOT EXISTS idx_bookings_one_checkout
    ON bookings(resource_id) WHERE status_id = 6;

-- Students who signed up to a staff event (a staff_event booking of a lab or classroom)
CREATE TABLE IF NOT EXISTS event_attendees (
    attendee_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id      INTEGER NOT NULL REFERENCES bookings(booking_id) ON DELETE CASCADE,
    user_id         INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    student_number  TEXT NOT NULL REFERENCES institutional_students(student_number)
                    ON DELETE RESTRICT ON UPDATE CASCADE,
    student_email   TEXT NOT NULL,
    student_name    TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'cancelled')),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (booking_id, student_number)
);
CREATE INDEX IF NOT EXISTS idx_attendees_booking ON event_attendees(booking_id, status);
CREATE INDEX IF NOT EXISTS idx_attendees_user ON event_attendees(user_id);

-- Appeals against recorded no-shows, reviewed by an admin
CREATE TABLE IF NOT EXISTS no_show_appeals (
    appeal_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    institutional_id TEXT NOT NULL,
    applicant_role  TEXT NOT NULL CHECK (applicant_role IN ('student', 'staff')),
    student_number  TEXT REFERENCES institutional_students(student_number) ON UPDATE CASCADE,
    staff_id        TEXT REFERENCES institutional_staff(staff_id) ON UPDATE CASCADE,
    applicant_email TEXT NOT NULL,
    reason          TEXT NOT NULL CHECK (length(trim(reason)) BETWEEN 10 AND 2000),
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'rejected')),
    admin_notes     TEXT,
    reviewed_by     INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    reviewed_at     TEXT,
    CHECK ((applicant_role = 'student' AND student_number = institutional_id AND staff_id IS NULL)
           OR (applicant_role = 'staff' AND staff_id = institutional_id
               AND student_number IS NULL)),
    CHECK ((status = 'pending') = (reviewed_at IS NULL)),
    CHECK (status = 'pending' OR reviewed_by IS NOT NULL OR reviewed_at IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_appeals_one_pending
    ON no_show_appeals(applicant_role, institutional_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_appeals_status ON no_show_appeals(status, created_at);

-- Weekly opening hours for the whole campus (0 = Monday ... 6 = Sunday)
CREATE TABLE IF NOT EXISTS opening_hours (
    day_of_week     INTEGER PRIMARY KEY CHECK (day_of_week BETWEEN 0 AND 6),
    open_time       TEXT NOT NULL CHECK (open_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    close_time      TEXT NOT NULL CHECK (close_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                         AND close_time <= '24:00'),
    is_closed       INTEGER NOT NULL DEFAULT 0 CHECK (is_closed IN (0, 1)),
    CHECK (is_closed = 1 OR close_time > open_time)
);

-- Optional per-resource weekly hours that override the campus hours. This is
-- the validated, structured form of a resource's opening hours.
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

-- Append-only audit log for every change. actor_id is deliberately not a
-- foreign key: the record of who did something outlives their account.
-- metadata never holds passwords, codes, tokens or contact details.
CREATE TABLE IF NOT EXISTS audit_logs (
    audit_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id        INTEGER,
    actor_role      TEXT NOT NULL
                    CHECK (actor_role IN ('student', 'staff', 'admin', 'guest', 'system')),
    action          TEXT NOT NULL CHECK (length(action) BETWEEN 1 AND 60),
    target_type     TEXT NOT NULL CHECK (target_type IN ('booking', 'series', 'user', 'resource',
                                                         'event_attendee', 'appeal', 'directory',
                                                         'settings')),
    target_id       TEXT,
    metadata        TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata)),
    request_id      TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_logs(target_type, target_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_logs(actor_id);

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

-- Email log and outbox: written inside the same transaction as the change that
-- caused it, delivered afterwards, so a rolled-back change never sends an email.
-- status is 'sent' only after the mail server accepted the message.
CREATE TABLE IF NOT EXISTS notification_logs (
    log_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient_email TEXT NOT NULL,
    notification_type TEXT NOT NULL DEFAULT 'general',
    subject         TEXT NOT NULL,
    body            TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed')),
    attempts        INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error      TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    sent_at         TEXT,
    CHECK ((status = 'sent') = (sent_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_notification_logs_pending ON notification_logs(status, log_id);
CREATE INDEX IF NOT EXISTS idx_notification_logs_recipient ON notification_logs(recipient_email);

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

-- One-time email codes (registration, guests). ip_address limits how many
-- codes one client can trigger across many addresses.
CREATE TABLE IF NOT EXISTS verification_codes (
    code_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    email           TEXT NOT NULL,
    purpose         TEXT NOT NULL CHECK (purpose IN ('register', 'guest')),
    code_hash       TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    used_at         TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    payload         TEXT,                          -- pending registration / booking (JSON)
    ip_address      TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_codes_email ON verification_codes(email, purpose);
CREATE INDEX IF NOT EXISTS idx_codes_ip ON verification_codes(ip_address, created_at);

-- Idempotency: each form carries a one-time key. A repeated submit (double
-- click, browser retry) by the same person with the same content gets the
-- first result; the same key from someone else or with different content is
-- refused.
CREATE TABLE IF NOT EXISTS form_tokens (
    token           TEXT PRIMARY KEY CHECK (length(token) BETWEEN 16 AND 64),
    result_url      TEXT NOT NULL,
    actor           TEXT NOT NULL DEFAULT '',      -- user id, or the verified guest email
    operation       TEXT NOT NULL DEFAULT '',
    fingerprint     TEXT NOT NULL DEFAULT '',      -- sha256 of the canonical request
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Rows an upgrade could not carry into the new schema are kept here (as JSON)
-- for an admin to review, never silently dropped.
CREATE TABLE IF NOT EXISTS migration_quarantine (
    quarantine_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    from_version    INTEGER NOT NULL,
    table_name      TEXT NOT NULL,
    row_data        TEXT NOT NULL CHECK (json_valid(row_data)),
    reason          TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ------------------------------------------------------------------ triggers
-- A resource may never hold two blocking (not cancelled / released) bookings
-- that overlap. Intervals are half-open: [start, end).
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

-- The booking type must suit the resource: standard -> rooms, labs, support,
-- in-place specialist equipment;
-- staff_private / staff_event -> labs and classrooms; device_loan -> devices
-- other than computers; computer_request -> computers. Event capacity <= room.
CREATE TRIGGER IF NOT EXISTS trg_bookings_type_insert
BEFORE INSERT ON bookings
BEGIN
    SELECT RAISE(ABORT, 'booking_type_category')
    WHERE NOT EXISTS (
        SELECT 1 FROM resources r WHERE r.resource_id = NEW.resource_id AND (
            (NEW.booking_type = 'standard'
                AND r.category IN ('study_room', 'lab_classroom', 'support_session',
                                       'specialist_equipment'))
            OR (NEW.booking_type IN ('staff_private', 'staff_event')
                AND r.category = 'lab_classroom')
            OR (NEW.booking_type = 'device_loan'
                AND r.category = 'physical_device' AND r.sub_type != 'Computer')
            OR (NEW.booking_type = 'computer_request'
                AND r.category = 'physical_device' AND r.sub_type = 'Computer')));
    SELECT RAISE(ABORT, 'event_capacity_exceeds_room')
    WHERE NEW.event_capacity IS NOT NULL AND NEW.event_capacity >
          (SELECT capacity FROM resources WHERE resource_id = NEW.resource_id);
END;

CREATE TRIGGER IF NOT EXISTS trg_bookings_type_update
BEFORE UPDATE OF resource_id, booking_type, event_capacity ON bookings
BEGIN
    SELECT RAISE(ABORT, 'booking_type_category')
    WHERE NOT EXISTS (
        SELECT 1 FROM resources r WHERE r.resource_id = NEW.resource_id AND (
            (NEW.booking_type = 'standard'
                AND r.category IN ('study_room', 'lab_classroom', 'support_session',
                                       'specialist_equipment'))
            OR (NEW.booking_type IN ('staff_private', 'staff_event')
                AND r.category = 'lab_classroom')
            OR (NEW.booking_type = 'device_loan'
                AND r.category = 'physical_device' AND r.sub_type != 'Computer')
            OR (NEW.booking_type = 'computer_request'
                AND r.category = 'physical_device' AND r.sub_type = 'Computer')));
    SELECT RAISE(ABORT, 'event_capacity_exceeds_room')
    WHERE NEW.event_capacity IS NOT NULL AND NEW.event_capacity >
          (SELECT capacity FROM resources WHERE resource_id = NEW.resource_id);
    SELECT RAISE(ABORT, 'event_capacity_below_attendees')
    WHERE NEW.event_capacity IS NOT NULL AND NEW.event_capacity <
          (SELECT COUNT(*) FROM event_attendees a
           WHERE a.booking_id = NEW.booking_id AND a.status = 'confirmed');
END;

-- Attendees: only on staff events, only real directory students (matching
-- email), never more confirmed than the event's capacity.
CREATE TRIGGER IF NOT EXISTS trg_attendees_insert
BEFORE INSERT ON event_attendees
BEGIN
    SELECT RAISE(ABORT, 'attendee_not_event')
    WHERE NOT EXISTS (SELECT 1 FROM bookings b JOIN resources r ON r.resource_id = b.resource_id
                      WHERE b.booking_id = NEW.booking_id AND b.booking_type = 'staff_event'
                        AND r.category = 'lab_classroom');
    SELECT RAISE(ABORT, 'attendee_identity')
    WHERE NOT EXISTS (SELECT 1 FROM institutional_students s
                      WHERE s.student_number = NEW.student_number AND s.email = NEW.student_email);
    SELECT RAISE(ABORT, 'event_full')
    WHERE NEW.status = 'confirmed' AND
          (SELECT COUNT(*) FROM event_attendees a
           WHERE a.booking_id = NEW.booking_id AND a.status = 'confirmed')
          >= (SELECT event_capacity FROM bookings WHERE booking_id = NEW.booking_id);
END;

CREATE TRIGGER IF NOT EXISTS trg_attendees_rejoin
BEFORE UPDATE OF status ON event_attendees
WHEN NEW.status = 'confirmed' AND OLD.status != 'confirmed'
BEGIN
    SELECT RAISE(ABORT, 'event_full')
    WHERE (SELECT COUNT(*) FROM event_attendees a
           WHERE a.booking_id = NEW.booking_id AND a.status = 'confirmed')
          >= (SELECT event_capacity FROM bookings WHERE booking_id = NEW.booking_id);
END;

-- The audit log is append-only
CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
BEFORE UPDATE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_log_is_append_only');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
BEFORE DELETE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_log_is_append_only');
END;
