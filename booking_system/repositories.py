"""Data-access layer: one repository class per aggregate.

Repositories contain SQL only - no business rules. Every query uses
parameter placeholders (?) so user input can never be executed as SQL.
"""

import secrets

from .db import Status

BOOKING_SELECT = """
    SELECT b.booking_id, b.user_id, b.resource_id, b.booking_date, b.start_time,
           b.end_time, b.status_id, s.name AS status, b.reason, b.attendees,
           b.created_at, b.updated_at, b.manage_token,
           u.university_id, u.full_name, u.email, u.course, u.is_guest,
           ud.name AS user_department,
           r.name AS resource_name, r.location, r.capacity,
           t.name AS resource_type, t.type_id
    FROM bookings b
    JOIN users u ON u.user_id = b.user_id
    LEFT JOIN departments ud ON ud.department_id = u.department_id
    JOIN resources r ON r.resource_id = b.resource_id
    JOIN resource_types t ON t.type_id = r.type_id
    JOIN booking_statuses s ON s.status_id = b.status_id
"""


class DepartmentRepository:
    def __init__(self, conn):
        self.conn = conn

    def list(self):
        return self.conn.execute(
            "SELECT department_id, name FROM departments ORDER BY name").fetchall()

    def get_or_create(self, name):
        row = self.conn.execute(
            "SELECT department_id FROM departments WHERE name = ?", (name,)).fetchone()
        if row:
            return row["department_id"]
        cur = self.conn.execute("INSERT INTO departments (name) VALUES (?)", (name,))
        self.conn.commit()
        return cur.lastrowid


class UserRepository:
    def __init__(self, conn):
        self.conn = conn

    _SELECT = """
        SELECT u.*, d.name AS department
        FROM users u LEFT JOIN departments d ON d.department_id = u.department_id
    """

    def create(self, university_id, full_name, email, password_hash,
               role="student", department_id=None, course=None, is_guest=False):
        cur = self.conn.execute(
            "INSERT INTO users (university_id, full_name, email, password_hash, role,"
            " department_id, course, is_guest) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (university_id, full_name, email, password_hash, role, department_id, course,
             int(is_guest)),
        )
        self.conn.commit()
        return cur.lastrowid

    def get(self, user_id):
        return self.conn.execute(self._SELECT + " WHERE u.user_id = ?", (user_id,)).fetchone()

    def get_by_email(self, email):
        return self.conn.execute(self._SELECT + " WHERE u.email = ?", (email,)).fetchone()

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
        self.conn.commit()

    def exists(self, email=None, university_id=None):
        row = self.conn.execute(
            "SELECT 1 FROM users WHERE email = ? OR university_id = ?",
            (email, university_id)).fetchone()
        return row is not None

    def search(self, text=""):
        like = f"%{text.strip()}%"
        return self.conn.execute(
            self._SELECT + """
            WHERE u.full_name LIKE ? OR u.email LIKE ? OR u.university_id LIKE ?
            ORDER BY u.full_name LIMIT 200""",
            (like, like, like)).fetchall()

    def update_profile(self, user_id, full_name, department_id, course):
        self.conn.execute(
            "UPDATE users SET full_name = ?, department_id = ?, course = ? WHERE user_id = ?",
            (full_name, department_id, course, user_id))
        self.conn.commit()

    def set_password_hash(self, user_id, password_hash):
        self.conn.execute("UPDATE users SET password_hash = ? WHERE user_id = ?",
                          (password_hash, user_id))
        self.conn.commit()

    def set_role(self, user_id, role):
        self.conn.execute("UPDATE users SET role = ? WHERE user_id = ?", (role, user_id))
        self.conn.commit()

    def delete(self, user_id):
        """Delete a user and (via ON DELETE CASCADE) all their bookings."""
        self.conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        self.conn.commit()

    def count_admins(self):
        return self.conn.execute(
            "SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0]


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

    def list(self, type_id=None, active_only=False, accessible_only=False, min_capacity=None):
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
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.conn.execute(
            self._SELECT + where + " ORDER BY t.type_id, r.name", params).fetchall()

    def get(self, resource_id):
        return self.conn.execute(
            self._SELECT + " WHERE r.resource_id = ?", (resource_id,)).fetchone()

    def create(self, name, type_id, location="", capacity=1, accessible=True,
               department_id=None, active=True):
        cur = self.conn.execute(
            "INSERT INTO resources (name, type_id, location, capacity, accessible,"
            " department_id, active) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, type_id, location, capacity, int(accessible), department_id, int(active)),
        )
        self.conn.commit()
        return cur.lastrowid

    def update(self, resource_id, name, type_id, location, capacity, accessible,
               department_id, active):
        self.conn.execute(
            "UPDATE resources SET name = ?, type_id = ?, location = ?, capacity = ?,"
            " accessible = ?, department_id = ?, active = ? WHERE resource_id = ?",
            (name, type_id, location, capacity, int(accessible), department_id,
             int(active), resource_id),
        )
        self.conn.commit()

    def booking_count(self, resource_id):
        return self.conn.execute(
            "SELECT COUNT(*) FROM bookings WHERE resource_id = ?", (resource_id,)).fetchone()[0]

    def delete(self, resource_id):
        self.conn.execute("DELETE FROM resources WHERE resource_id = ?", (resource_id,))
        self.conn.commit()


class BookingRepository:
    def __init__(self, conn):
        self.conn = conn

    def create(self, user_id, resource_id, booking_date, start_time, end_time,
               reason, attendees=1, status_id=Status.CONFIRMED):
        cur = self.conn.execute(
            "INSERT INTO bookings (user_id, resource_id, booking_date, start_time,"
            " end_time, reason, attendees, status_id, manage_token)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, resource_id, booking_date, start_time, end_time, reason,
             attendees, status_id, secrets.token_urlsafe(16)),
        )
        self.conn.commit()
        return cur.lastrowid

    def get(self, booking_id):
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.booking_id = ?", (booking_id,)).fetchone()

    def update(self, booking_id, **fields):
        allowed = {"resource_id", "booking_date", "start_time", "end_time",
                   "status_id", "reason", "attendees"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"Cannot update fields: {', '.join(sorted(bad))}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        self.conn.execute(
            f"UPDATE bookings SET {assignments}, updated_at = datetime('now')"
            " WHERE booking_id = ?",
            (*fields.values(), booking_id),
        )
        self.conn.commit()

    def get_by_token(self, token):
        return self.conn.execute(
            BOOKING_SELECT + " WHERE b.manage_token = ?", (token,)).fetchone()

    def delete(self, booking_id):
        self.conn.execute("DELETE FROM bookings WHERE booking_id = ?", (booking_id,))
        self.conn.commit()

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

    def count_upcoming_for_user(self, user_id, from_date, exclude_id=None):
        return self.conn.execute(
            "SELECT COUNT(*) FROM bookings WHERE user_id = ? AND booking_date >= ?"
            " AND status_id = ? AND booking_id != ?",
            (user_id, from_date, Status.CONFIRMED, exclude_id or -1),
        ).fetchone()[0]

    def for_resource_on(self, resource_id, booking_date):
        return self.conn.execute(
            BOOKING_SELECT + """
            WHERE b.resource_id = ? AND b.booking_date = ? AND b.status_id != ?
            ORDER BY b.start_time""",
            (resource_id, booking_date, Status.CANCELLED),
        ).fetchall()

    def for_user(self, user_id, from_date=None):
        sql = BOOKING_SELECT + " WHERE b.user_id = ?"
        params = [user_id]
        if from_date:
            sql += " AND b.booking_date >= ?"
            params.append(from_date)
        sql += " ORDER BY b.booking_date, b.start_time"
        return self.conn.execute(sql, params).fetchall()

    def search(self, text=None, type_id=None, resource_id=None, status_id=None,
               date_from=None, date_to=None, department_id=None,
               limit=50, offset=0, order="b.booking_date DESC, b.start_time DESC"):
        """Filter bookings. Returns (rows, total_matching)."""
        clauses, params = [], []
        if text:
            like = f"%{text.strip()}%"
            clauses.append("(u.full_name LIKE ? OR u.university_id LIKE ? OR"
                           " r.name LIKE ? OR CAST(b.booking_id AS TEXT) = ?)")
            params += [like, like, like, text.strip()]
        if type_id:
            clauses.append("r.type_id = ?")
            params.append(type_id)
        if resource_id:
            clauses.append("b.resource_id = ?")
            params.append(resource_id)
        if status_id:
            clauses.append("b.status_id = ?")
            params.append(status_id)
        if date_from:
            clauses.append("b.booking_date >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("b.booking_date <= ?")
            params.append(date_to)
        if department_id:
            clauses.append("u.department_id = ?")
            params.append(department_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""

        total = self.conn.execute(
            "SELECT COUNT(*) FROM (" + BOOKING_SELECT + where + ")", params).fetchone()[0]
        sql = BOOKING_SELECT + where + f" ORDER BY {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params = params + [limit, offset]
        return self.conn.execute(sql, params).fetchall(), total

    def statuses(self):
        return self.conn.execute(
            "SELECT status_id, name FROM booking_statuses ORDER BY status_id").fetchall()

    def mark_past_completed(self, today):
        """Housekeeping: confirmed bookings in the past become Completed."""
        cur = self.conn.execute(
            "UPDATE bookings SET status_id = ?, updated_at = datetime('now')"
            " WHERE status_id = ? AND booking_date < ?",
            (Status.COMPLETED, Status.CONFIRMED, today))
        self.conn.commit()
        return cur.rowcount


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
        self.conn.commit()


class AvailabilityRepository:
    """Weekly opening hours plus one-off closures."""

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
        self.conn.commit()

    def closures(self, from_date=None):
        sql = """SELECT c.*, r.name AS resource_name FROM closures c
                 LEFT JOIN resources r ON r.resource_id = c.resource_id"""
        params = []
        if from_date:
            sql += " WHERE c.closure_date >= ?"
            params.append(from_date)
        return self.conn.execute(sql + " ORDER BY c.closure_date", params).fetchall()

    def add_closure(self, closure_date, reason="", resource_id=None):
        cur = self.conn.execute(
            "INSERT INTO closures (closure_date, resource_id, reason) VALUES (?, ?, ?)",
            (closure_date, resource_id, reason))
        self.conn.commit()
        return cur.lastrowid

    def delete_closure(self, closure_id):
        self.conn.execute("DELETE FROM closures WHERE closure_id = ?", (closure_id,))
        self.conn.commit()

    def closure_for(self, closure_date, resource_id):
        """A campus-wide closure, or one for this specific resource, on that date."""
        return self.conn.execute(
            "SELECT * FROM closures WHERE closure_date = ?"
            " AND (resource_id IS NULL OR resource_id = ?)",
            (closure_date, resource_id)).fetchone()
