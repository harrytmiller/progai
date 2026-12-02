-- Campus Learning Resource Booking System - relational schema (SQLite), version 12
--
-- Third normal form: lookup tables for departments, resource types, booking
-- statuses and booking reasons; bookings reference users and resources by
-- foreign key. The database itself enforces the rules that must never be
-- broken, even by a bug in the Python code:
--   * a registered identity comes from the institutional directory, through a
--     role-specific foreign key (students -> institutional_students, staff ->
--     institutional_staff)
--   * the only roles stored are student and staff (version 9): admin access is
--     not stored at all - it comes from the ADMIN_EMAILS setting, for staff
--     accounts linked to their staff record (see permissions.py)
--   * times are HH:MM between 00:00 and 24:00 and the end is after the start
--   * dates are real YYYY-MM-DD dates
--   * a resource can never hold two active bookings that overlap (trigger)
--   * a booking type must suit the resource category (trigger)
--   * an event can never hold more confirmed attendees than its capacity (trigger)
--   * a device can only be checked out once at a time (partial unique index)
--   * room slots lie within 08:00-20:00 and never overlap; collection days
--     belong to devices only (CHECK and triggers)
--   * people and resources with booking history cannot be hard-deleted
--   * the audit log can only be appended to (triggers)
--   * version 12: a new guest is always a verified student or staff record; a
--     booking always records the role of the account it is for, and only a guest
--     holds a guest booking; a course is on students only; a cancelled event place
--     says when; a no-show is a foreign key to a real booking or event place, on
--     the account's own record; every record-keeping timestamp is UTC
--     'YYYY-MM-DDTHH:MM:SSZ' (booking dates and times stay local)
--
-- No stored copies of derivable values (versions 7 and 8): a person's no-show
-- count is counted from no_show_events, a device's due-back time is its end
-- time and its days late come from the actual return, an event attendee's name,
-- email and account come from the record, a staff record's department is a key
-- into departments, and every "role + ID" pair is GENERATED from role-specific
-- foreign keys (students -> institutional_students, staff -> institutional_staff),
-- so it can never point at nobody. See docs/DATABASE.md for the data dictionary.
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
    -- the department the student belongs to (version 12; staff records already had one)
    department_id   INTEGER REFERENCES departments(department_id) ON DELETE SET NULL,
    is_restricted   INTEGER NOT NULL DEFAULT 0 CHECK (is_restricted IN (0, 1)),
    restricted_by   TEXT CHECK (restricted_by IS NULL
                                OR restricted_by IN ('no_show_rule', 'admin')),
    restricted_until TEXT CHECK (restricted_until IS NULL
                                 OR date(restricted_until) IS restricted_until),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK ((is_restricted = 1) = (restricted_by IS NOT NULL)),
    CHECK (restricted_until IS NULL OR is_restricted = 1)
);

CREATE TABLE IF NOT EXISTS institutional_staff (
    staff_id        TEXT PRIMARY KEY CHECK (length(staff_id) BETWEEN 4 AND 20
                                            AND staff_id NOT GLOB '*[^0-9A-Z]*'),
    email           TEXT NOT NULL UNIQUE CHECK (email = lower(email) AND email LIKE '%_@_%._%'),
    full_name       TEXT NOT NULL CHECK (length(trim(full_name)) > 0),
    department_id   INTEGER REFERENCES departments(department_id) ON DELETE SET NULL,
    is_restricted   INTEGER NOT NULL DEFAULT 0 CHECK (is_restricted IN (0, 1)),
    restricted_by   TEXT CHECK (restricted_by IS NULL
                                OR restricted_by IN ('no_show_rule', 'admin')),
    restricted_until TEXT CHECK (restricted_until IS NULL
                                 OR date(restricted_until) IS restricted_until),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK ((is_restricted = 1) = (restricted_by IS NOT NULL)),
    CHECK (restricted_until IS NULL OR is_restricted = 1)
);

-- People who use the system. A row is either an account (is_guest = 0) or a
-- guest identity (is_guest = 1, no password) that holds a guest's bookings.
-- Both point at the same directory record, so a guest who registers becomes
-- an account in place and keeps their history ("linking").
-- Accounts created before version 4 have no directory link ("legacy"); the
-- CLI command `link-legacy-accounts` links those whose ID and email match.
CREATE TABLE IF NOT EXISTS users (
    user_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    -- the ID people know them by: the record's student number or staff ID, or for
    -- an account with no record (older accounts) its own local_id
    local_id        TEXT UNIQUE,
    university_id   TEXT NOT NULL UNIQUE
                    GENERATED ALWAYS AS (COALESCE(student_number, staff_id, local_id)) VIRTUAL,
    full_name       TEXT NOT NULL,
    email           TEXT NOT NULL UNIQUE,
    password_hash   TEXT NOT NULL DEFAULT '',     -- empty for guests (cannot log in)
    is_guest        INTEGER NOT NULL DEFAULT 0 CHECK (is_guest IN (0, 1)),
    role            TEXT NOT NULL DEFAULT 'student'
                    CHECK (role IN ('student', 'staff')),   -- admin access: ADMIN_EMAILS
    student_number  TEXT UNIQUE REFERENCES institutional_students(student_number)
                    ON DELETE RESTRICT ON UPDATE CASCADE,
    staff_id        TEXT UNIQUE REFERENCES institutional_staff(staff_id)
                    ON DELETE RESTRICT ON UPDATE CASCADE,
    institutional_id TEXT GENERATED ALWAYS AS (COALESCE(student_number, staff_id)) VIRTUAL,
    identity_verified_at TEXT,                     -- when the directory link was proven
    department_id   INTEGER REFERENCES departments(department_id) ON DELETE SET NULL,
    course          TEXT,
    session_version INTEGER NOT NULL DEFAULT 0,   -- bumped to log out every session
    password_changed_ms INTEGER NOT NULL DEFAULT 0,
    mfa_secret      TEXT,                          -- base32 TOTP secret
    mfa_enabled     INTEGER NOT NULL DEFAULT 0 CHECK (mfa_enabled IN (0, 1)),
    mfa_last_step   INTEGER NOT NULL DEFAULT -1,
    suspended_until TEXT,                          -- YYYY-MM-DD, set by an admin
    suspension_reason TEXT,
    no_show_exempt  INTEGER NOT NULL DEFAULT 0 CHECK (no_show_exempt IN (0, 1)),
    last_login_at   TEXT,
    anonymised_at   TEXT,                          -- personal data erased
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    -- the directory link must match the role (no polymorphic key)
    CHECK (student_number IS NULL OR role = 'student'),
    CHECK (staff_id IS NULL OR role = 'staff'),
    CHECK ((local_id IS NULL) = (student_number IS NOT NULL OR staff_id IS NOT NULL)),
    CHECK ((student_number IS NULL AND staff_id IS NULL) = (identity_verified_at IS NULL)),
    CHECK (is_guest = 0 OR password_hash = ''),
    -- version 12: a course belongs to students only; emails are stored in lower
    -- case (as on the directory records); a suspension is a real date and its
    -- reason only exists with one
    CHECK (course IS NULL OR role = 'student'),
    CHECK (email = lower(email)),
    CHECK (suspended_until IS NULL OR date(suspended_until) IS suspended_until),
    CHECK (suspension_reason IS NULL OR suspended_until IS NOT NULL)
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
    description     TEXT NOT NULL DEFAULT '',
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
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_series_user ON recurring_series(user_id);
CREATE INDEX IF NOT EXISTS idx_series_resource ON recurring_series(resource_id);

-- Status ids: 1 confirmed, 2 cancelled, 3 completed, 4 no_show,
-- 5 pending_approval, 6 checked_out, 7 returned (a device loan's "completed"),
-- 8 released, 9 rejected. Cancelled, released and rejected don't hold the resource.
-- A booking runs from booking_date start_time to end_date end_time (local time);
-- only device loans may end on a later day. An admin hold (hold_until) keeps an
-- uncollected device reserved, and so blocks other bookings, until that moment.
CREATE TABLE IF NOT EXISTS bookings (
    booking_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT UNIQUE,                   -- the submission that created it
    user_id         INTEGER NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
    resource_id     INTEGER NOT NULL REFERENCES resources(resource_id) ON DELETE RESTRICT,
    booking_type    TEXT NOT NULL DEFAULT 'standard'
                    CHECK (booking_type IN ('standard', 'staff_private', 'staff_event',
                                            'device_loan', 'computer_request', 'equipment_request')),
    -- the role of the person it is for, when it was made (version 12: always set,
    -- and a trigger checks it is that account's role)
    booker_role     TEXT NOT NULL CHECK (booker_role IN ('student', 'staff')),
    -- made without logging in (a verified guest); who it was is the user row,
    -- which stays the same if the guest registers later
    booked_as_guest INTEGER NOT NULL DEFAULT 0 CHECK (booked_as_guest IN (0, 1)),
    booking_date    TEXT NOT NULL CHECK (date(booking_date) IS booking_date),
    end_date        TEXT NOT NULL CHECK (date(end_date) IS end_date AND end_date >= booking_date),
    start_time      TEXT NOT NULL CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                         AND start_time < '24:00'),
    end_time        TEXT NOT NULL CHECK (end_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                         AND end_time <= '24:00'),
    status_id       INTEGER NOT NULL DEFAULT 1 REFERENCES booking_statuses(status_id),
    reason          TEXT NOT NULL REFERENCES booking_reasons(name),
    attendees       INTEGER NOT NULL DEFAULT 1 CHECK (attendees > 0),
    event_capacity  INTEGER CHECK (event_capacity IS NULL OR event_capacity > 0),
    -- device loans: collected at the start, due back at the end (end_date
    -- 9999-12-31 = an open-ended loan approved as an extension)
    actual_return_at TEXT,
    hold_until      TEXT,                          -- admin hold on an uncollected device
    collected_at    TEXT,                          -- device handed over
    released_at     TEXT,                          -- device freed without being collected
    release_reason  TEXT,
    cancel_source   TEXT CHECK (cancel_source IS NULL
                                OR cancel_source IN ('user', 'admin', 'closure', 'system')),
    sequence        INTEGER NOT NULL DEFAULT 0 CHECK (sequence >= 0),   -- calendar updates
    event_title     TEXT,
    event_description TEXT,
    request_note    TEXT CHECK (request_note IS NULL OR length(request_note) <= 1000),
    manage_token    TEXT UNIQUE,                   -- secret link for guests to manage a booking
    series_id       INTEGER REFERENCES recurring_series(series_id) ON DELETE SET NULL,
    checked_in_at   TEXT,                          -- when the person arrived
    reminder_sent_at TEXT,
    created_by      INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    -- both times are validated HH:MM above, so text order equals time order
    CHECK (end_date > booking_date OR end_time > start_time),
    -- rooms: the same day, or on into the next morning (overnight, under 24 h)
    CHECK (end_date = booking_date OR booking_type IN ('device_loan', 'computer_request')
           OR (julianday(end_date) - julianday(booking_date) = 1 AND end_time <= start_time)),
    CHECK ((booking_type = 'staff_event') = (event_capacity IS NOT NULL)),
    CHECK (booking_type NOT IN ('staff_private', 'staff_event') OR booker_role = 'staff'),
    CHECK (booking_type IN ('device_loan', 'computer_request') OR actual_return_at IS NULL),
    CHECK (status_id NOT IN (6, 7) OR booking_type IN ('device_loan', 'computer_request')),
    CHECK ((status_id = 7) = (actual_return_at IS NOT NULL)),
    -- pending / declined: computer requests, and requests beyond an allowance -
    -- an extra study-room appointment, or more devices at once (staff) - which
    -- always say why they are needed
    CHECK (status_id NOT IN (5, 9) OR booking_type IN ('computer_request', 'equipment_request')
           OR (booking_type IN ('standard', 'device_loan') AND request_note IS NOT NULL)),
    CHECK (request_note IS NULL
           OR booking_type IN ('standard', 'device_loan', 'computer_request', 'equipment_request')),
    CHECK (status_id != 8 OR booking_type IN ('device_loan', 'computer_request')),
    CHECK (hold_until IS NULL OR booking_type IN ('device_loan', 'computer_request'))
);

CREATE INDEX IF NOT EXISTS idx_bookings_resource_date ON bookings(resource_id, booking_date);
CREATE INDEX IF NOT EXISTS idx_bookings_user_date ON bookings(user_id, booking_date, status_id);
CREATE INDEX IF NOT EXISTS idx_bookings_status_date ON bookings(status_id, booking_date);
CREATE INDEX IF NOT EXISTS idx_bookings_date ON bookings(booking_date);
CREATE INDEX IF NOT EXISTS idx_bookings_series ON bookings(series_id);
CREATE INDEX IF NOT EXISTS idx_bookings_created_by ON bookings(created_by);
CREATE INDEX IF NOT EXISTS idx_bookings_hold ON bookings(hold_until)
    WHERE hold_until IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_bookings_end ON bookings(resource_id, end_date);
-- A device unit can be out with one person at a time
CREATE UNIQUE INDEX IF NOT EXISTS idx_bookings_one_checkout
    ON bookings(resource_id) WHERE status_id = 6;

-- Students who signed up to a staff event (a staff_event booking of a lab or classroom)
CREATE TABLE IF NOT EXISTS event_attendees (
    attendee_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id      INTEGER NOT NULL REFERENCES bookings(booking_id) ON DELETE CASCADE,
    -- who: their account is the users row with this student number. NULL once the
    -- person's account is erased (the place stays, anonymously)
    student_number  TEXT REFERENCES institutional_students(student_number)
                    ON DELETE RESTRICT ON UPDATE CASCADE,
    status          TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'cancelled')),
    outcome         TEXT CHECK (outcome IS NULL OR outcome IN ('attended', 'absent')),
    cancelled_at    TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (booking_id, student_number),
    -- version 12: a cancelled place says when; attendance is only recorded on a place
    -- that was kept
    CHECK ((status = 'cancelled') = (cancelled_at IS NOT NULL)),
    CHECK (outcome IS NULL OR status = 'confirmed')
);

-- One row per qualifying missed booking or event place: a person can be
-- penalised at most once for each (UNIQUE source). A person's no-show count
-- is the number of their rows not voided (corrected) or forgiven.
-- Version 12: what was missed is a real foreign key - booking_id for a booking,
-- attendee_id for an event place (exactly one) - so it can never point at
-- nothing; source_type / source_id are generated from them.
CREATE TABLE IF NOT EXISTS no_show_events (
    no_show_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    -- the university record it counts against (neither: an account without one)
    student_number  TEXT REFERENCES institutional_students(student_number) ON UPDATE CASCADE,
    staff_id        TEXT REFERENCES institutional_staff(staff_id) ON UPDATE CASCADE,
    role            TEXT GENERATED ALWAYS AS (CASE WHEN student_number IS NOT NULL THEN 'student'
                                                   WHEN staff_id IS NOT NULL THEN 'staff' END)
                    VIRTUAL,
    institutional_id TEXT GENERATED ALWAYS AS (COALESCE(student_number, staff_id)) VIRTUAL,
    booking_id      INTEGER UNIQUE REFERENCES bookings(booking_id) ON DELETE RESTRICT,
    attendee_id     INTEGER UNIQUE REFERENCES event_attendees(attendee_id) ON DELETE RESTRICT,
    source_type     TEXT GENERATED ALWAYS AS (CASE WHEN booking_id IS NOT NULL THEN 'booking'
                                                   ELSE 'attendee' END) VIRTUAL,
    source_id       INTEGER GENERATED ALWAYS AS (COALESCE(booking_id, attendee_id)) VIRTUAL,
    reason          TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    voided_at       TEXT,
    forgiven_at     TEXT,
    CHECK (student_number IS NULL OR staff_id IS NULL),
    CHECK ((booking_id IS NULL) != (attendee_id IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_no_show_student ON no_show_events(student_number)
    WHERE student_number IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_no_show_staff ON no_show_events(staff_id)
    WHERE staff_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_no_show_user ON no_show_events(user_id);
CREATE INDEX IF NOT EXISTS idx_attendees_booking ON event_attendees(booking_id, status);
CREATE INDEX IF NOT EXISTS idx_attendees_student ON event_attendees(student_number);

-- Appeals against recorded no-shows, reviewed by an admin
CREATE TABLE IF NOT EXISTS no_show_appeals (
    appeal_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    -- exactly one: the record of the student or member of staff appealing
    student_number  TEXT REFERENCES institutional_students(student_number) ON UPDATE CASCADE,
    staff_id        TEXT REFERENCES institutional_staff(staff_id) ON UPDATE CASCADE,
    applicant_role  TEXT GENERATED ALWAYS AS (CASE WHEN student_number IS NOT NULL
                                                   THEN 'student' ELSE 'staff' END) VIRTUAL,
    institutional_id TEXT GENERATED ALWAYS AS (COALESCE(student_number, staff_id)) VIRTUAL,
    reason          TEXT NOT NULL CHECK (length(trim(reason)) BETWEEN 10 AND 2000),
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'rejected')),
    admin_notes     TEXT,
    reviewed_by     INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    reviewed_at     TEXT,
    CHECK ((student_number IS NULL) != (staff_id IS NULL)),
    CHECK ((status = 'pending') = (reviewed_at IS NULL)),
    CHECK (status = 'pending' OR reviewed_by IS NOT NULL OR reviewed_at IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_appeals_one_pending
    ON no_show_appeals(applicant_role, institutional_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_appeals_status ON no_show_appeals(status, created_at);
CREATE INDEX IF NOT EXISTS idx_appeals_student ON no_show_appeals(student_number)
    WHERE student_number IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_appeals_staff ON no_show_appeals(staff_id)
    WHERE staff_id IS NOT NULL;

-- Weekly opening hours for the whole campus (0 = Monday ... 6 = Sunday). They
-- apply to resources booked by opening hours (specialist equipment, support
-- sessions); rooms use their slots and devices the desk hours (09:00-16:00).
-- A new database starts with every day closed: an admin sets them.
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

-- Availability slots (version 7): the weekly times a lab, classroom or study
-- room can be booked, set by an admin. A booking covers one slot or several
-- back-to-back slots. A room with no slots can't be booked (version 10: nothing
-- is available until an admin sets it), and slots lie within 08:00-20:00.
CREATE TABLE IF NOT EXISTS resource_slots (
    slot_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    resource_id     INTEGER NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
    day_of_week     INTEGER NOT NULL CHECK (day_of_week BETWEEN 0 AND 6),
    start_time      TEXT NOT NULL CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                         AND start_time < '24:00'),
    end_time        TEXT NOT NULL CHECK (end_time GLOB '[0-2][0-9]:[0-5][0-9]'
                                         AND end_time <= '24:00'),
    CHECK (end_time > start_time),
    -- study rooms, labs and classrooms are available between 08:00 and 20:00 only
    CHECK (start_time >= '08:00' AND end_time <= '20:00'),
    UNIQUE (resource_id, day_of_week, start_time)
);

CREATE TRIGGER IF NOT EXISTS trg_slots_no_overlap
BEFORE INSERT ON resource_slots
BEGIN
    SELECT RAISE(ABORT, 'slot_overlap')
    WHERE EXISTS (SELECT 1 FROM resource_slots s
                  WHERE s.resource_id = NEW.resource_id AND s.day_of_week = NEW.day_of_week
                    AND s.start_time < NEW.end_time AND s.end_time > NEW.start_time);
END;

CREATE TRIGGER IF NOT EXISTS trg_slots_no_overlap_update
BEFORE UPDATE ON resource_slots
BEGIN
    SELECT RAISE(ABORT, 'slot_overlap')
    WHERE EXISTS (SELECT 1 FROM resource_slots s
                  WHERE s.resource_id = NEW.resource_id AND s.day_of_week = NEW.day_of_week
                    AND s.slot_id != NEW.slot_id
                    AND s.start_time < NEW.end_time AND s.end_time > NEW.start_time);
END;

-- The weekdays each device can be collected and returned on (version 11), set by
-- an admin; on those days any time in the desk hours (09:00-16:00) will do. A
-- device with no days can't be booked (a new device starts with none).
CREATE TABLE IF NOT EXISTS device_days (
    resource_id     INTEGER NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
    day_of_week     INTEGER NOT NULL CHECK (day_of_week BETWEEN 0 AND 6),
    PRIMARY KEY (resource_id, day_of_week)
);

CREATE TRIGGER IF NOT EXISTS trg_device_days_devices_only
BEFORE INSERT ON device_days
BEGIN
    SELECT RAISE(ABORT, 'device_days_not_a_device')
    WHERE (SELECT category FROM resources WHERE resource_id = NEW.resource_id)
          IS NOT 'physical_device';
END;

CREATE TRIGGER IF NOT EXISTS trg_slots_rooms_only
BEFORE INSERT ON resource_slots
BEGIN
    SELECT RAISE(ABORT, 'slots_not_a_room')
    WHERE (SELECT category FROM resources WHERE resource_id = NEW.resource_id)
          NOT IN ('study_room', 'lab_classroom');
END;

-- Requests to keep a device longer than the booked loan (version 7). Either a
-- new return time, or open-ended with what will end the loan. One pending
-- request per loan; an admin approves or declines it.
CREATE TABLE IF NOT EXISTS loan_extensions (
    extension_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id      INTEGER NOT NULL REFERENCES bookings(booking_id) ON DELETE CASCADE,
    requested_by    INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('until', 'open_ended')),
    requested_until TEXT CHECK (requested_until IS NULL
                                OR requested_until GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]T[0-2][0-9]:[0-5][0-9]'),
    end_condition   TEXT CHECK (end_condition IS NULL OR length(trim(end_condition)) BETWEEN 5 AND 500),
    reason          TEXT NOT NULL CHECK (length(trim(reason)) BETWEEN 10 AND 1000),
    previous_until  TEXT NOT NULL                  -- the due-back time when it was asked for
                    CHECK (previous_until GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]T[0-2][0-9]:[0-5][0-9]'),
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'rejected', 'withdrawn')),
    admin_notes     TEXT,
    reviewed_by     INTEGER REFERENCES users(user_id) ON DELETE SET NULL,
    reviewed_at     TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK ((kind = 'until') = (requested_until IS NOT NULL)),
    CHECK ((kind = 'open_ended') = (end_condition IS NOT NULL)),
    CHECK ((status IN ('pending', 'withdrawn')) = (reviewed_at IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_extensions_one_pending
    ON loan_extensions(booking_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_extensions_status ON loan_extensions(status, created_at);
CREATE INDEX IF NOT EXISTS idx_extensions_booking ON loan_extensions(booking_id);
CREATE INDEX IF NOT EXISTS idx_extensions_requester ON loan_extensions(requested_by);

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
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK ((start_time IS NULL AND end_time IS NULL)
           OR (start_time IS NOT NULL AND end_time IS NOT NULL AND end_time > start_time))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_closures_unique
    ON closures(closure_date, IFNULL(resource_id, 0), IFNULL(start_time, ''));
CREATE INDEX IF NOT EXISTS idx_closures_date ON closures(closure_date);
CREATE INDEX IF NOT EXISTS idx_closures_resource ON closures(resource_id);

CREATE TABLE IF NOT EXISTS settings (
    key             TEXT PRIMARY KEY,
    value           TEXT NOT NULL
);

-- Append-only audit log for every change. actor_id is deliberately not a
-- foreign key: the record of who did something outlives their account.
-- metadata never holds passwords, codes, tokens or contact details.
-- actor_role is the actor's role at the time: 'admin' if they had admin access.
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
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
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
    html_body       TEXT,
    encrypted       INTEGER NOT NULL DEFAULT 0 CHECK (encrypted IN (0, 1)),
    -- 'pending' = queued; 'processing' while a worker sends it; 'retry_pending'
    -- after a failure that will be retried; 'failed' when retries are used up.
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'processing', 'sent', 'failed', 'retry_pending')),
    dedup_key       TEXT UNIQUE,                   -- one logical notification, one row
    booking_id      INTEGER,                       -- no FK: the log outlives the booking
    appeal_id       INTEGER,
    attempts        INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error      TEXT,
    provider_message_id TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    attempted_at    TEXT,
    sent_at         TEXT,
    CHECK ((status = 'sent') = (sent_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_notification_logs_pending ON notification_logs(status, log_id);
CREATE INDEX IF NOT EXISTS idx_notification_logs_recipient ON notification_logs(recipient_email);

CREATE TABLE IF NOT EXISTS password_reset_tokens (
    token_hash      TEXT PRIMARY KEY NOT NULL,
    user_id         INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    email           TEXT NOT NULL,
    browser_hash    TEXT NOT NULL,
    expires_ms      INTEGER NOT NULL,
    mail_id         INTEGER NOT NULL UNIQUE REFERENCES notification_logs(log_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_password_reset_user ON password_reset_tokens(user_id);
CREATE INDEX IF NOT EXISTS idx_password_reset_expiry ON password_reset_tokens(expires_ms);

CREATE TRIGGER IF NOT EXISTS revoke_password_resets
AFTER UPDATE OF password_changed_ms, email ON users
WHEN NEW.password_changed_ms != OLD.password_changed_ms OR NEW.email != OLD.email
BEGIN
    DELETE FROM password_reset_tokens WHERE user_id = NEW.user_id;
END;

CREATE TRIGGER IF NOT EXISTS scrub_password_reset_email
AFTER DELETE ON password_reset_tokens
BEGIN
    UPDATE notification_logs SET body = '', html_body = NULL,
        status = CASE WHEN status = 'sent' THEN status ELSE 'failed' END,
        last_error = CASE WHEN status IN ('pending', 'processing', 'retry_pending')
                          THEN 'Password reset expired or was revoked' ELSE last_error END
    WHERE log_id = OLD.mail_id;
END;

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
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (end_time > start_time)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_waitlist_unique_waiting
    ON waitlist(user_id, resource_id, booking_date, start_time) WHERE status = 'waiting';
CREATE INDEX IF NOT EXISTS idx_waitlist_slot ON waitlist(resource_id, booking_date, status);
CREATE INDEX IF NOT EXISTS idx_waitlist_user ON waitlist(user_id);
CREATE INDEX IF NOT EXISTS idx_waitlist_booking ON waitlist(booking_id);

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

-- One-time email codes for registration, guest booking and sign-in. ip_address limits how many
-- codes one client can trigger across many addresses.
CREATE TABLE IF NOT EXISTS verification_codes (
    code_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    email           TEXT NOT NULL,
    purpose         TEXT NOT NULL CHECK (purpose IN ('register', 'guest', 'reset', 'login')),
    code_hash       TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    used_at         TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    payload         TEXT,                          -- pending registration / booking (JSON)
    ip_address      TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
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
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Scheduled checks: one row per run. A run that hasn't finished holds the
-- lock, so two processes (or an admin and the timer) never run them at once.
CREATE TABLE IF NOT EXISTS scheduler_runs (
    run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger         TEXT NOT NULL CHECK (trigger IN ('request', 'cli', 'admin', 'test')),
    actor_id        INTEGER,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    status          TEXT NOT NULL DEFAULT 'running'
                    CHECK (status IN ('running', 'ok', 'failed', 'skipped')),
    summary         TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(summary))
);
CREATE INDEX IF NOT EXISTS idx_scheduler_runs_started ON scheduler_runs(started_at);

-- Rows an upgrade could not carry into the new schema are kept here (as JSON)
-- for an admin to review, never silently dropped.
CREATE TABLE IF NOT EXISTS migration_quarantine (
    quarantine_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    from_version    INTEGER NOT NULL,
    table_name      TEXT NOT NULL,
    row_data        TEXT NOT NULL CHECK (json_valid(row_data)),
    reason          TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- ------------------------------------------------------------------ views
-- A directory record as the application reads it: the no-show count is
-- counted from no_show_events (never stored), and a staff record's department
-- name comes from departments. institutional_id / extra give both roles the
-- same shape.
CREATE VIEW IF NOT EXISTS student_records AS
SELECT s.*, s.student_number AS institutional_id, s.course AS extra,
       COALESCE(d.name, '') AS department,
       (SELECT COUNT(*) FROM no_show_events e
        WHERE e.student_number = s.student_number
          AND e.voided_at IS NULL AND e.forgiven_at IS NULL) AS no_show_count
FROM institutional_students s LEFT JOIN departments d ON d.department_id = s.department_id;

CREATE VIEW IF NOT EXISTS staff_records AS
SELECT f.*, f.staff_id AS institutional_id, COALESCE(d.name, '') AS department,
       COALESCE(d.name, '') AS extra,
       (SELECT COUNT(*) FROM no_show_events e
        WHERE e.staff_id = f.staff_id
          AND e.voided_at IS NULL AND e.forgiven_at IS NULL) AS no_show_count
FROM institutional_staff f LEFT JOIN departments d ON d.department_id = f.department_id;

-- ------------------------------------------------------------------ triggers
-- A resource may never hold two blocking (not cancelled / released / rejected)
-- bookings that overlap. Intervals are half-open, [start, end), on local
-- 'YYYY-MM-DDTHH:MM' text (which sorts in time order); an admin hold extends
-- a booking's end to hold_until.
CREATE TRIGGER IF NOT EXISTS trg_bookings_no_overlap_insert
BEFORE INSERT ON bookings
WHEN NEW.status_id NOT IN (2, 8, 9)
BEGIN
    SELECT RAISE(ABORT, 'booking_overlap')
    WHERE EXISTS (SELECT 1 FROM bookings b
                  WHERE b.resource_id = NEW.resource_id
                    AND b.booking_date <= NEW.end_date
                    AND MAX(b.end_date, IFNULL(substr(b.hold_until, 1, 10), ''))
                        >= NEW.booking_date
                    AND b.status_id NOT IN (2, 8, 9)
                    AND b.booking_date || 'T' || b.start_time < NEW.end_date || 'T' || NEW.end_time
                    AND MAX(b.end_date || 'T' || b.end_time, IFNULL(b.hold_until, ''))
                        > NEW.booking_date || 'T' || NEW.start_time);
END;

CREATE TRIGGER IF NOT EXISTS trg_bookings_no_overlap_update
BEFORE UPDATE OF resource_id, booking_date, end_date, start_time, end_time, status_id,
                 hold_until ON bookings
WHEN NEW.status_id NOT IN (2, 8, 9)
BEGIN
    SELECT RAISE(ABORT, 'booking_overlap')
    WHERE EXISTS (SELECT 1 FROM bookings b
                  WHERE b.resource_id = NEW.resource_id
                    AND b.booking_id != NEW.booking_id
                    AND b.booking_date <= MAX(NEW.end_date,
                                              IFNULL(substr(NEW.hold_until, 1, 10), ''))
                    AND MAX(b.end_date, IFNULL(substr(b.hold_until, 1, 10), ''))
                        >= NEW.booking_date
                    AND b.status_id NOT IN (2, 8, 9)
                    AND b.booking_date || 'T' || b.start_time
                        < MAX(NEW.end_date || 'T' || NEW.end_time, IFNULL(NEW.hold_until, ''))
                    AND MAX(b.end_date || 'T' || b.end_time, IFNULL(b.hold_until, ''))
                        > NEW.booking_date || 'T' || NEW.start_time);
END;

-- The booking type must suit the resource: standard -> rooms, labs and support;
-- equipment_request -> in-place specialist equipment;
-- staff_private / staff_event -> labs and classrooms; device_loan -> devices
-- other than computers; computer_request -> computers. Event capacity <= room.
CREATE TRIGGER IF NOT EXISTS trg_bookings_type_insert
BEFORE INSERT ON bookings
BEGIN
    SELECT RAISE(ABORT, 'booking_type_category')
    WHERE NOT EXISTS (
        SELECT 1 FROM resources r WHERE r.resource_id = NEW.resource_id AND (
            (NEW.booking_type = 'standard'
                AND r.category IN ('study_room', 'lab_classroom', 'support_session'))
            OR (NEW.booking_type = 'equipment_request' AND r.category = 'specialist_equipment')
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
                AND r.category IN ('study_room', 'lab_classroom', 'support_session'))
            OR (NEW.booking_type = 'equipment_request' AND r.category = 'specialist_equipment')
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

-- Attendees: only on staff events, never more confirmed than the event's
-- capacity (the student number is a foreign key into the directory).
CREATE TRIGGER IF NOT EXISTS trg_attendees_insert
BEFORE INSERT ON event_attendees
BEGIN
    SELECT RAISE(ABORT, 'attendee_not_event')
    WHERE NOT EXISTS (SELECT 1 FROM bookings b JOIN resources r ON r.resource_id = b.resource_id
                      WHERE b.booking_id = NEW.booking_id AND b.booking_type = 'staff_event'
                        AND r.category = 'lab_classroom');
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

-- Version 12. A guest is always a verified student or staff record: a new guest
-- row (or an account turned into one) must be linked. Older guest rows from
-- before identities were verified (version 3 and earlier) are kept as they are.
CREATE TRIGGER IF NOT EXISTS trg_users_guest_linked_insert
BEFORE INSERT ON users
WHEN NEW.is_guest = 1 AND NEW.student_number IS NULL AND NEW.staff_id IS NULL
BEGIN
    SELECT RAISE(ABORT, 'guest_without_record');
END;

CREATE TRIGGER IF NOT EXISTS trg_users_guest_linked_update
BEFORE UPDATE OF is_guest, student_number, staff_id ON users
WHEN NEW.is_guest = 1 AND NEW.student_number IS NULL AND NEW.staff_id IS NULL
     AND (OLD.is_guest = 0 OR OLD.student_number IS NOT NULL OR OLD.staff_id IS NOT NULL)
BEGIN
    SELECT RAISE(ABORT, 'guest_without_record');
END;

-- Version 12. A booking records the role of the account it is for, and only a
-- guest identity can hold a booking made as a guest. Checked when the booking is
-- made or moved to another person: the role stays as it was if the person later
-- moves to another record (history), and a guest who registers keeps the flag.
CREATE TRIGGER IF NOT EXISTS trg_bookings_person_insert
BEFORE INSERT ON bookings
BEGIN
    SELECT RAISE(ABORT, 'booker_role_mismatch')
    WHERE NEW.booker_role IS NOT (SELECT role FROM users WHERE user_id = NEW.user_id);
    SELECT RAISE(ABORT, 'guest_booking_by_account')
    WHERE NEW.booked_as_guest = 1
      AND (SELECT is_guest FROM users WHERE user_id = NEW.user_id) IS NOT 1;
END;

CREATE TRIGGER IF NOT EXISTS trg_bookings_person_update
BEFORE UPDATE OF user_id ON bookings
WHEN NEW.user_id IS NOT OLD.user_id
BEGIN
    SELECT RAISE(ABORT, 'booker_role_mismatch')
    WHERE NEW.booker_role IS NOT (SELECT role FROM users WHERE user_id = NEW.user_id);
END;

-- Version 12. A no-show recorded against an account and a university record
-- names the account's own record (the account may move to another record later;
-- its earlier no-shows stay with the record they were counted against).
CREATE TRIGGER IF NOT EXISTS trg_no_show_person_insert
BEFORE INSERT ON no_show_events
WHEN NEW.user_id IS NOT NULL AND (NEW.student_number IS NOT NULL OR NEW.staff_id IS NOT NULL)
BEGIN
    SELECT RAISE(ABORT, 'no_show_wrong_record')
    WHERE NOT EXISTS (SELECT 1 FROM users u WHERE u.user_id = NEW.user_id
                        AND u.student_number IS NEW.student_number
                        AND u.staff_id IS NEW.staff_id);
END;
