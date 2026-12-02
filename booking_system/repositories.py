"""Data-access layer: one repository class per table group.

Repositories contain SQL only - no business rules - and never commit. A
single statement commits on its own (autocommit); services group several
statements with ``db.transaction`` so they succeed or fail together.
Every query uses ``?`` placeholders, so user input is never run as SQL.
"""

import json
import secrets
from typing import ClassVar

from .context import current_request_id
from .db import Status
from .permissions import is_admin
from .security import epoch_ms

NON_BLOCKING = Status.NON_BLOCKING_SQL      # "(2, 8)": cancelled and released

BOOKING_SELECT = """
    SELECT b.booking_id, b.user_id, b.resource_id, b.booking_date, b.end_date, b.start_time,
           b.end_time, b.status_id, s.name AS status, s.code AS status_code, b.reason,
           b.attendees, b.created_at, b.updated_at, b.manage_token, b.series_id,
           b.checked_in_at, b.reminder_sent_at, b.created_by, b.booking_type, b.booker_role,
           b.idempotency_key, b.booked_as_guest, b.request_note,
           b.event_capacity, b.actual_return_at,
           -- derived, never stored: a device is due back when its booking ends
           -- (NULL for an open-ended loan), and is late by whole 24-hour periods
           CASE WHEN b.booking_type IN ('device_loan', 'computer_request')
                     AND b.end_date != '9999-12-31' THEN CASE WHEN b.end_time = '24:00'
               THEN date(b.end_date, '+1 day') || 'T00:00'
               ELSE b.end_date || 'T' || b.end_time END END AS expected_return_at,
           CASE WHEN b.actual_return_at IS NOT NULL AND b.end_date != '9999-12-31'
                THEN MAX(0, COALESCE(CAST((julianday(b.actual_return_at)
                                  - julianday(b.end_date || 'T' || b.end_time)) AS INTEGER), 0))
                ELSE 0 END AS days_late,
           (b.booking_type IN ('device_loan', 'computer_request')
            AND b.end_date = '9999-12-31') AS open_ended,
           b.hold_until, b.collected_at, b.released_at, b.release_reason, b.cancel_source,
           b.sequence, b.event_title, b.event_description,
           u.university_id, u.full_name, u.email, u.course, u.is_guest, u.role AS user_role,
           u.student_number, u.staff_id,
           u.department_id AS user_department_id, ud.name AS user_department,
           r.name AS resource_name, r.location, r.capacity, r.department_id AS resource_department_id,
           r.category, r.sub_type, r.device_number,
           t.name AS resource_type, t.type_id
    FROM bookings b
    JOIN users u ON u.user_id = b.user_id
    LEFT JOIN departments ud ON ud.department_id = u.department_id
    JOIN resources r ON r.resource_id = b.resource_id
    JOIN resource_types t ON t.type_id = r.type_id
    JOIN booking_statuses s ON s.status_id = b.status_id
"""

# Only these orderings can be requested (never interpolate user input into SQL)
BOOKING_ORDERS = {
    "newest": "b.booking_date DESC, b.start_time DESC",
    "oldest": "b.booking_date, b.start_time",
    "made": "b.created_at DESC, b.booking_id DESC",
}


class DepartmentRepository:
    def __init__(self, conn):
        self.conn = conn

    def list(self):
        return self.conn.execute(
            "SELECT department_id, name FROM departments ORDER BY name").fetchall()

    def ids(self):
        return {r["department_id"] for r in self.list()}

    def get_or_create(self, name):
        row = self.conn.execute(
            "SELECT department_id FROM departments WHERE name = ?", (name,)).fetchone()
        if row:
            return row["department_id"]
        return self.conn.execute("INSERT INTO departments (name) VALUES (?)", (name,)).lastrowid


class UserRepository:
    def __init__(self, conn):
        self.conn = conn

    _SELECT = """
        SELECT u.*, d.name AS department
        FROM users u LEFT JOIN departments d ON d.department_id = u.department_id
    """

    def create(self, university_id, full_name, email, password_hash,
               role="student", department_id=None, course=None, is_guest=False,
               student_number=None, staff_id=None, verified_at=None):
        """``university_id`` is stored only for an account without a university
        record (an older account); a linked account's ID is its record's."""
        linked = bool(student_number or staff_id)
        return self.conn.execute(
            "INSERT INTO users (local_id, full_name, email, password_hash, role,"
            " department_id, course, is_guest, student_number, staff_id, identity_verified_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (None if linked else university_id, full_name, email, password_hash, role,
             department_id, course if role == "student" else None, int(is_guest),
             student_number, staff_id,
             verified_at if linked else None),
        ).lastrowid

    def get_by_identity(self, role, institutional_id):
        """The account or guest record linked to a directory identity (or None)."""
        column = {"student": "student_number", "staff": "staff_id"}[role]
        return self.conn.execute(self._SELECT + f" WHERE u.{column} = ?",
                                 (institutional_id,)).fetchone()

    def follow_directory(self, role, institutional_id, email, full_name):
        """The account linked to a record takes the record's corrected email and
        name (it signs in with that email). False if another account already
        uses the email - left for an admin to sort out."""
        column = {"student": "student_number", "staff": "staff_id"}[role]
        if self.conn.execute(f"SELECT 1 FROM users WHERE email = ? AND ({column} IS NULL"
                             f" OR {column} != ?)", (email, institutional_id)).fetchone():
            return False
        self.conn.execute(f"UPDATE users SET email = ?, full_name = ? WHERE {column} = ?",
                          (email, full_name, institutional_id))
        return True

    def link_identity(self, user_id, role, institutional_id, at):
        """Attach a verified directory identity to an existing (legacy) record."""
        column = {"student": "student_number", "staff": "staff_id"}[role]
        self.conn.execute(f"UPDATE users SET {column} = ?, local_id = NULL,"
                          " identity_verified_at = ? WHERE user_id = ?",
                          (institutional_id, at, user_id))

    def legacy_accounts(self):
        """Student/staff records created before identities came from the directory."""
        return self.conn.execute(
            self._SELECT + " WHERE u.student_number IS NULL AND u.staff_id IS NULL"
            " AND u.anonymised_at IS NULL AND u.is_guest = 0 ORDER BY u.user_id").fetchall()

    def rehash_password(self, user_id, password_hash, expected_hash=None):
        """Upgrade a stored hash after a successful login (does not log anyone out)."""
        return self.conn.execute("UPDATE users SET password_hash = ? WHERE user_id = ?"
                                 " AND password_hash = COALESCE(?, password_hash)",
                                 (password_hash, user_id, expected_hash)).rowcount == 1

    def get(self, user_id):
        return self.conn.execute(self._SELECT + " WHERE u.user_id = ?", (user_id,)).fetchone()

    def get_by_email(self, email):
        return self.conn.execute(self._SELECT + " WHERE u.email = ?", (email,)).fetchone()

    def get_by_university_id(self, university_id):
        return self.conn.execute(self._SELECT + " WHERE u.university_id = ?",
                                 (university_id,)).fetchone()

    def upgrade_guest(self, user_id, full_name, password_hash, department_id, course):
        """Turn a guest record into a full account, keeping its bookings."""
        self.conn.execute(
            "UPDATE users SET full_name = ?, password_hash = ?, department_id = ?,"
            " course = CASE WHEN role = 'student' THEN ? END, is_guest = 0 WHERE user_id = ?",
            (full_name, password_hash, department_id, course, user_id))

    def search(self, text="", role=None, limit=200, admin_emails=()):
        """role 'admin' means the accounts ADMIN_EMAILS gives admin access to
        (pass the list); 'student' and 'staff' are the stored roles."""
        like = f"%{(text or '').strip()}%"
        sql = self._SELECT + """
            WHERE (u.full_name LIKE ? OR u.email LIKE ? OR u.university_id LIKE ?)
              AND u.anonymised_at IS NULL"""
        params = [like, like, like]
        if role == "admin":
            sql += " AND " + self._ADMIN_WHERE
            params.append(json.dumps(sorted(admin_emails)))
        elif role:
            sql += " AND u.role = ?"
            params.append(role)
        sql += " ORDER BY u.full_name LIMIT ?"
        params.append(limit)
        return self.conn.execute(sql, params).fetchall()

    def update_profile(self, user_id, full_name, department_id, course):
        # a course is kept for students only (the database refuses it on staff)
        self.conn.execute(
            "UPDATE users SET full_name = ?, department_id = ?,"
            " course = CASE WHEN role = 'student' THEN ? END WHERE user_id = ?",
            (full_name, department_id, course, user_id))

    def update_identity(self, user_id, full_name, email, university_id, department_id, course):
        """Admin-only, for an account without a university record: also changes
        its email and its own ID."""
        self.conn.execute(
            "UPDATE users SET full_name = ?, email = ?, local_id = ?, department_id = ?,"
            " course = CASE WHEN role = 'student' THEN ? END"
            " WHERE user_id = ? AND student_number IS NULL AND staff_id IS NULL",
            (full_name, email, university_id, department_id, course, user_id))

    def set_password_hash(self, user_id, password_hash, expected_version=None):
        """Changing the password also ends every other session."""
        return self.conn.execute(
            "UPDATE users SET password_hash = ?, session_version = session_version + 1,"
            " password_changed_ms = MAX(password_changed_ms + 1, ?),"
            " mfa_secret = CASE WHEN mfa_enabled THEN mfa_secret END"
            " WHERE user_id = ? AND session_version = COALESCE(?, session_version)",
            (password_hash, epoch_ms(), user_id, expected_version)).rowcount == 1

    def bump_session_version(self, user_id):
        self.conn.execute("UPDATE users SET session_version = session_version + 1"
                          " WHERE user_id = ?", (user_id,))

    def set_role(self, user_id, role):
        """A course belongs to students: it goes when the account becomes staff."""
        self.conn.execute("UPDATE users SET role = ?, session_version = session_version + 1,"
                          " course = CASE WHEN ? = 'student' THEN course END"
                          " WHERE user_id = ?", (role, role, user_id))

    def set_mfa(self, user_id, secret, enabled, expected_version=None):
        return self.conn.execute(
            "UPDATE users SET mfa_secret = ?, mfa_enabled = ?,"
            " mfa_last_step = -1, session_version = session_version + 1"
            " WHERE user_id = ? AND session_version = COALESCE(?, session_version)",
            (secret, int(enabled), user_id, expected_version)).rowcount == 1

    def confirm_mfa(self, user_id, secret, version, step):
        return self.conn.execute(
            "UPDATE users SET mfa_enabled = 1, mfa_last_step = ?,"
            " session_version = session_version + 1 WHERE user_id = ? AND session_version = ?"
            " AND mfa_secret = ? AND mfa_enabled = 0",
            (step, user_id, version, secret)).rowcount == 1

    def consume_mfa_step(self, user_id, version, step):
        return self.conn.execute("UPDATE users SET mfa_last_step = ? WHERE user_id = ?"
                                 " AND session_version = ? AND mfa_enabled = 1"
                                 " AND mfa_last_step < ?",
                                 (step, user_id, version, step)).rowcount == 1

    def set_pending_mfa_secret(self, user_id, secret, version):
        self.conn.execute("UPDATE users SET mfa_secret = ? WHERE user_id = ?"
                          " AND session_version = ? AND mfa_enabled = 0",
                          (secret, user_id, version))

    def set_suspension(self, user_id, until, reason):
        self.conn.execute("UPDATE users SET suspended_until = ?, suspension_reason = ?"
                          " WHERE user_id = ?", (until, reason, user_id))

    def set_no_show_exempt(self, user_id, exempt):
        self.conn.execute("UPDATE users SET no_show_exempt = ? WHERE user_id = ?",
                          (int(exempt), user_id))

    def record_login(self, user_id, at):
        self.conn.execute("UPDATE users SET last_login_at = ? WHERE user_id = ?", (at, user_id))

    def anonymise(self, user_id, at):
        """Erase personal data but keep the (now anonymous) booking history,
        so statistics don't change when someone leaves."""
        self.conn.execute(
            "UPDATE users SET full_name = 'Deleted user', email = 'deleted-' || user_id ||"
            " '@invalid', local_id = 'ANON' || user_id, password_hash = '', course = NULL,"
            " mfa_secret = NULL, mfa_enabled = 0, is_guest = 0, anonymised_at = ?,"
            " student_number = NULL, staff_id = NULL, identity_verified_at = NULL,"
            " session_version = session_version + 1 WHERE user_id = ?", (at, user_id))
        # free text the person wrote on their bookings may identify them
        self.conn.execute("UPDATE bookings SET request_note = CASE WHEN request_note IS NULL"
                          " THEN NULL ELSE '(removed on account erasure)' END WHERE user_id = ?",
                          (user_id,))
        self.conn.execute("UPDATE loan_extensions SET reason = '(removed on account erasure)',"
                          " end_condition = CASE WHEN end_condition IS NULL THEN NULL"
                          " ELSE '(removed)' END WHERE booking_id IN"
                          " (SELECT booking_id FROM bookings WHERE user_id = ?)", (user_id,))
        self.conn.execute("DELETE FROM notifications WHERE user_id = ?", (user_id,))
        self.conn.execute("UPDATE waitlist SET status = 'left' WHERE user_id = ?"
                          " AND status = 'waiting'", (user_id,))

    def delete(self, user_id):
        """Hard delete. The database refuses this if the person has bookings."""
        self.conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))

    def booking_count(self, user_id):
        return self.conn.execute("SELECT COUNT(*) FROM bookings WHERE user_id = ?",
                                 (user_id,)).fetchone()[0]

    # Accounts with admin access (permissions.is_admin, in SQL): a staff account
    # linked to its staff record, not a guest or erased, whose email is in the
    # ADMIN_EMAILS list passed as a JSON array.
    _ADMIN_WHERE = ("u.role = 'staff' AND u.staff_id IS NOT NULL AND u.is_guest = 0"
                    " AND u.anonymised_at IS NULL"
                    " AND lower(u.email) IN (SELECT value FROM json_each(?))")

    def admin_ids(self, emails):
        return [r[0] for r in self.conn.execute(
            "SELECT u.user_id FROM users u WHERE " + self._ADMIN_WHERE + " ORDER BY u.user_id",
            (json.dumps(sorted(emails)),))]

    def count_admins(self, emails):
        return len(self.admin_ids(emails))

    def inactive_since(self, cutoff_date, keep_emails=()):
        """People with no booking on or after cutoff and not created after it:
        candidates for the data-retention job. Anyone listed in ADMIN_EMAILS
        (keep_emails) is kept."""
        return self.conn.execute(
            """SELECT u.user_id FROM users u
               WHERE u.anonymised_at IS NULL
                 AND lower(u.email) NOT IN (SELECT value FROM json_each(?))
                 AND date(u.created_at) < ?
                 AND (u.last_login_at IS NULL OR date(u.last_login_at) < ?)
                 AND NOT EXISTS (SELECT 1 FROM bookings b WHERE b.user_id = u.user_id
                                 AND b.booking_date >= ?)""",
            (json.dumps(sorted(keep_emails)), cutoff_date, cutoff_date, cutoff_date)).fetchall()


class ResourceRepository:
    def __init__(self, conn):
        self.conn = conn

    _SELECT = """
        SELECT r.*, t.name AS resource_type, d.name AS department
        FROM resources r
        JOIN resource_types t ON t.type_id = r.type_id
        LEFT JOIN departments d ON d.department_id = r.department_id
    """

    def types(self):
        return self.conn.execute("SELECT type_id, name, category, sub_type FROM resource_types"
                                 " ORDER BY type_id").fetchall()

    def list(self, type_id=None, active_only=False, accessible_only=False, min_capacity=None,
             department_id=None):
        clauses, params = [], []
        if type_id:
            clauses.append("r.type_id = ?")
            params.append(type_id)
        if active_only:
            clauses.append("r.active = 1")
        if accessible_only:
            clauses.append("r.accessible = 1")
        if min_capacity:
            clauses.append("r.capacity >= ?")
            params.append(min_capacity)
        if department_id:
            clauses.append("r.department_id = ?")
            params.append(department_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.conn.execute(
            self._SELECT + where + " ORDER BY t.type_id, r.device_number, r.name",  # #2 before #10
            params).fetchall()

    def get(self, resource_id):
        return self.conn.execute(
            self._SELECT + " WHERE r.resource_id = ?", (resource_id,)).fetchone()

    def create(self, name, type_id, location="", capacity=1, accessible=True,
               department_id=None, active=True, device_number=None, attributes=None,
               description=""):
        """Category and sub-type are copied from the type (the composite foreign
        key refuses any mismatch). A device without a unit number gets the next
        free one within its type."""
        return self.conn.execute(
            "INSERT INTO resources (name, type_id, category, sub_type, device_number,"
            " attributes, location, capacity, accessible, department_id, active, description)"
            " SELECT ?, t.type_id, t.category, t.sub_type, CASE WHEN"
            " t.category = 'physical_device' THEN COALESCE(?, (SELECT"
            " COALESCE(MAX(r.device_number), 0) + 1 FROM resources r"
            " WHERE r.sub_type = t.sub_type)) END, ?, ?, ?, ?, ?, ?, ?"
            " FROM resource_types t WHERE t.type_id = ?",
            (name, device_number, json.dumps(attributes or {}, sort_keys=True), location,
             capacity, int(accessible), department_id, int(active), description or "",
             type_id),
        ).lastrowid

    def update(self, resource_id, name, type_id, location, capacity, accessible,
               department_id, active, attributes=None, description=None, device_number=None):
        """A device keeps its unit number (or takes the one given) unless it moves
        to another device type (then the next free number there, unless one is
        given); non-devices have none. The unique index refuses a duplicate."""
        self.conn.execute(
            """UPDATE resources SET name = :name, type_id = :type_id, location = :location,
                   capacity = :capacity, accessible = :accessible,
                   department_id = :department_id, active = :active,
                   attributes = COALESCE(:attributes, attributes),
                   description = COALESCE(:description, description),
                   device_number = CASE
                       WHEN (SELECT category FROM resource_types WHERE type_id = :type_id)
                            != 'physical_device' THEN NULL
                       WHEN :device_number IS NOT NULL THEN :device_number
                       WHEN device_number IS NOT NULL AND sub_type =
                            (SELECT sub_type FROM resource_types WHERE type_id = :type_id)
                            THEN device_number
                       ELSE (SELECT COALESCE(MAX(r2.device_number), 0) + 1 FROM resources r2
                             WHERE r2.sub_type = (SELECT sub_type FROM resource_types
                                                  WHERE type_id = :type_id)) END,
                   category = (SELECT category FROM resource_types WHERE type_id = :type_id),
                   sub_type = (SELECT sub_type FROM resource_types WHERE type_id = :type_id)
               WHERE resource_id = :resource_id""",
            {"name": name, "type_id": type_id, "location": location, "capacity": capacity,
             "accessible": int(accessible), "department_id": department_id,
             "active": int(active), "resource_id": resource_id,
             "attributes": None if attributes is None else json.dumps(attributes,
                                                                      sort_keys=True),
             "description": description, "device_number": device_number},
        )

    def type(self, type_id):
        return self.conn.execute("SELECT * FROM resource_types WHERE type_id = ?",
                                 (type_id,)).fetchone()

    def booking_count(self, resource_id):
        return self.conn.execute(
            "SELECT COUNT(*) FROM bookings WHERE resource_id = ?", (resource_id,)).fetchone()[0]

    def delete(self, resource_id):
        self.conn.execute("DELETE FROM resources WHERE resource_id = ?", (resource_id,))


class BookingRepository:
    def __init__(self, conn):
        self.conn = conn

    def create(self, user_id, resource_id, booking_date, start_time, end_time,
               reason, attendees=1, status_id=Status.CONFIRMED, series_id=None,
               created_by=None, checked_in_at=None, booking_type=None,
               booker_role=None, idempotency_key=None, guest=False, event_capacity=None,
               hold_until=None, end_date=None, event_title=None, event_description=None,
               request_note=None):
        """`guest`: made by a verified guest (not logged in). `booker_role` defaults
        to the account's role (the database checks they agree)."""
        return self.conn.execute(
            "INSERT INTO bookings (user_id, resource_id, booking_date, start_time,"
            " end_time, reason, attendees, status_id, manage_token, series_id, created_by,"
            " checked_in_at, booking_type, booker_role, idempotency_key, booked_as_guest,"
            " event_capacity, hold_until, end_date, event_title, event_description,"
            " request_note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, (SELECT CASE"
            " WHEN category = 'specialist_equipment' THEN 'equipment_request'"
            " WHEN category != 'physical_device' THEN 'standard' WHEN sub_type = 'Computer'"
            " THEN 'computer_request' ELSE 'device_loan' END FROM resources"
            " WHERE resource_id = ?)), COALESCE(?, (SELECT role FROM users WHERE user_id = ?)),"
            " ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, resource_id, booking_date, start_time, end_time, reason,
             attendees, status_id, secrets.token_urlsafe(16), series_id, created_by,
             checked_in_at, booking_type, resource_id, booker_role, user_id, idempotency_key,
             int(bool(guest)), event_capacity, hold_until, end_date or booking_date,
             event_title, event_description, request_note),
        ).lastrowid

    def get(self, booking_id):
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.booking_id = ?", (booking_id,)).fetchone()

    def upcoming_for_user(self, user_id, now_text):
        """The person's confirmed bookings and pending requests that haven't started."""
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.user_id = ? AND b.status_id IN (?, ?)"
            " AND b.booking_date || 'T' || b.start_time > ? ORDER BY b.booking_date,"
            " b.start_time", (user_id, Status.CONFIRMED, Status.PENDING_APPROVAL, now_text)
        ).fetchall()

    def study_room_minutes(self, user_id, date_from, date_to, exclude_id=None):
        """Minutes of the person's study-room bookings (held, asked for, or
        already used) starting between these dates. Times are whole minutes, so
        the total is computed from HH:MM text (24:00 is a valid end)."""
        return self.conn.execute(
            f"""SELECT CAST(COALESCE(SUM(
                       (julianday(b.end_date) - julianday(b.booking_date)) * 1440
                       + CAST(substr(b.end_time, 1, 2) AS INTEGER) * 60
                       + CAST(substr(b.end_time, 4, 2) AS INTEGER)
                       - CAST(substr(b.start_time, 1, 2) AS INTEGER) * 60
                       - CAST(substr(b.start_time, 4, 2) AS INTEGER)), 0) AS INTEGER)
                FROM bookings b JOIN resources r ON r.resource_id = b.resource_id
                WHERE b.user_id = ? AND r.category = 'study_room'
                  AND b.status_id NOT IN {NON_BLOCKING}
                  AND b.booking_date BETWEEN ? AND ? AND b.booking_id != ?""",
            (user_id, date_from, date_to, exclude_id or -1)).fetchone()[0]

    def get_by_idempotency_key(self, key):
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.idempotency_key = ?", (key,)).fetchone()

    def outstanding_checkout(self, resource_id, exclude_id=None):
        """The device's current loan that has not been returned (or None)."""
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.resource_id = ? AND b.status_id = ?"
            " AND b.booking_id != ?",
            (resource_id, Status.CHECKED_OUT, exclude_id or -1)).fetchone()

    def pending_approvals(self):
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.status_id = ? ORDER BY b.booking_date, b.start_time",
            (Status.PENDING_APPROVAL,)).fetchall()

    def unanswered_requests(self, now_text):
        """Pending requests whose start time has come."""
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.status_id = ?"
            " AND b.booking_date || 'T' || b.start_time <= ?",
            (Status.PENDING_APPROVAL, now_text)).fetchall()

    def checked_out(self):
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.status_id = ? ORDER BY b.end_date, b.end_time",
            (Status.CHECKED_OUT,)).fetchall()

    def staff_events(self, from_date):
        """Staff events from that date that weren't cancelled, with places taken."""
        return self.conn.execute(
            BOOKING_SELECT.replace(
                "SELECT b.booking_id,",
                "SELECT (SELECT COUNT(*) FROM event_attendees a WHERE a.booking_id ="
                " b.booking_id AND a.status = 'confirmed') AS places_taken, b.booking_id,", 1)
            + f" WHERE b.booking_type = 'staff_event' AND b.status_id NOT IN {NON_BLOCKING}"
            " AND b.booking_date >= ? ORDER BY b.booking_date, b.start_time",
            (from_date,)).fetchall()

    _UPDATABLE = frozenset({"resource_id", "booking_date", "start_time", "end_time", "status_id",
                            "reason", "attendees", "checked_in_at", "reminder_sent_at",
                            "actual_return_at", "hold_until", "event_capacity", "end_date",
                            "collected_at", "released_at", "release_reason", "cancel_source",
                            "sequence", "booking_type", "event_title", "event_description"})
    # never user_id

    def update(self, booking_id, **fields):
        bad = set(fields) - self._UPDATABLE
        if bad:
            raise ValueError(f"Cannot update fields: {', '.join(sorted(bad))}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)  # names are whitelisted
        self.conn.execute(
            f"UPDATE bookings SET {assignments}, updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            " WHERE booking_id = ?",
            (*fields.values(), booking_id),
        )

    def get_by_token(self, token):
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.manage_token = ?", (token,)).fetchone()

    def delete(self, booking_id):
        self.conn.execute("DELETE FROM bookings WHERE booking_id = ?", (booking_id,))

    def overlapping(self, resource_id, booking_date, start_time, end_time, exclude_id=None,
                    end_date=None):
        """Active bookings on this resource whose time range overlaps [start, end).

        Intervals are half-open, [start, end): two ranges overlap when each one
        starts before the other ends, so 10:00-11:00 and 11:00-12:00 don't clash.
        Cancelled and released bookings don't hold the resource.
        """
        end_date = end_date or booking_date
        return self.conn.execute(
            BOOKING_SELECT + f"""
            WHERE b.resource_id = ? AND b.booking_date <= ?
              AND MAX(b.end_date, IFNULL(substr(b.hold_until, 1, 10), '')) >= ?
              AND b.booking_date || 'T' || b.start_time < ?
              AND MAX(b.end_date || 'T' || b.end_time, IFNULL(b.hold_until, '')) > ?
              AND b.status_id NOT IN {NON_BLOCKING} AND b.booking_id != ?""",
            (resource_id, end_date, booking_date, f"{end_date}T{end_time}",
             f"{booking_date}T{start_time}", exclude_id or -1),
        ).fetchall()

    def user_overlapping(self, user_id, booking_date, start_time, end_time, exclude_id=None,
                         end_date=None, rooms_only=False):
        """Active bookings by the same person that overlap (double-booking themselves).
        rooms_only leaves out device loans."""
        end_date = end_date or booking_date
        devices = (" AND b.booking_type NOT IN ('device_loan', 'computer_request')"
                   if rooms_only else "")
        return self.conn.execute(
            BOOKING_SELECT + f"""
            WHERE b.user_id = ? AND b.booking_date <= ? AND b.end_date >= ?{devices}
              AND b.booking_date || 'T' || b.start_time < ?
              AND b.end_date || 'T' || b.end_time > ?
              AND b.status_id NOT IN {NON_BLOCKING} AND b.booking_id != ?""",
            (user_id, end_date, booking_date, f"{end_date}T{end_time}",
             f"{booking_date}T{start_time}", exclude_id or -1),
        ).fetchall()

    def count_upcoming_for_user(self, user_id, from_date, from_time="00:00", exclude_id=None):
        """Confirmed or pending bookings that haven't ended yet."""
        return self.conn.execute(
            "SELECT COUNT(*) FROM bookings WHERE user_id = ? AND status_id IN (?, ?)"
            " AND (end_date > ? OR (end_date = ? AND end_time > ?))"
            " AND booking_id != ?",
            (user_id, *Status.UPCOMING, from_date, from_date, from_time, exclude_id or -1),
        ).fetchone()[0]

    def devices_held(self, user_id, start_at, end_at, now_at, exclude_id=None):
        """The person's device bookings that hold a device during [start_at,
        end_at) (YYYY-MM-DDTHH:MM): booked, requested or collected for an
        overlapping time. A device that is out and overdue counts until it comes
        back, whatever time is asked about."""
        return self.conn.execute(
            BOOKING_SELECT + """
            WHERE b.user_id = ? AND b.booking_type IN ('device_loan', 'computer_request')
              AND b.status_id IN (?, ?, ?) AND b.booking_id != ?
              AND ((b.booking_date || 'T' || b.start_time < ?
                    AND b.end_date || 'T' || b.end_time > ?)
                   OR (b.status_id = ? AND b.end_date || 'T' || b.end_time <= ?))
            ORDER BY b.booking_date, b.start_time""",
            (user_id, Status.CONFIRMED, Status.PENDING_APPROVAL, Status.CHECKED_OUT,
             exclude_id or -1, end_at, start_at, Status.CHECKED_OUT, now_at)).fetchall()

    def active_on(self, booking_date, resource_id=None):
        """(resource_id, start, end) of every booking holding its resource that day,
        cut to the day: a loan that started earlier starts at 00:00, one that
        ends (or is held) later ends at 24:00."""
        sql = f"""
            SELECT b.resource_id,
                   CASE WHEN b.booking_date < :day THEN '00:00' ELSE b.start_time END
                       AS start_time,
                   CASE WHEN substr(MAX(b.end_date || 'T' || b.end_time, IFNULL(b.hold_until, '')), 1, 10) > :day THEN '24:00'
                        ELSE substr(MAX(b.end_date || 'T' || b.end_time, IFNULL(b.hold_until, '')), 12, 5) END AS end_time
            FROM bookings b
            WHERE b.booking_date <= :day AND substr(MAX(b.end_date || 'T' || b.end_time, IFNULL(b.hold_until, '')), 1, 10) >= :day
              AND b.status_id NOT IN {NON_BLOCKING}"""
        params = {"day": booking_date}
        if resource_id is not None:
            sql += " AND b.resource_id = :resource"
            params["resource"] = resource_id
        return self.conn.execute(sql + " ORDER BY start_time", params).fetchall()

    def in_use(self, resource_id, now_text):
        """What makes a resource untouchable now: its device out on loan, or a
        room / lab / classroom booking in progress (start <= now <= end)."""
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.resource_id = ? AND (b.status_id = ? OR"
            " (b.status_id = ? AND r.category != 'physical_device'"
            " AND b.booking_date || 'T' || b.start_time <= ?"
            " AND b.end_date || 'T' || b.end_time >= ?)) LIMIT 1",
            (resource_id, Status.CHECKED_OUT, Status.CONFIRMED, now_text, now_text)).fetchone()

    def not_finished(self, now_text, resource_ids=None):
        """Confirmed, pending or out bookings that haven't ended (all resources,
        or the ones given) - what an availability change could break."""
        sql = (BOOKING_SELECT + " WHERE b.status_id IN (?, ?, ?)"
               " AND b.end_date || 'T' || b.end_time > ?")
        params = [Status.CONFIRMED, Status.PENDING_APPROVAL, Status.CHECKED_OUT, now_text]
        if resource_ids is not None:
            sql += f" AND b.resource_id IN ({','.join('?' * len(resource_ids)) or 'NULL'})"
            params += list(resource_ids)
        return self.conn.execute(sql + " ORDER BY b.booking_date, b.start_time",
                                 params).fetchall()

    def uncollected_devices(self, up_to_date):
        """Confirmed device bookings not yet collected that started by that date."""
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.status_id = ? AND b.booking_type IN"
            " ('device_loan', 'computer_request') AND b.booking_date <= ?"
            " ORDER BY b.booking_date, b.start_time", (Status.CONFIRMED, up_to_date)).fetchall()

    def upcoming_on_resource(self, resource_id, from_text, exclude_id=None):
        """Blocking bookings of a resource not over yet at that moment (for an
        overdue loan: the next borrower may already be waiting at the desk)."""
        return self.conn.execute(
            BOOKING_SELECT + f" WHERE b.resource_id = ? AND b.status_id NOT IN {NON_BLOCKING}"
            " AND b.end_date || 'T' || b.end_time > ? AND b.booking_id != ?"
            " ORDER BY b.booking_date, b.start_time",
            (resource_id, from_text, exclude_id or -1)).fetchall()

    def overdue_devices(self, now_date, now_time):
        """resource_ids of devices still checked out after their loan should have ended."""
        return {r[0] for r in self.conn.execute(
            "SELECT resource_id FROM bookings WHERE status_id = ?"
            " AND (end_date < ? OR (end_date = ? AND end_time <= ?))",
            (Status.CHECKED_OUT, now_date, now_date, now_time))}

    def for_user(self, user_id, from_date=None):
        sql = BOOKING_SELECT + " WHERE b.user_id = ?"
        params = [user_id]
        if from_date:
            sql += " AND b.booking_date >= ?"
            params.append(from_date)
        sql += " ORDER BY b.booking_date, b.start_time"
        return self.conn.execute(sql, params).fetchall()

    def status_counts_for_user(self, user_id):
        rows = self.conn.execute(
            "SELECT s.name, COUNT(b.booking_id) FROM booking_statuses s LEFT JOIN bookings b"
            " ON b.status_id = s.status_id AND b.user_id = ? GROUP BY s.status_id"
            " ORDER BY s.status_id", (user_id,))
        return {name: count for name, count in rows}

    def search(self, text=None, type_id=None, resource_id=None, status_id=None,
               date_from=None, date_to=None, department_id=None, user_id=None,
               resource_department_id=None, series_id=None, category=None, role=None,
               mode=None, limit=50, offset=0, order="newest"):
        """Filter bookings. Returns (rows, total_matching). ``text`` matches the
        booker's name, email or institutional id, the resource or "#ref";
        ``mode`` is a booking type, or "guest" for bookings made as a guest."""
        clauses, params = [], []
        if text:
            like = f"%{text.strip()}%"
            clauses.append("(u.full_name LIKE ? OR u.university_id LIKE ? OR u.email LIKE ?"
                           " OR u.student_number LIKE ? OR u.staff_id LIKE ?"
                           " OR r.name LIKE ? OR CAST(b.booking_id AS TEXT) = ?)")
            params += [like] * 6 + [text.strip().lstrip("#")]
        if mode == "guest":
            clauses.append("b.booked_as_guest = 1")
        elif mode:
            clauses.append("b.booking_type = ?")
            params.append(mode)
        for column, value in (("r.type_id", type_id), ("b.resource_id", resource_id),
                              ("b.status_id", status_id), ("u.department_id", department_id),
                              ("b.user_id", user_id), ("b.series_id", series_id),
                              ("r.department_id", resource_department_id),
                              ("r.category", category), ("b.booker_role", role)):
            if value:
                clauses.append(f"{column} = ?")
                params.append(value)
        if date_from:
            clauses.append("b.booking_date >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("b.booking_date <= ?")
            params.append(date_to)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""

        total = self.conn.execute(
            "SELECT COUNT(*) FROM (" + BOOKING_SELECT + where + ")", params).fetchone()[0]
        sql = BOOKING_SELECT + where + " ORDER BY " + BOOKING_ORDERS[order]
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params = params + [limit, offset]
        return self.conn.execute(sql, params).fetchall(), total

    def statuses(self):
        return self.conn.execute(
            "SELECT status_id, name FROM booking_statuses ORDER BY status_id").fetchall()

    def confirmed_started_before(self, date_text, time_text):
        """Confirmed bookings that started at or before the given moment."""
        return self.conn.execute(
            BOOKING_SELECT + """
            WHERE b.status_id = ? AND (b.booking_date < ? OR
                  (b.booking_date = ? AND b.start_time <= ?))""",
            (Status.CONFIRMED, date_text, date_text, time_text)).fetchall()

    def events_starting(self, from_text, until_text):
        """Confirmed staff events starting after from_text, up to until_text."""
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.booking_type = 'staff_event' AND b.status_id = ?"
            " AND b.booking_date || 'T' || b.start_time > ?"
            " AND b.booking_date || 'T' || b.start_time <= ?",
            (Status.CONFIRMED, from_text, until_text)).fetchall()

    def due_reminders(self, now_date, now_time, until_date, until_time):
        return self.conn.execute(
            BOOKING_SELECT + """
            WHERE b.status_id = ? AND b.reminder_sent_at IS NULL
              AND (b.booking_date || 'T' || b.start_time) > ?
              AND (b.booking_date || 'T' || b.start_time) <= ?""",
            (Status.CONFIRMED, f"{now_date}T{now_time}", f"{until_date}T{until_time}")).fetchall()


class SettingsRepository:
    def __init__(self, conn):
        self.conn = conn

    def get(self, key, default=None):
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def get_int(self, key, default=0):
        try:
            return int(self.get(key, default))
        except (TypeError, ValueError):
            return default

    def get_bool(self, key):
        return self.get(key, "0") == "1"

    def set(self, key, value):
        if isinstance(value, bool):
            value = "1" if value else "0"
        self.conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)))


class AvailabilityRepository:
    """Weekly opening hours, per-resource hours and one-off closures."""

    def __init__(self, conn):
        self.conn = conn

    def opening_hours(self):
        return self.conn.execute(
            "SELECT * FROM opening_hours ORDER BY day_of_week").fetchall()

    def hours_for(self, day_of_week):
        return self.conn.execute(
            "SELECT * FROM opening_hours WHERE day_of_week = ?", (day_of_week,)).fetchone()

    def set_hours(self, day_of_week, open_time, close_time, is_closed):
        self.conn.execute(
            "UPDATE opening_hours SET open_time = ?, close_time = ?, is_closed = ?"
            " WHERE day_of_week = ?",
            (open_time, close_time, int(is_closed), day_of_week))

    # ------------------------------------------------ availability slots
    def slots(self, resource_id, day_of_week=None):
        """The weekly slots of a resource (one day, or all), in time order."""
        if day_of_week is None:
            return self.conn.execute("SELECT * FROM resource_slots WHERE resource_id = ?"
                                     " ORDER BY day_of_week, start_time",
                                     (resource_id,)).fetchall()
        return self.conn.execute("SELECT * FROM resource_slots WHERE resource_id = ?"
                                 " AND day_of_week = ? ORDER BY start_time",
                                 (resource_id, day_of_week)).fetchall()

    def slots_on_day(self, day_of_week):
        """Every resource's slots on one weekday: {resource_id: [(start, end)]}."""
        found = {}
        for r in self.conn.execute("SELECT resource_id, start_time, end_time FROM resource_slots"
                                   " WHERE day_of_week = ? ORDER BY resource_id, start_time",
                                   (day_of_week,)):
            found.setdefault(r[0], []).append((r[1], r[2]))
        return found

    def has_slots(self, resource_id):
        return self.conn.execute("SELECT 1 FROM resource_slots WHERE resource_id = ? LIMIT 1",
                                 (resource_id,)).fetchone() is not None

    def slot_starts(self, day_of_week, resource_ids):
        """Distinct slot start times on that weekday across these resources."""
        if not resource_ids:
            return []
        marks = ",".join("?" * len(resource_ids))
        return [r[0] for r in self.conn.execute(
            f"SELECT DISTINCT start_time FROM resource_slots WHERE day_of_week = ?"
            f" AND resource_id IN ({marks}) ORDER BY 1", (day_of_week, *resource_ids))]

    def add_slot(self, resource_id, day_of_week, start_time, end_time):
        return self.conn.execute("INSERT INTO resource_slots (resource_id, day_of_week,"
                                 " start_time, end_time) VALUES (?, ?, ?, ?)",
                                 (resource_id, day_of_week, start_time, end_time)).lastrowid

    def delete_slot(self, resource_id, slot_id):
        return self.conn.execute("DELETE FROM resource_slots WHERE slot_id = ?"
                                 " AND resource_id = ?", (slot_id, resource_id)).rowcount

    def clear_slots(self, resource_id, day_of_week=None):
        if day_of_week is None:
            return self.conn.execute("DELETE FROM resource_slots WHERE resource_id = ?",
                                     (resource_id,)).rowcount
        return self.conn.execute("DELETE FROM resource_slots WHERE resource_id = ?"
                                 " AND day_of_week = ?", (resource_id, day_of_week)).rowcount

    # ------------------------------------------------ device collection days
    def device_days(self, resource_id):
        """The weekdays (0 = Monday) a device can be collected and returned on."""
        return [r[0] for r in self.conn.execute(
            "SELECT day_of_week FROM device_days WHERE resource_id = ? ORDER BY 1",
            (resource_id,))]

    def devices_on_day(self, day_of_week):
        """The devices that can be collected and returned on that weekday."""
        return {r[0] for r in self.conn.execute(
            "SELECT resource_id FROM device_days WHERE day_of_week = ?", (day_of_week,))}

    def summary(self):
        """For the resource list: {resource_id: weekly slot count} and
        {resource_id: [collection days]}."""
        slots = dict(self.conn.execute(
            "SELECT resource_id, COUNT(*) FROM resource_slots GROUP BY resource_id").fetchall())
        days = {}
        for rid, dow in self.conn.execute(
                "SELECT resource_id, day_of_week FROM device_days ORDER BY 1, 2"):
            days.setdefault(rid, []).append(dow)
        return slots, days

    def set_device_days(self, resource_id, days):
        self.conn.execute("DELETE FROM device_days WHERE resource_id = ?", (resource_id,))
        self.conn.executemany("INSERT INTO device_days (resource_id, day_of_week) VALUES (?, ?)",
                              [(resource_id, d) for d in sorted(set(days))])

    # ------------------------------------------------ per-resource hours
    def resource_hours(self, resource_id):
        return {r["day_of_week"]: r for r in self.conn.execute(
            "SELECT * FROM resource_hours WHERE resource_id = ?", (resource_id,))}

    def resource_hours_for(self, resource_id, day_of_week):
        return self.conn.execute(
            "SELECT * FROM resource_hours WHERE resource_id = ? AND day_of_week = ?",
            (resource_id, day_of_week)).fetchone()

    def set_resource_hours(self, resource_id, day_of_week, open_time, close_time, is_closed):
        self.conn.execute(
            "INSERT INTO resource_hours (resource_id, day_of_week, open_time, close_time,"
            " is_closed) VALUES (?, ?, ?, ?, ?) ON CONFLICT(resource_id, day_of_week)"
            " DO UPDATE SET open_time = excluded.open_time, close_time = excluded.close_time,"
            " is_closed = excluded.is_closed",
            (resource_id, day_of_week, open_time, close_time, int(is_closed)))

    def clear_resource_hours(self, resource_id, day_of_week):
        self.conn.execute("DELETE FROM resource_hours WHERE resource_id = ? AND day_of_week = ?",
                          (resource_id, day_of_week))

    def all_resource_hours(self):
        """{(resource_id, day_of_week): row} for every resource override."""
        return {(r["resource_id"], r["day_of_week"]): r
                for r in self.conn.execute("SELECT * FROM resource_hours")}

    def closures_between(self, date_from, date_to):
        return self.conn.execute(
            "SELECT * FROM closures WHERE closure_date BETWEEN ? AND ?",
            (date_from, date_to)).fetchall()

    def latest_close_any_resource(self, day_of_week):
        """The widest own opening hours that day, among resources that use opening
        hours (rooms use slots; devices the desk hours)."""
        row = self.conn.execute(
            "SELECT MIN(h.open_time), MAX(h.close_time) FROM resource_hours h"
            " JOIN resources r ON r.resource_id = h.resource_id"
            " WHERE h.day_of_week = ? AND h.is_closed = 0"
            " AND r.category NOT IN ('study_room', 'lab_classroom', 'physical_device')",
            (day_of_week,)).fetchone()
        return (row[0], row[1]) if row and row[0] else None

    # closures ----------------------------------------------------------
    def closures(self, from_date=None):
        sql = """SELECT c.*, r.name AS resource_name FROM closures c
                 LEFT JOIN resources r ON r.resource_id = c.resource_id"""
        params = []
        if from_date:
            sql += " WHERE c.closure_date >= ?"
            params.append(from_date)
        return self.conn.execute(sql + " ORDER BY c.closure_date, c.start_time",
                                 params).fetchall()

    def add_closure(self, closure_date, reason="", resource_id=None, start_time=None,
                    end_time=None):
        return self.conn.execute(
            "INSERT INTO closures (closure_date, resource_id, reason, start_time, end_time)"
            " VALUES (?, ?, ?, ?, ?)",
            (closure_date, resource_id, reason, start_time, end_time)).lastrowid

    def delete_closure(self, closure_id):
        self.conn.execute("DELETE FROM closures WHERE closure_id = ?", (closure_id,))

    def closure_for(self, closure_date, resource_id):
        """A whole-day closure (campus-wide or for this resource) on that date."""
        return self.conn.execute(
            "SELECT * FROM closures WHERE closure_date = ? AND start_time IS NULL"
            " AND (resource_id IS NULL OR resource_id = ?)",
            (closure_date, resource_id)).fetchone()

    def partial_closures(self, closure_date, resource_id):
        """Part-day closures (campus-wide or for this resource) on that date."""
        return self.conn.execute(
            "SELECT * FROM closures WHERE closure_date = ? AND start_time IS NOT NULL"
            " AND (resource_id IS NULL OR resource_id = ?) ORDER BY start_time",
            (closure_date, resource_id)).fetchall()


class AuditRepository:
    """The append-only audit log (the database refuses UPDATE and DELETE).

    Every row says who acted (id + role, or 'system'), what they did, to what,
    in which request, with JSON metadata such as {"from": "confirmed", "to":
    "cancelled", "reason": "..."}. Callers must never put passwords, codes,
    tokens or contact details in metadata.
    """

    _SELECT = """
        SELECT a.audit_id, a.audit_id AS event_id, a.actor_id, a.actor_role, a.action,
               a.target_type, a.target_id, a.metadata, a.request_id, a.created_at,
               CASE WHEN a.target_type = 'booking' THEN CAST(a.target_id AS INTEGER) END
                   AS booking_id,
               COALESCE(json_extract(a.metadata, '$.details'), '') AS details,
               u.full_name AS actor_name
        FROM audit_logs a LEFT JOIN users u ON u.user_id = a.actor_id"""

    def __init__(self, conn):
        self.conn = conn

    def role_of(self, actor_id):
        """The role an entry records: 'admin' for anyone with admin access
        (ADMIN_EMAILS), otherwise the account's role, 'guest' or 'system'."""
        if actor_id is None:
            return "system"
        row = self.conn.execute("SELECT role, is_guest, staff_id, email, anonymised_at"
                                " FROM users WHERE user_id = ?", (actor_id,)).fetchone()
        if row is None:
            return "system"
        if is_admin(row):
            return "admin"
        return "guest" if row["is_guest"] else row["role"]

    def add(self, action, target_type, target_id=None, actor_id=None, metadata=None,
            actor_role=None):
        return self.conn.execute(
            "INSERT INTO audit_logs (actor_id, actor_role, action, target_type, target_id,"
            " metadata, request_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (actor_id, actor_role or self.role_of(actor_id), action, target_type,
             None if target_id is None else str(target_id),
             json.dumps(metadata or {}, sort_keys=True, default=str), current_request_id()),
        ).lastrowid

    def for_target(self, target_type, target_id):
        return self.conn.execute(
            self._SELECT + " WHERE a.target_type = ? AND a.target_id = ? ORDER BY a.audit_id",
            (target_type, str(target_id))).fetchall()

    def recent(self, limit=100, action=None, actor_id=None, target_type=None):
        clauses, params = [], []
        for column, value in (("a.action", action), ("a.actor_id", actor_id),
                              ("a.target_type", target_type)):
            if value:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.conn.execute(self._SELECT + where + " ORDER BY a.audit_id DESC LIMIT ?",
                                 [*params, limit]).fetchall()


class EventRepository:
    """Booking history, kept as a thin view over the audit log so existing
    callers (booking pages, activity log) did not have to change."""

    def __init__(self, conn):
        self.conn = conn
        self.audit = AuditRepository(conn)

    def add(self, booking_id, actor_id, action, details="", **metadata):
        target_type = "booking" if booking_id is not None else "series"
        self.audit.add(action, target_type, booking_id, actor_id,
                       {"details": details, **metadata})

    def for_booking(self, booking_id):
        return self.audit.for_target("booking", booking_id)

    def recent(self, limit=100, action=None, actor_id=None):
        return self.audit.recent(limit, action, actor_id)


class NotificationRepository:
    def __init__(self, conn):
        self.conn = conn

    def add(self, user_id, subject, body="", link=None):
        return self.conn.execute(
            "INSERT INTO notifications (user_id, subject, body, link) VALUES (?, ?, ?, ?)",
            (user_id, subject, body, link)).lastrowid

    def for_user(self, user_id, limit=50):
        return self.conn.execute(
            "SELECT * FROM notifications WHERE user_id = ? ORDER BY notification_id DESC"
            " LIMIT ?", (user_id, limit)).fetchall()

    def unread_count(self, user_id):
        return self.conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND read_at IS NULL",
            (user_id,)).fetchone()[0]

    def mark_all_read(self, user_id):
        self.conn.execute("UPDATE notifications SET read_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
                          " WHERE user_id = ? AND read_at IS NULL", (user_id,))

    def delete_read_before(self, cutoff):
        return self.conn.execute("DELETE FROM notifications WHERE read_at IS NOT NULL"
                                 " AND read_at < ?", (cutoff,)).rowcount


class EmailRepository:
    """The notification log, which is also the email outbox. A row is queued
    ('pending'), then 'processing' while one worker sends it, then 'sent' once
    the mail server accepts it, or 'retry_pending' after a failure and 'failed'
    after MAX_ATTEMPTS. Creating the row never counts as delivery."""

    MAX_ATTEMPTS = 5
    _SELECT = ("SELECT *, log_id AS email_id, recipient_email AS to_address"
               " FROM notification_logs")

    def __init__(self, conn):
        self.conn = conn

    def queue(self, to_address, subject, body, notification_type="general", dedup_key=None,
              booking_id=None, appeal_id=None, html_body=None, encrypted=False):
        """Queue an email. With a dedup_key, the same logical notification is only
        ever queued once (a repeated or parallel job run adds nothing)."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO notification_logs (recipient_email, notification_type,"
            " subject, body, html_body, dedup_key, booking_id, appeal_id, encrypted)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (to_address, notification_type, subject, body, html_body, dedup_key, booking_id,
             appeal_id, int(encrypted)))
        return cur.lastrowid if cur.rowcount else None

    def has_key(self, dedup_key):
        return self.conn.execute("SELECT 1 FROM notification_logs WHERE dedup_key = ?",
                                 (dedup_key,)).fetchone() is not None

    def unsent(self, max_attempts=MAX_ATTEMPTS, limit=50):
        """Emails due a try. After failed attempt n the next waits n*n*5 minutes (5, 20,
        45, 80: about 2.5 hours in all), so a mail outage can't use up every attempt
        in a few seconds of page views."""
        return self.conn.execute(
            "SELECT *, log_id AS email_id, recipient_email AS to_address,"
            " (julianday('now') - julianday(created_at)) * 24 AS age_hours"
            " FROM notification_logs WHERE (status = 'pending' OR (status = 'retry_pending'"
            " AND (attempted_at IS NULL OR attempted_at <= strftime('%Y-%m-%dT%H:%M:%SZ', 'now',"
            " '-' || (attempts * attempts * CASE WHEN notification_type IN"
            " ('password_reset', 'login_code')"
            " THEN 10 ELSE 300 END) || ' seconds'))))"
            " AND attempts < ? ORDER BY log_id LIMIT ?", (max_attempts, limit)).fetchall()

    def health(self):
        """Delivery health for monitoring (counts only, no addresses)."""
        row = self.conn.execute(
            "SELECT SUM(status IN ('pending', 'processing', 'retry_pending')),"
            " SUM(status = 'retry_pending'),"
            " SUM(status = 'failed'"
            " AND created_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 day')),"
            " MAX(CASE WHEN status IN ('pending', 'processing', 'retry_pending')"
            "     THEN (julianday('now') - julianday(created_at)) * 1440 END)"
            " FROM notification_logs").fetchone()
        waiting, retrying, failed, oldest = (row[0] or 0, row[1] or 0, row[2] or 0,
                                             int(row[3] or 0))
        return {"waiting": waiting, "retrying": retrying, "failed_last_day": failed,
                "oldest_waiting_minutes": oldest,
                # email is "delayed" when something is being retried or waits > 5 min
                "delayed": bool(retrying or failed or oldest > 5)}

    def give_up(self, log_id, reason):
        """Never send this one (e.g. a code nobody can use any more)."""
        self.conn.execute("UPDATE notification_logs SET status = 'failed', last_error = ?,"
                          " body = '', html_body = NULL WHERE log_id = ? AND status = 'processing'",
                          (reason, log_id))

    def retry_recent_failures(self, hours=24):
        """After an outage: failed emails of the last `hours` get a fresh set of
        attempts (older ones would be stale)."""
        return self.conn.execute(
            "UPDATE notification_logs SET status = 'retry_pending', attempts = 0"
            " WHERE status = 'failed' AND body != ''"
            " AND created_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)",
            (f"-{int(hours)} hours",)).rowcount

    def claim(self, log_id):
        """Take a queued row for sending. Only one worker can (conditional UPDATE)."""
        return self.conn.execute(
            "UPDATE notification_logs SET status = 'processing',"
            " attempted_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            " WHERE log_id = ? AND status IN ('pending', 'retry_pending')", (log_id,)).rowcount == 1

    def reclaim_stale(self, minutes):
        """Rows a worker claimed and never finished (it died) are tried again."""
        return self.conn.execute(
            "UPDATE notification_logs SET status = 'retry_pending' WHERE status = 'processing'"
            " AND attempted_at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now',"
            " CASE WHEN notification_type = 'password_reset' THEN '-1 minute' ELSE ? END)",
            (f"-{int(minutes)} minutes",)).rowcount

    def mark_sent(self, log_id, provider_message_id=None):
        self.conn.execute("UPDATE notification_logs SET status = 'sent',"
                          " sent_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now'),"
                          " attempts = attempts + 1, last_error = NULL, provider_message_id = ?,"
                          " body = CASE WHEN encrypted THEN '' ELSE body END"
                          " WHERE log_id = ? AND status IN ('processing', 'pending')",
                          (provider_message_id, log_id))

    def mark_failed(self, log_id, error):
        self.conn.execute(
            "UPDATE notification_logs SET attempts = attempts + 1, last_error = ?,"
            " status = CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE 'retry_pending' END"
            " WHERE log_id = ? AND status IN ('processing', 'pending', 'retry_pending')",
            (str(error)[:500], self.MAX_ATTEMPTS, log_id))

    def delete_to(self, to_address):
        """Right to erasure: emails keep the address and the person's name."""
        return self.conn.execute("DELETE FROM notification_logs WHERE recipient_email = ?",
                                 (to_address,)).rowcount

    def delete_sent_before(self, cutoff):
        return self.conn.execute("DELETE FROM notification_logs WHERE status = 'sent'"
                                 " AND sent_at < ?", (cutoff,)).rowcount

    def recent(self, limit=100):
        return self.conn.execute(
            "SELECT created_at, recipient_email AS to_address, notification_type,"
            " subject, status, attempts FROM notification_logs ORDER BY log_id DESC LIMIT ?",
            (limit,)).fetchall()


class PasswordResetRepository:
    def __init__(self, conn):
        self.conn = conn

    def add(self, token_hash, user_id, email, browser_hash, expires_ms, mail_id):
        self.conn.execute(
            "INSERT INTO password_reset_tokens (token_hash, user_id, email, browser_hash,"
            " expires_ms, mail_id) VALUES (?, ?, ?, ?, ?, ?)",
            (token_hash, user_id, email, browser_hash, expires_ms, mail_id))

    def active(self, token_hash, email, browser_hash, now_ms):
        return self.conn.execute(
            "SELECT user_id FROM password_reset_tokens WHERE token_hash = ? AND email = ?"
            " AND browser_hash = ? AND expires_ms > ?",
            (token_hash, email, browser_hash, now_ms)).fetchone()

    def mail_is_current(self, mail_id, now_ms):
        return self.conn.execute(
            "SELECT 1 FROM password_reset_tokens WHERE mail_id = ? AND expires_ms > ?",
            (mail_id, now_ms)).fetchone() is not None

    def delete_expired(self, now_ms):
        return self.conn.execute("DELETE FROM password_reset_tokens WHERE expires_ms <= ?",
                                 (now_ms,)).rowcount


class WaitlistRepository:
    def __init__(self, conn):
        self.conn = conn

    def add(self, user_id, resource_id, booking_date, start_time, end_time, reason, attendees):
        return self.conn.execute(
            "INSERT INTO waitlist (user_id, resource_id, booking_date, start_time, end_time,"
            " reason, attendees) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, resource_id, booking_date, start_time, end_time, reason, attendees)
        ).lastrowid

    def get(self, waitlist_id):
        return self.conn.execute("SELECT * FROM waitlist WHERE waitlist_id = ?",
                                 (waitlist_id,)).fetchone()

    def waiting_for(self, resource_id, booking_date):
        """Waiting entries for that resource and day, first come first served."""
        return self.conn.execute(
            "SELECT * FROM waitlist WHERE resource_id = ? AND booking_date = ?"
            " AND status = 'waiting' ORDER BY created_at, waitlist_id",
            (resource_id, booking_date)).fetchall()

    def for_user(self, user_id):
        return self.conn.execute(
            """SELECT w.*, r.name AS resource_name FROM waitlist w
               JOIN resources r ON r.resource_id = w.resource_id
               WHERE w.user_id = ? ORDER BY w.booking_date, w.start_time""",
            (user_id,)).fetchall()

    def set_status(self, waitlist_id, status, booking_id=None):
        self.conn.execute("UPDATE waitlist SET status = ?, booking_id = ? WHERE waitlist_id = ?",
                          (status, booking_id, waitlist_id))

    def expire_before(self, date_text, time_text):
        return self.conn.execute(
            "UPDATE waitlist SET status = 'expired' WHERE status = 'waiting'"
            " AND (booking_date < ? OR (booking_date = ? AND start_time <= ?))",
            (date_text, date_text, time_text)).rowcount


class SeriesRepository:
    def __init__(self, conn):
        self.conn = conn

    def create(self, user_id, resource_id, created_by, first_date, start_time, end_time,
               occurrences, interval_weeks, reason):
        return self.conn.execute(
            "INSERT INTO recurring_series (user_id, resource_id, created_by, first_date,"
            " start_time, end_time, occurrences, interval_weeks, reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, resource_id, created_by, first_date, start_time, end_time,
             occurrences, interval_weeks, reason)).lastrowid

    def get(self, series_id):
        return self.conn.execute(
            """SELECT s.*, r.name AS resource_name, u.full_name
               FROM recurring_series s JOIN resources r ON r.resource_id = s.resource_id
               JOIN users u ON u.user_id = s.user_id WHERE s.series_id = ?""",
            (series_id,)).fetchone()


class LoginAttemptRepository:
    def __init__(self, conn):
        self.conn = conn

    def add(self, email, ip_address, success, at):
        return self.conn.execute(
            "INSERT INTO login_attempts (email, ip_address, success, created_at)"
            " VALUES (?, ?, ?, ?)", (email, ip_address, int(success), at)).lastrowid

    def mark_success(self, attempt_id):
        self.conn.execute("UPDATE login_attempts SET success = 1 WHERE attempt_id = ?",
                          (attempt_id,))

    def discard(self, attempt_id):
        self.conn.execute("DELETE FROM login_attempts WHERE attempt_id = ?", (attempt_id,))

    def failures_since(self, email, since):
        """Failed attempts for this email since `since` and since the last success."""
        return self.conn.execute(
            """SELECT COUNT(*) FROM login_attempts WHERE email = ? AND success = 0
               AND created_at >= ? AND attempt_id > COALESCE(
                   (SELECT MAX(attempt_id) FROM login_attempts WHERE email = ? AND success = 1),
                   0)""", (email, since, email)).fetchone()[0]

    def ip_failures_since(self, ip_address, since):
        return self.conn.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE ip_address = ? AND success = 0"
            " AND created_at >= ?", (ip_address, since)).fetchone()[0]

    def last_failure(self, email):
        row = self.conn.execute("SELECT MAX(created_at) FROM login_attempts WHERE email = ?"
                                " AND success = 0", (email,)).fetchone()
        return row[0]

    def delete_before(self, cutoff):
        return self.conn.execute("DELETE FROM login_attempts WHERE created_at < ?",
                                 (cutoff,)).rowcount

    def delete_for_email(self, email):
        self.conn.execute("DELETE FROM login_attempts WHERE email = ?", (email,))


class VerificationCodeRepository:
    def __init__(self, conn):
        self.conn = conn

    def add(self, email, purpose, code_hash, expires_at, created_at, payload=None,
            ip_address=""):
        self.conn.execute("UPDATE verification_codes SET used_at = 'superseded'"
                          " WHERE email = ? AND purpose = ? AND used_at IS NULL", (email, purpose))
        return self.conn.execute(
            "INSERT INTO verification_codes (email, purpose, code_hash, expires_at, created_at,"
            " payload, ip_address) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (email, purpose, code_hash, expires_at, created_at, payload,
             ip_address or "")).lastrowid

    def sent_from_ip_since(self, ip_address, since):
        """Codes one client triggered recently, across every address (abuse limit)."""
        return self.conn.execute(
            "SELECT COUNT(*) FROM verification_codes WHERE ip_address = ? AND created_at >= ?",
            (ip_address or "", since)).fetchone()[0]

    def sent_since(self, email, purpose, since):
        """How many codes (or 'you already have an account' notices) went out recently."""
        return self.conn.execute(
            "SELECT COUNT(*) FROM verification_codes WHERE email = ? AND purpose = ?"
            " AND created_at >= ?", (email, purpose, since)).fetchone()[0]

    def extend_from(self, email, purpose, expires_at):
        """The code email went out late: the live code stays valid for a full
        lifetime from the moment it was actually sent (never shortened)."""
        self.conn.execute(
            "UPDATE verification_codes SET expires_at = MAX(expires_at, ?) WHERE code_id ="
            " (SELECT MAX(code_id) FROM verification_codes WHERE email = ? AND purpose = ?)"
            " AND used_at IS NULL", (expires_at, email, purpose))

    def latest_payload(self, email, purpose):
        row = self.conn.execute(
            "SELECT payload FROM verification_codes WHERE email = ? AND purpose = ?"
            " AND payload IS NOT NULL ORDER BY code_id DESC LIMIT 1", (email, purpose)).fetchone()
        return row[0] if row else None

    def reserve_attempt(self, code_id, limit=5):
        """Count a guess *before* checking it, atomically: one UPDATE that only
        succeeds while attempts < limit, so parallel guesses can't exceed it."""
        return self.conn.execute(
            "UPDATE verification_codes SET attempts = attempts + 1"
            " WHERE code_id = ? AND attempts < ?", (code_id, limit)).rowcount == 1

    def active(self, email, purpose, now):
        return self.conn.execute(
            "SELECT * FROM verification_codes WHERE email = ? AND purpose = ?"
            " AND used_at IS NULL AND expires_at > ? ORDER BY code_id DESC LIMIT 1",
            (email, purpose, now)).fetchone()

    def mark_used(self, code_id, at):
        """Use a code up; False if it was already used (a parallel request won)."""
        return self.conn.execute("UPDATE verification_codes SET used_at = ?"
                                 " WHERE code_id = ? AND used_at IS NULL",
                                 (at, code_id)).rowcount == 1

    def delete_expired(self, now):
        return self.conn.execute("DELETE FROM verification_codes WHERE expires_at < ?",
                                 (now,)).rowcount


class FormTokenRepository:
    def __init__(self, conn):
        self.conn = conn

    def get(self, token):
        return self.conn.execute("SELECT * FROM form_tokens WHERE token = ?",
                                 (token,)).fetchone()

    def record(self, token, result_url, actor="", operation="", fingerprint=""):
        self.conn.execute("INSERT INTO form_tokens (token, result_url, actor, operation,"
                          " fingerprint) VALUES (?, ?, ?, ?, ?)",
                          (token, result_url, actor, operation, fingerprint))

    def delete_before(self, cutoff):
        return self.conn.execute("DELETE FROM form_tokens WHERE created_at < ?",
                                 (cutoff,)).rowcount


class DirectoryRepository:
    """Read access to the institutional directory, plus the two counters the
    booking system keeps on it (no-shows, manual restriction). The application
    never creates directory records outside the seed/import tools."""

    TABLES: ClassVar[dict] = {"student": ("institutional_students", "student_number"),
              "staff": ("institutional_staff", "staff_id")}
    # read through these views: the no-show count is counted, not stored
    VIEWS: ClassVar[dict] = {"student": "student_records", "staff": "staff_records"}

    def __init__(self, conn):
        self.conn = conn

    def get(self, role, institutional_id):
        _, key = self.TABLES[role]
        return self.conn.execute(f"SELECT * FROM {self.VIEWS[role]} WHERE {key} = ?",
                                 (institutional_id,)).fetchone()

    def match(self, role, institutional_id, email):
        """The directory record whose ID *and* email are exactly these, or None."""
        _, key = self.TABLES[role]
        return self.conn.execute(f"SELECT * FROM {self.VIEWS[role]} WHERE {key} = ?"
                                 " AND email = ?", (institutional_id, email)).fetchone()

    def by_email(self, role, email):
        return self.conn.execute(f"SELECT * FROM {self.VIEWS[role]} WHERE email = ?",
                                 (email,)).fetchone()

    def add(self, role, institutional_id, email, full_name, extra="", department=""):
        """Import/seed only. `extra` is the course (students) or department name
        (staff, stored as a key into departments). A student's department is
        `department` (a name, stored as a key; version 12)."""
        table, key = self.TABLES[role]
        column, value = self._extra_column(role, extra)
        columns, values = [key, "email", "full_name", column], [institutional_id, email,
                                                                 full_name, value]
        if role == "student":
            columns.append("department_id")
            values.append(self._department_id(department))
        return self.conn.execute(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(values))})"
            f" ON CONFLICT({key}) DO NOTHING", values).rowcount

    def _department_id(self, name):
        name = (name or "").strip()
        return DepartmentRepository(self.conn).get_or_create(name) if name else None

    def _extra_column(self, role, extra):
        if role == "student":
            return "course", extra or ""
        return "department_id", self._department_id(extra)

    def update(self, role, institutional_id, email, full_name, extra="", department=None):
        """Correct a record from the institution's export. Returns 'changed',
        'same', or 'conflict' (the new email is already on another record).
        A student's `department` (a name) is only changed when it is given."""
        table, key = self.TABLES[role]
        current = self.get(role, institutional_id)
        same_department = (role != "student" or department is None
                           or current["department"] == (department or "").strip())
        if same_department and (current["email"], current["full_name"],
                                current["extra"]) == (email, full_name, extra or ""):
            return "same"
        if self.conn.execute(f"SELECT 1 FROM {table} WHERE email = ? AND {key} != ?",
                             (email, institutional_id)).fetchone():
            return "conflict"
        column, value = self._extra_column(role, extra)
        self.conn.execute(f"UPDATE {table} SET email = ?, full_name = ?, {column} = ?"
                          f" WHERE {key} = ?", (email, full_name, value, institutional_id))
        if role == "student" and department is not None:
            self.conn.execute(f"UPDATE {table} SET department_id = ? WHERE {key} = ?",
                              (self._department_id(department), institutional_id))
        return "changed"

    def records(self, role, text=None, extra=None, registered=None, restricted=None,
                now_text="", limit=25, offset=0):
        """Directory records with their account (if any) and booking counts, one
        query (no per-row lookups). Counts follow the identity: an account and
        its guest bookings are the same users row. total = every booking made;
        completed = attended or returned; upcoming = confirmed or pending, not
        started. ``extra``: course (students) or department (staff)."""
        _, key = self.TABLES[role]
        table, column = self.VIEWS[role], "extra"
        clauses, params = [], {"now": now_text}
        if text:
            clauses.append(f"(d.full_name LIKE :like OR d.email LIKE :like OR d.{key} LIKE :like)")
            params["like"] = f"%{text.strip()}%"
        if extra:
            clauses.append(f"d.{column} = :extra")
            params["extra"] = extra
        if registered is not None:
            clauses.append("(u.user_id IS NOT NULL AND u.is_guest = 0)" if registered
                           else "(u.user_id IS NULL OR u.is_guest = 1)")
        if restricted is not None:
            clauses.append("d.is_restricted = :restricted")
            params["restricted"] = int(restricted)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        base = f"""FROM {table} d LEFT JOIN users u ON u.{key} = d.{key}
                   LEFT JOIN (SELECT user_id, COUNT(*) AS total_bookings,
                                     SUM(status_id IN (3, 7)) AS completed_bookings,
                                     SUM(status_id IN (1, 5) AND booking_date || 'T' ||
                                         start_time > :now) AS upcoming_bookings
                              FROM bookings GROUP BY user_id) st ON st.user_id = u.user_id"""
        total = self.conn.execute(f"SELECT COUNT(*) {base}{where}", params).fetchone()[0]
        rows = self.conn.execute(
            f"""SELECT d.*,
                       u.user_id, u.is_guest, u.role AS account_role,
                       u.created_at AS account_created_at,
                       COALESCE(st.total_bookings, 0) AS total_bookings,
                       COALESCE(st.completed_bookings, 0) AS completed_bookings,
                       COALESCE(st.upcoming_bookings, 0) AS upcoming_bookings
                {base}{where} ORDER BY d.full_name, d.{key} LIMIT :limit OFFSET :offset""",
            {**params, "limit": limit, "offset": offset}).fetchall()
        return rows, total

    def extras(self, role):
        """The courses (students) or departments (staff) on record, for filters."""
        return [r[0] for r in self.conn.execute(
            f"SELECT DISTINCT extra FROM {self.VIEWS[role]} WHERE extra != '' ORDER BY 1")]

    def set_restricted(self, role, institutional_id, restricted, by=None, until=None):
        """by: 'no_show_rule' (automatic, usually with an ``until`` date) or
        'admin'. Lifting clears all three."""
        table, key = self.TABLES[role]
        self.conn.execute(f"UPDATE {table} SET is_restricted = ?, restricted_by = ?,"
                          f" restricted_until = ? WHERE {key} = ?",
                          (int(restricted), (by or "admin") if restricted else None,
                           until if restricted else None, institutional_id))

    def expired_restrictions(self, today):
        """(role, institutional_id) of automatic restrictions whose end has passed."""
        return [(role, r[0]) for role, (table, key) in self.TABLES.items()
                for r in self.conn.execute(f"SELECT {key} FROM {table} WHERE is_restricted = 1"
                                           " AND restricted_until IS NOT NULL"
                                           " AND restricted_until < ?", (today,))]

    def count(self, role):
        table, _ = self.TABLES[role]
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


class AttendeeRepository:
    def __init__(self, conn):
        self.conn = conn

    def get(self, booking_id, student_number):
        return self.conn.execute(self._SELECT + " WHERE a.booking_id = ?"
                                 " AND a.student_number = ?",
                                 (booking_id, student_number)).fetchone()

    # name and email come from the record, and the account is the one linked to
    # it: none of them is copied onto the place
    _SELECT = ("SELECT a.*, COALESCE(s.email, '') AS student_email,"
               " COALESCE(s.full_name, 'Deleted user') AS student_name, u.user_id"
               " FROM event_attendees a"
               " LEFT JOIN institutional_students s ON s.student_number = a.student_number"
               " LEFT JOIN users u ON u.student_number = a.student_number")

    def add(self, booking_id, student_number):
        return self.conn.execute(
            "INSERT INTO event_attendees (booking_id, student_number) VALUES (?, ?)",
            (booking_id, student_number)).lastrowid

    def set_status(self, attendee_id, status):
        self.conn.execute("UPDATE event_attendees SET status = ?,"
                          " cancelled_at = CASE WHEN ? = 'cancelled'"
                          " THEN strftime('%Y-%m-%dT%H:%M:%SZ', 'now') END,"
                          " updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
                          " WHERE attendee_id = ?", (status, status, attendee_id))

    def set_outcome(self, attendee_id, outcome):
        self.conn.execute("UPDATE event_attendees SET outcome = ?,"
                          " updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
                          " WHERE attendee_id = ?", (outcome, attendee_id))

    def history_for_student(self, student_number):
        """Every event place this student took, with the event (newest first)."""
        return self.conn.execute(
            "SELECT a.*, b.booking_date, b.start_time, b.end_time, b.event_title,"
            " s.name AS event_status, r.name AS resource_name FROM event_attendees a"
            " JOIN bookings b ON b.booking_id = a.booking_id"
            " JOIN booking_statuses s ON s.status_id = b.status_id"
            " JOIN resources r ON r.resource_id = b.resource_id"
            " WHERE a.student_number = ? ORDER BY b.booking_date DESC, b.start_time DESC",
            (student_number,)).fetchall()

    def get_by_id(self, attendee_id):
        return self.conn.execute(self._SELECT + " WHERE a.attendee_id = ?",
                                 (attendee_id,)).fetchone()

    def overlapping(self, user_id, day, start_time, end_time, exclude_attendee=None):
        """This person's confirmed places at events that overlap [start, end) on day.
        The person is matched by account and by student number, so a place taken
        as a guest and one taken with the account are the same person."""
        return self.conn.execute(
            f"""SELECT a.* FROM event_attendees a JOIN bookings b ON b.booking_id = a.booking_id
                WHERE a.status = 'confirmed' AND b.status_id NOT IN {NON_BLOCKING}
                  AND a.student_number = (SELECT student_number FROM users
                                          WHERE user_id = :user)
                  AND b.booking_date = :day AND b.start_time < :end AND b.end_time > :start
                  AND a.attendee_id != :skip""",
            {"user": user_id, "day": day, "start": start_time, "end": end_time,
             "skip": exclude_attendee or -1}).fetchall()

    def upcoming_places(self, student_number, now_text):
        """The student's confirmed places at events that haven't started."""
        return self.conn.execute(
            f"""SELECT a.* FROM event_attendees a JOIN bookings b ON b.booking_id = a.booking_id
                WHERE a.status = 'confirmed' AND b.status_id NOT IN {NON_BLOCKING}
                  AND a.student_number = ? AND b.booking_date || 'T' || b.start_time > ?""",
            (student_number, now_text)).fetchall()

    def confirmed_count(self, booking_id):
        return self.conn.execute("SELECT COUNT(*) FROM event_attendees WHERE booking_id = ?"
                                 " AND status = 'confirmed'", (booking_id,)).fetchone()[0]

    def for_event(self, booking_id):
        return self.conn.execute(self._SELECT + " WHERE a.booking_id = ?"
                                 " ORDER BY a.status, student_name", (booking_id,)).fetchall()

    def places_for_student(self, student_number):
        return self.conn.execute(
            """SELECT b.booking_id, b.booking_date, b.start_time, b.end_time,
                      b.event_title, b.event_description, b.status_id,
                      r.name AS resource_name, r.location, a.status AS place_status, a.outcome
               FROM event_attendees a JOIN bookings b ON b.booking_id = a.booking_id
               JOIN resources r ON r.resource_id = b.resource_id
               WHERE a.student_number = ? ORDER BY b.booking_date DESC, b.start_time DESC""",
            (student_number,)).fetchall()

    def events_for_student(self, student_number):
        """{booking_id: status} of every event this student signed up to."""
        return {r["booking_id"]: r["status"] for r in self.conn.execute(
            "SELECT booking_id, status FROM event_attendees WHERE student_number = ?",
            (student_number,))}

    def cancel_all_for_event(self, booking_id):
        return self.conn.execute(
            "UPDATE event_attendees SET status = 'cancelled',"
            " cancelled_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now'),"
            " updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            " WHERE booking_id = ? AND status = 'confirmed'", (booking_id,)).rowcount


class AppealRepository:
    def __init__(self, conn):
        self.conn = conn

    _SELECT = """SELECT p.*, u.full_name AS reviewer_name FROM no_show_appeals p
                 LEFT JOIN users u ON u.user_id = p.reviewed_by"""

    def add(self, role, institutional_id, reason):
        """The role and ID are the record's: stored as its role-specific key."""
        key = "student_number" if role == "student" else "staff_id"
        return self.conn.execute(
            f"INSERT INTO no_show_appeals ({key}, reason) VALUES (?, ?)",
            (institutional_id, reason)).lastrowid

    def get(self, appeal_id):
        return self.conn.execute(self._SELECT + " WHERE p.appeal_id = ?",
                                 (appeal_id,)).fetchone()

    def for_identity(self, role, institutional_id):
        return self.conn.execute(self._SELECT + f" WHERE p.{_record_column(role)} = ?"
                                 " ORDER BY p.appeal_id DESC", (institutional_id,)).fetchall()

    def list_with_context(self, status=None):
        """Appeals with what a reviewer needs on one row: the person, their
        current no-show count and restriction, and how many appeals came before."""
        sql = """SELECT p.*, r.full_name AS reviewer_name,
                        COALESCE(s.full_name, f.full_name) AS applicant_name,
                        COALESCE(s.no_show_count, f.no_show_count) AS current_no_shows,
                        COALESCE(s.is_restricted, f.is_restricted) AS is_restricted,
                        acc.user_id AS applicant_user_id,
                        (SELECT COUNT(*) FROM no_show_appeals q
                         WHERE q.applicant_role = p.applicant_role
                           AND q.institutional_id = p.institutional_id
                           AND q.appeal_id < p.appeal_id) AS earlier_appeals
                 FROM no_show_appeals p
                 LEFT JOIN users r ON r.user_id = p.reviewed_by
                 LEFT JOIN student_records s ON s.student_number = p.student_number
                 LEFT JOIN staff_records f ON f.staff_id = p.staff_id
                 LEFT JOIN users acc ON acc.student_number = p.student_number
                                     OR acc.staff_id = p.staff_id"""
        if status:
            return self.conn.execute(sql + " WHERE p.status = ? ORDER BY p.appeal_id DESC",
                                     (status,)).fetchall()
        return self.conn.execute(sql + " ORDER BY p.status != 'pending', p.appeal_id DESC"
                                 ).fetchall()

    def list(self, status=None):
        if status:
            return self.conn.execute(self._SELECT + " WHERE p.status = ? ORDER BY p.appeal_id",
                                     (status,)).fetchall()
        return self.conn.execute(self._SELECT + " ORDER BY p.appeal_id DESC").fetchall()

    def decide(self, appeal_id, status, notes, reviewer_id, at):
        """Only a pending appeal can be decided (the WHERE makes it race-safe)."""
        return self.conn.execute(
            "UPDATE no_show_appeals SET status = ?, admin_notes = ?, reviewed_by = ?,"
            " reviewed_at = ? WHERE appeal_id = ? AND status = 'pending'",
            (status, notes, reviewer_id, at, appeal_id)).rowcount

    def delete_for_identity(self, role, institutional_id):
        self.conn.execute(f"DELETE FROM no_show_appeals WHERE {_record_column(role)} = ?",
                          (institutional_id,))


def _record_column(role):
    """The foreign-key column that holds a record of this role (indexed)."""
    return {"student": "student_number", "staff": "staff_id"}[role]


# What a no-show was for: the foreign-key column for each kind of source (v12)
_SOURCE_COLUMN = {"booking": "booking_id", "attendee": "attendee_id"}


class NoShowRepository:
    """no_show_events: at most one per missed booking / event place (UNIQUE source).
    The source is a foreign key: booking_id, or attendee_id for an event place."""

    def __init__(self, conn):
        self.conn = conn

    def add(self, user_id, role, institutional_id, source_type, source_id, reason=""):
        """True if this source was not penalised before."""
        column = _SOURCE_COLUMN[source_type]
        return self.conn.execute(
            "INSERT OR IGNORE INTO no_show_events (user_id, student_number, staff_id,"
            f" {column}, reason) VALUES (?, ?, ?, ?, ?)",
            (user_id, institutional_id if role == "student" else None,
             institutional_id if role == "staff" else None, source_id,
             reason)).rowcount == 1

    def void(self, source_type, source_id):
        """A corrected outcome: the penalty stops counting (the row stays)."""
        return self.conn.execute(
            "UPDATE no_show_events SET voided_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            f" WHERE {_SOURCE_COLUMN[source_type]} = ? AND voided_at IS NULL",
            (source_id,)).rowcount

    def unvoid(self, source_type, source_id):
        """Marked absent again after a correction: the same penalty counts again."""
        return self.conn.execute(
            f"UPDATE no_show_events SET voided_at = NULL WHERE {_SOURCE_COLUMN[source_type]} = ?"
            " AND voided_at IS NOT NULL AND forgiven_at IS NULL",
            (source_id,)).rowcount

    def forgive(self, user_id, role=None, institutional_id=None):
        """An approved appeal / admin forgiveness: every active penalty stops counting."""
        record = (f" OR {_record_column(role)} = :key" if role and institutional_id else "")
        return self.conn.execute(
            "UPDATE no_show_events SET forgiven_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            " WHERE voided_at IS NULL AND forgiven_at IS NULL"
            f" AND (user_id = :user{record})",
            {"user": user_id, "key": institutional_id}).rowcount

    def active_days(self, user_id, role=None, institutional_id=None):
        """How many different days this person's counted no-shows fell on (the
        day of the missed booking or event). The no-show rule bans on 2."""
        who = (f"e.{_record_column(role)} = :key" if role and institutional_id
               else "e.user_id = :user")
        return self.conn.execute(
            f"""SELECT COUNT(DISTINCT COALESCE(b.booking_date, eb.booking_date))
                FROM no_show_events e
                LEFT JOIN bookings b ON b.booking_id = e.booking_id
                LEFT JOIN event_attendees a ON a.attendee_id = e.attendee_id
                LEFT JOIN bookings eb ON eb.booking_id = a.booking_id
                WHERE e.voided_at IS NULL AND e.forgiven_at IS NULL AND {who}""",
            {"role": role, "key": institutional_id, "user": user_id}).fetchone()[0]

    def latest_active_at(self, user_id):
        """When the person's most recent counted no-show was recorded (or None)."""
        return self.conn.execute(
            "SELECT MAX(created_at) FROM no_show_events WHERE user_id = ? AND voided_at IS NULL"
            " AND forgiven_at IS NULL", (user_id,)).fetchone()[0]

    def active_for_user(self, user_id):
        return self.conn.execute(
            "SELECT COUNT(*) FROM no_show_events WHERE user_id = ? AND voided_at IS NULL"
            " AND forgiven_at IS NULL", (user_id,)).fetchone()[0]

    def history(self, user_id=None, role=None, institutional_id=None):
        record = (f" OR {_record_column(role)} = :key" if role and institutional_id else "")
        return self.conn.execute(
            f"SELECT * FROM no_show_events WHERE user_id = :user{record}"
            " ORDER BY no_show_id DESC", {"user": user_id, "key": institutional_id}).fetchall()

    def delete_for_identity(self, user_id, role=None, institutional_id=None):
        """Account erasure: the person's no-shows go (their bookings are anonymous)."""
        self.conn.execute("DELETE FROM no_show_events WHERE user_id = ?", (user_id,))
        if role and institutional_id:
            self.conn.execute(f"DELETE FROM no_show_events WHERE {_record_column(role)} = ?",
                              (institutional_id,))


class ExtensionRepository:
    """loan_extensions: requests to keep a device longer."""

    _SELECT = """SELECT x.*, r.full_name AS reviewer_name FROM loan_extensions x
                 LEFT JOIN users r ON r.user_id = x.reviewed_by"""

    def __init__(self, conn):
        self.conn = conn

    def add(self, booking_id, requested_by, kind, requested_until, end_condition, reason,
            previous_until):
        return self.conn.execute(
            "INSERT INTO loan_extensions (booking_id, requested_by, kind, requested_until,"
            " end_condition, reason, previous_until) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (booking_id, requested_by, kind, requested_until, end_condition, reason,
             previous_until)).lastrowid

    def get(self, extension_id):
        return self.conn.execute(self._SELECT + " WHERE x.extension_id = ?",
                                 (extension_id,)).fetchone()

    def pending_for(self, booking_id):
        return self.conn.execute(self._SELECT + " WHERE x.booking_id = ? AND x.status ="
                                 " 'pending'", (booking_id,)).fetchone()

    def for_booking(self, booking_id):
        return self.conn.execute(self._SELECT + " WHERE x.booking_id = ?"
                                 " ORDER BY x.extension_id DESC", (booking_id,)).fetchall()

    def list(self, status=None):
        where, params = ("", ()) if not status else (" WHERE x.status = ?", (status,))
        return self.conn.execute(self._SELECT + where + " ORDER BY x.extension_id DESC",
                                 params).fetchall()

    def decide(self, extension_id, status, reviewer_id, notes, at):
        return self.conn.execute(
            "UPDATE loan_extensions SET status = ?, reviewed_by = ?, admin_notes = ?,"
            " reviewed_at = ? WHERE extension_id = ? AND status = 'pending'",
            (status, reviewer_id, notes, at, extension_id)).rowcount

    def withdraw(self, booking_id):
        return self.conn.execute("UPDATE loan_extensions SET status = 'withdrawn'"
                                 " WHERE booking_id = ? AND status = 'pending'",
                                 (booking_id,)).rowcount

