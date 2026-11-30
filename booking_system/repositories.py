"""Data-access layer: one repository class per table group.

Repositories contain SQL only - no business rules - and never commit. A
single statement commits on its own (autocommit); services group several
statements with ``db.transaction`` so they succeed or fail together.
Every query uses ``?`` placeholders, so user input is never run as SQL.
"""

import secrets

from .db import Status

BOOKING_SELECT = """
    SELECT b.booking_id, b.user_id, b.resource_id, b.booking_date, b.start_time,
           b.end_time, b.status_id, s.name AS status, b.reason, b.attendees,
           b.created_at, b.updated_at, b.manage_token, b.series_id, b.checked_in_at,
           b.reminder_sent_at, b.created_by,
           u.university_id, u.full_name, u.email, u.course, u.is_guest, u.role AS user_role,
           u.department_id AS user_department_id, ud.name AS user_department,
           r.name AS resource_name, r.location, r.capacity, r.department_id AS resource_department_id,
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
               role="student", department_id=None, course=None, is_guest=False):
        return self.conn.execute(
            "INSERT INTO users (university_id, full_name, email, password_hash, role,"
            " department_id, course, is_guest) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (university_id, full_name, email, password_hash, role, department_id, course,
             int(is_guest)),
        ).lastrowid

    def get(self, user_id):
        return self.conn.execute(self._SELECT + " WHERE u.user_id = ?", (user_id,)).fetchone()

    def get_by_email(self, email):
        return self.conn.execute(self._SELECT + " WHERE u.email = ?", (email,)).fetchone()

    def get_by_university_id(self, university_id):
        return self.conn.execute(self._SELECT + " WHERE u.university_id = ?",
                                 (university_id,)).fetchone()

    def find_by_email_or_id(self, email, university_id):
        return self.conn.execute(
            self._SELECT + " WHERE u.email = ? OR u.university_id = ?",
            (email, university_id)).fetchall()

    def upgrade_guest(self, user_id, full_name, password_hash, department_id, course):
        """Turn a guest record into a full account, keeping its bookings."""
        self.conn.execute(
            "UPDATE users SET full_name = ?, password_hash = ?, department_id = ?,"
            " course = ?, is_guest = 0 WHERE user_id = ?",
            (full_name, password_hash, department_id, course, user_id))

    def search(self, text="", role=None, limit=200):
        like = f"%{(text or '').strip()}%"
        sql = self._SELECT + """
            WHERE (u.full_name LIKE ? OR u.email LIKE ? OR u.university_id LIKE ?)
              AND u.anonymised_at IS NULL"""
        params = [like, like, like]
        if role:
            sql += " AND u.role = ?"
            params.append(role)
        sql += " ORDER BY u.full_name LIMIT ?"
        params.append(limit)
        return self.conn.execute(sql, params).fetchall()

    def update_profile(self, user_id, full_name, department_id, course):
        self.conn.execute(
            "UPDATE users SET full_name = ?, department_id = ?, course = ? WHERE user_id = ?",
            (full_name, department_id, course, user_id))

    def update_identity(self, user_id, full_name, email, university_id, department_id, course):
        """Admin-only: also changes the email and University ID."""
        self.conn.execute(
            "UPDATE users SET full_name = ?, email = ?, university_id = ?, department_id = ?,"
            " course = ? WHERE user_id = ?",
            (full_name, email, university_id, department_id, course, user_id))

    def set_university_id(self, user_id, university_id):
        self.conn.execute("UPDATE users SET university_id = ? WHERE user_id = ?",
                          (university_id, user_id))

    def set_password_hash(self, user_id, password_hash):
        """Changing the password also ends every other session."""
        self.conn.execute("UPDATE users SET password_hash = ?, session_version ="
                          " session_version + 1 WHERE user_id = ?", (password_hash, user_id))

    def bump_session_version(self, user_id):
        self.conn.execute("UPDATE users SET session_version = session_version + 1"
                          " WHERE user_id = ?", (user_id,))

    def set_role(self, user_id, role):
        self.conn.execute("UPDATE users SET role = ?, session_version = session_version + 1"
                          " WHERE user_id = ?", (role, user_id))

    def set_mfa(self, user_id, secret, enabled):
        self.conn.execute("UPDATE users SET mfa_secret = ?, mfa_enabled = ?,"
                          " session_version = session_version + 1 WHERE user_id = ?",
                          (secret, int(enabled), user_id))

    def set_pending_mfa_secret(self, user_id, secret):
        self.conn.execute("UPDATE users SET mfa_secret = ? WHERE user_id = ? AND mfa_enabled = 0",
                          (secret, user_id))

    def set_suspension(self, user_id, until, reason):
        self.conn.execute("UPDATE users SET suspended_until = ?, suspension_reason = ?"
                          " WHERE user_id = ?", (until, reason, user_id))

    def reset_no_shows(self, user_id, at):
        self.conn.execute("UPDATE users SET no_show_reset_at = ? WHERE user_id = ?", (at, user_id))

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
            " '@invalid', university_id = 'ANON' || user_id, password_hash = '', course = NULL,"
            " mfa_secret = NULL, mfa_enabled = 0, is_guest = 0, anonymised_at = ?,"
            " session_version = session_version + 1 WHERE user_id = ?", (at, user_id))
        self.conn.execute("DELETE FROM notifications WHERE user_id = ?", (user_id,))
        self.conn.execute("UPDATE waitlist SET status = 'left' WHERE user_id = ?"
                          " AND status = 'waiting'", (user_id,))

    def delete(self, user_id):
        """Hard delete. The database refuses this if the person has bookings."""
        self.conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))

    def booking_count(self, user_id):
        return self.conn.execute("SELECT COUNT(*) FROM bookings WHERE user_id = ?",
                                 (user_id,)).fetchone()[0]

    def count_admins(self):
        return self.conn.execute(
            "SELECT COUNT(*) FROM users WHERE role = 'admin' AND anonymised_at IS NULL"
        ).fetchone()[0]

    def inactive_since(self, cutoff_date):
        """People (not admins) with no booking on or after cutoff and not
        created after it: candidates for the data-retention job."""
        return self.conn.execute(
            """SELECT u.user_id FROM users u
               WHERE u.anonymised_at IS NULL AND u.role != 'admin'
                 AND date(u.created_at) < ?
                 AND (u.last_login_at IS NULL OR date(u.last_login_at) < ?)
                 AND NOT EXISTS (SELECT 1 FROM bookings b WHERE b.user_id = u.user_id
                                 AND b.booking_date >= ?)""",
            (cutoff_date, cutoff_date, cutoff_date)).fetchall()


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
        return self.conn.execute(
            "SELECT type_id, name FROM resource_types ORDER BY type_id").fetchall()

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
            self._SELECT + where + " ORDER BY t.type_id, r.name", params).fetchall()

    def get(self, resource_id):
        return self.conn.execute(
            self._SELECT + " WHERE r.resource_id = ?", (resource_id,)).fetchone()

    def create(self, name, type_id, location="", capacity=1, accessible=True,
               department_id=None, active=True):
        return self.conn.execute(
            "INSERT INTO resources (name, type_id, location, capacity, accessible,"
            " department_id, active) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, type_id, location, capacity, int(accessible), department_id, int(active)),
        ).lastrowid

    def update(self, resource_id, name, type_id, location, capacity, accessible,
               department_id, active):
        self.conn.execute(
            "UPDATE resources SET name = ?, type_id = ?, location = ?, capacity = ?,"
            " accessible = ?, department_id = ?, active = ? WHERE resource_id = ?",
            (name, type_id, location, capacity, int(accessible), department_id,
             int(active), resource_id),
        )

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
               created_by=None, checked_in_at=None):
        return self.conn.execute(
            "INSERT INTO bookings (user_id, resource_id, booking_date, start_time,"
            " end_time, reason, attendees, status_id, manage_token, series_id, created_by,"
            " checked_in_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, resource_id, booking_date, start_time, end_time, reason,
             attendees, status_id, secrets.token_urlsafe(16), series_id, created_by,
             checked_in_at),
        ).lastrowid

    def get(self, booking_id):
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.booking_id = ?", (booking_id,)).fetchone()

    _UPDATABLE = {"resource_id", "booking_date", "start_time", "end_time", "status_id",
                  "reason", "attendees", "checked_in_at", "reminder_sent_at"}

    def update(self, booking_id, **fields):
        bad = set(fields) - self._UPDATABLE
        if bad:
            raise ValueError(f"Cannot update fields: {', '.join(sorted(bad))}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)  # names are whitelisted
        self.conn.execute(
            f"UPDATE bookings SET {assignments}, updated_at = datetime('now')"
            " WHERE booking_id = ?",
            (*fields.values(), booking_id),
        )

    def get_by_token(self, token):
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.manage_token = ?", (token,)).fetchone()

    def delete(self, booking_id):
        self.conn.execute("DELETE FROM bookings WHERE booking_id = ?", (booking_id,))

    def overlapping(self, resource_id, booking_date, start_time, end_time, exclude_id=None):
        """Active bookings on this resource whose time range overlaps [start, end).

        Two ranges overlap when each one starts before the other ends.
        """
        return self.conn.execute(
            BOOKING_SELECT + """
            WHERE b.resource_id = ? AND b.booking_date = ?
              AND b.start_time < ? AND b.end_time > ?
              AND b.status_id != ? AND b.booking_id != ?""",
            (resource_id, booking_date, end_time, start_time,
             Status.CANCELLED, exclude_id or -1),
        ).fetchall()

    def user_overlapping(self, user_id, booking_date, start_time, end_time, exclude_id=None):
        """Active bookings by the same person that overlap (double-booking themselves)."""
        return self.conn.execute(
            BOOKING_SELECT + """
            WHERE b.user_id = ? AND b.booking_date = ?
              AND b.start_time < ? AND b.end_time > ?
              AND b.status_id != ? AND b.booking_id != ?""",
            (user_id, booking_date, end_time, start_time,
             Status.CANCELLED, exclude_id or -1),
        ).fetchall()

    def count_upcoming_for_user(self, user_id, from_date, from_time="00:00", exclude_id=None):
        """Confirmed bookings that haven't ended yet."""
        return self.conn.execute(
            "SELECT COUNT(*) FROM bookings WHERE user_id = ? AND status_id = ?"
            " AND (booking_date > ? OR (booking_date = ? AND end_time > ?))"
            " AND booking_id != ?",
            (user_id, Status.CONFIRMED, from_date, from_date, from_time, exclude_id or -1),
        ).fetchone()[0]

    def for_resource_on(self, resource_id, booking_date):
        return self.conn.execute(
            BOOKING_SELECT + """
            WHERE b.resource_id = ? AND b.booking_date = ? AND b.status_id != ?
            ORDER BY b.start_time""",
            (resource_id, booking_date, Status.CANCELLED),
        ).fetchall()

    def active_on(self, booking_date):
        """(resource_id, start, end) of every non-cancelled booking that day."""
        return self.conn.execute(
            "SELECT resource_id, start_time, end_time FROM bookings"
            " WHERE booking_date = ? AND status_id != ?",
            (booking_date, Status.CANCELLED)).fetchall()

    def for_user(self, user_id, from_date=None):
        sql = BOOKING_SELECT + " WHERE b.user_id = ?"
        params = [user_id]
        if from_date:
            sql += " AND b.booking_date >= ?"
            params.append(from_date)
        sql += " ORDER BY b.booking_date, b.start_time"
        return self.conn.execute(sql, params).fetchall()

    def no_show_dates(self, user_id, since_date, reset_at=None):
        """Dates of this person's no-shows on or after since_date (newest first),
        ignoring any an admin has forgiven (before reset_at)."""
        sql = ("SELECT booking_date FROM bookings WHERE user_id = ? AND status_id = ?"
               " AND booking_date >= ?")
        params = [user_id, Status.NO_SHOW, since_date]
        if reset_at:
            sql += " AND (booking_date || 'T' || start_time) > ?"
            params.append(reset_at)
        return [r[0] for r in self.conn.execute(sql + " ORDER BY booking_date DESC", params)]

    def status_counts_for_user(self, user_id):
        rows = self.conn.execute(
            "SELECT s.name, COUNT(b.booking_id) FROM booking_statuses s LEFT JOIN bookings b"
            " ON b.status_id = s.status_id AND b.user_id = ? GROUP BY s.status_id"
            " ORDER BY s.status_id", (user_id,))
        return {name: count for name, count in rows}

    def search(self, text=None, type_id=None, resource_id=None, status_id=None,
               date_from=None, date_to=None, department_id=None, user_id=None,
               resource_department_id=None, series_id=None,
               limit=50, offset=0, order="newest"):
        """Filter bookings. Returns (rows, total_matching)."""
        clauses, params = [], []
        if text:
            like = f"%{text.strip()}%"
            clauses.append("(u.full_name LIKE ? OR u.university_id LIKE ? OR"
                           " r.name LIKE ? OR CAST(b.booking_id AS TEXT) = ?)")
            params += [like, like, like, text.strip().lstrip("#")]
        for column, value in (("r.type_id", type_id), ("b.resource_id", resource_id),
                              ("b.status_id", status_id), ("u.department_id", department_id),
                              ("b.user_id", user_id), ("b.series_id", series_id),
                              ("r.department_id", resource_department_id)):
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

    def reasons(self):
        return [r[0] for r in self.conn.execute("SELECT name FROM booking_reasons ORDER BY rowid")]

    def mark_past_completed(self, today):
        """Mark every confirmed booking before `today` Completed (used only when
        check-in is switched off; otherwise housekeeping decides attendance)."""
        return self.conn.execute(
            "UPDATE bookings SET status_id = ?, updated_at = datetime('now')"
            " WHERE status_id = ? AND booking_date < ?",
            (Status.COMPLETED, Status.CONFIRMED, today)).rowcount

    def confirmed_started_before(self, date_text, time_text):
        """Confirmed bookings that started at or before the given moment."""
        return self.conn.execute(
            BOOKING_SELECT + """
            WHERE b.status_id = ? AND (b.booking_date < ? OR
                  (b.booking_date = ? AND b.start_time <= ?))""",
            (Status.CONFIRMED, date_text, date_text, time_text)).fetchall()

    def due_reminders(self, now_date, now_time, until_date, until_time):
        return self.conn.execute(
            BOOKING_SELECT + """
            WHERE b.status_id = ? AND b.reminder_sent_at IS NULL
              AND (b.booking_date || 'T' || b.start_time) > ?
              AND (b.booking_date || 'T' || b.start_time) <= ?""",
            (Status.CONFIRMED, f"{now_date}T{now_time}", f"{until_date}T{until_time}")).fetchall()

    def confirmed_on(self, booking_date, resource_id=None, start_time=None, end_time=None):
        sql = BOOKING_SELECT + " WHERE b.status_id = ? AND b.booking_date = ?"
        params = [Status.CONFIRMED, booking_date]
        if resource_id:
            sql += " AND b.resource_id = ?"
            params.append(resource_id)
        if start_time and end_time:
            sql += " AND b.start_time < ? AND b.end_time > ?"
            params += [end_time, start_time]
        return self.conn.execute(sql + " ORDER BY b.start_time", params).fetchall()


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

    # per-resource hours ------------------------------------------------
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
        row = self.conn.execute(
            "SELECT MIN(open_time), MAX(close_time) FROM resource_hours"
            " WHERE day_of_week = ? AND is_closed = 0", (day_of_week,)).fetchone()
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

    def get_closure(self, closure_id):
        return self.conn.execute("SELECT * FROM closures WHERE closure_id = ?",
                                 (closure_id,)).fetchone()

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


class EventRepository:
    """Audit trail of everything that happens to bookings."""

    def __init__(self, conn):
        self.conn = conn

    def add(self, booking_id, actor_id, action, details=""):
        self.conn.execute(
            "INSERT INTO booking_events (booking_id, actor_id, action, details)"
            " VALUES (?, ?, ?, ?)", (booking_id, actor_id, action, details))

    def for_booking(self, booking_id):
        return self.conn.execute(
            """SELECT e.*, u.full_name AS actor_name, u.role AS actor_role
               FROM booking_events e LEFT JOIN users u ON u.user_id = e.actor_id
               WHERE e.booking_id = ? ORDER BY e.event_id""", (booking_id,)).fetchall()

    def recent(self, limit=100, action=None, actor_id=None):
        sql = """SELECT e.*, u.full_name AS actor_name, u.role AS actor_role
                 FROM booking_events e LEFT JOIN users u ON u.user_id = e.actor_id"""
        clauses, params = [], []
        if action:
            clauses.append("e.action = ?")
            params.append(action)
        if actor_id:
            clauses.append("e.actor_id = ?")
            params.append(actor_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        return self.conn.execute(sql + " ORDER BY e.event_id DESC LIMIT ?",
                                 params + [limit]).fetchall()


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
        self.conn.execute("UPDATE notifications SET read_at = datetime('now')"
                          " WHERE user_id = ? AND read_at IS NULL", (user_id,))

    def delete_read_before(self, cutoff):
        return self.conn.execute("DELETE FROM notifications WHERE read_at IS NOT NULL"
                                 " AND read_at < ?", (cutoff,)).rowcount


class EmailRepository:
    def __init__(self, conn):
        self.conn = conn

    def queue(self, to_address, subject, body):
        return self.conn.execute(
            "INSERT INTO emails (to_address, subject, body) VALUES (?, ?, ?)",
            (to_address, subject, body)).lastrowid

    def unsent(self, max_attempts=5, limit=50):
        return self.conn.execute(
            "SELECT * FROM emails WHERE sent_at IS NULL AND attempts < ? ORDER BY email_id"
            " LIMIT ?", (max_attempts, limit)).fetchall()

    def mark_sent(self, email_id):
        self.conn.execute("UPDATE emails SET sent_at = datetime('now'), attempts = attempts + 1"
                          " WHERE email_id = ?", (email_id,))

    def mark_failed(self, email_id, error):
        self.conn.execute("UPDATE emails SET attempts = attempts + 1, last_error = ?"
                          " WHERE email_id = ?", (str(error)[:500], email_id))

    def delete_to(self, to_address):
        """Right to erasure: emails keep the address and the person's name."""
        return self.conn.execute("DELETE FROM emails WHERE to_address = ?",
                                 (to_address,)).rowcount

    def delete_sent_before(self, cutoff):
        return self.conn.execute("DELETE FROM emails WHERE sent_at IS NOT NULL AND sent_at < ?",
                                 (cutoff,)).rowcount

    def recent(self, limit=100):
        return self.conn.execute("SELECT * FROM emails ORDER BY email_id DESC LIMIT ?",
                                 (limit,)).fetchall()

    def latest_to(self, to_address):
        return self.conn.execute("SELECT * FROM emails WHERE to_address = ?"
                                 " ORDER BY email_id DESC LIMIT 1", (to_address,)).fetchone()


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

    def failures_since(self, email, since):
        """Failed attempts for this email since `since` and since the last success."""
        return self.conn.execute(
            """SELECT COUNT(*) FROM login_attempts WHERE email = ? AND success = 0
               AND created_at >= ? AND created_at > IFNULL(
                   (SELECT MAX(created_at) FROM login_attempts WHERE email = ? AND success = 1),
                   '')""", (email, since, email)).fetchone()[0]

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

    def add(self, email, purpose, code_hash, expires_at, created_at, payload=None):
        self.conn.execute("UPDATE verification_codes SET used_at = 'superseded'"
                          " WHERE email = ? AND purpose = ? AND used_at IS NULL", (email, purpose))
        return self.conn.execute(
            "INSERT INTO verification_codes (email, purpose, code_hash, expires_at, created_at,"
            " payload) VALUES (?, ?, ?, ?, ?, ?)",
            (email, purpose, code_hash, expires_at, created_at, payload)).lastrowid

    def sent_since(self, email, purpose, since):
        """How many codes (or 'you already have an account' notices) went out recently."""
        return self.conn.execute(
            "SELECT COUNT(*) FROM verification_codes WHERE email = ? AND purpose = ?"
            " AND created_at >= ?", (email, purpose, since)).fetchone()[0]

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
        self.conn.execute("UPDATE verification_codes SET used_at = ? WHERE code_id = ?",
                          (at, code_id))

    def delete_expired(self, now):
        return self.conn.execute("DELETE FROM verification_codes WHERE expires_at < ?",
                                 (now,)).rowcount


class FormTokenRepository:
    def __init__(self, conn):
        self.conn = conn

    def result_for(self, token):
        row = self.conn.execute("SELECT result_url FROM form_tokens WHERE token = ?",
                                (token,)).fetchone()
        return row[0] if row else None

    def record(self, token, result_url):
        self.conn.execute("INSERT INTO form_tokens (token, result_url) VALUES (?, ?)",
                          (token, result_url))

    def delete_before(self, cutoff):
        return self.conn.execute("DELETE FROM form_tokens WHERE created_at < ?",
                                 (cutoff,)).rowcount
