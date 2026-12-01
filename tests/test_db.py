"""Database layer: transactions, migrations, constraints, triggers and concurrency."""

import sqlite3
import threading
from pathlib import Path

import pytest

from booking_system.db import SCHEMA_VERSION, Status, connect, init_db, transaction
from booking_system.repositories import BookingRepository
from booking_system.services import BookingError, BookingRequest, BookingService

from .conftest import NOW, THURSDAY

LEGACY_SCHEMA = Path(__file__).with_name("fixtures") / "legacy_schema_v1.sql"


# ------------------------------------------------------------- transactions
def test_transaction_commits_on_success(conn, data):
    with transaction(conn):
        conn.execute("INSERT INTO departments (name) VALUES ('Physics')")
    assert conn.execute("SELECT COUNT(*) FROM departments WHERE name='Physics'").fetchone()[0] == 1


def test_transaction_rolls_back_everything_on_error(conn, data):
    with pytest.raises(RuntimeError), transaction(conn):
        conn.execute("INSERT INTO departments (name) VALUES ('Physics')")
        raise RuntimeError("boom")
    assert conn.execute("SELECT COUNT(*) FROM departments WHERE name='Physics'").fetchone()[0] == 0
    assert not conn.in_transaction


def test_nested_transaction_rolls_back_only_inner_part(conn, data):
    with transaction(conn):
        conn.execute("INSERT INTO departments (name) VALUES ('Outer')")
        with pytest.raises(RuntimeError), transaction(conn):
            conn.execute("INSERT INTO departments (name) VALUES ('Inner')")
            raise RuntimeError("inner fails")
    names = {r[0] for r in conn.execute("SELECT name FROM departments")}
    assert "Outer" in names and "Inner" not in names


def test_connection_settings(conn):
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


# ---------------------------------------------------------------- migrations
def test_fresh_database_is_at_latest_version(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_init_db_is_idempotent(conn):
    init_db(conn)
    init_db(conn)
    assert conn.execute("SELECT COUNT(*) FROM booking_statuses").fetchone()[0] ==         len(Status.NAMES)


def test_legacy_database_is_upgraded_without_losing_data(tmp_path):
    path = tmp_path / "legacy.db"
    old = sqlite3.connect(path)
    old.executescript(LEGACY_SCHEMA.read_text())
    old.executescript("""
        INSERT INTO booking_statuses VALUES (1,'Confirmed'),(2,'Cancelled'),(3,'Completed'),(4,'No-show');
        INSERT INTO resource_types (name) VALUES ('Study room');
        INSERT INTO users (university_id, full_name, email, password_hash) VALUES ('1234567','Old User','old@uni.ac.uk','x');
        INSERT INTO resources (name, type_id) VALUES ('Old Room', 1);
        INSERT INTO bookings (user_id, resource_id, booking_date, start_time, end_time, reason)
            VALUES (1, 1, '2026-11-19', '10:00', '11:00', 'Individual study');
        -- a corrupt row the old schema allowed: '120:00' passes the old text CHECK
        INSERT INTO bookings (user_id, resource_id, booking_date, start_time, end_time, reason)
            VALUES (1, 1, '2026-11-20', '10:00', '120:00', 'Individual study');
    """)
    old.commit()
    old.close()

    conn = connect(str(path))
    init_db(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    rows = conn.execute("SELECT booking_date, end_time FROM bookings").fetchall()
    assert [tuple(r) for r in rows] == [("2026-11-19", "11:00")]       # bad row dropped
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    assert {"is_guest", "session_version", "suspended_until", "anonymised_at"} <= cols
    assert (tmp_path / "legacy.db.bak-v0").exists()                     # backup kept
    conn.close()


# --------------------------------------------------------------- constraints
def _insert(conn, data, **over):
    row = {"user_id": data["alice"], "resource_id": data["room"], "booking_date": "2026-11-19",
               "start_time": "10:00", "end_time": "11:00", "reason": "Individual study", "status_id": 1}
    row.update(over)
    row.setdefault("end_date", row["booking_date"])
    # (v12: a booking always records its person's role, which must be the account's)
    conn.execute("INSERT INTO bookings (user_id, resource_id, booking_date, end_date, start_time,"
                 " end_time, reason, status_id, booker_role) VALUES (:user_id, :resource_id,"
                 " :booking_date, :end_date, :start_time, :end_time, :reason, :status_id,"
                 " (SELECT role FROM users WHERE user_id = :user_id))", row)


@pytest.mark.parametrize("field,value", [
    ("start_time", "9:00"), ("end_time", "120:00"), ("end_time", "24:30"),
    ("booking_date", "2026-13-45"), ("booking_date", "19/11/2026"), ("end_time", "09:00"),
    ("reason", "Not a real reason"),
])
def test_database_rejects_bad_booking_values(conn, data, field, value):
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, data, **{field: value})


def test_database_allows_booking_until_midnight(conn, data):
    _insert(conn, data, start_time="23:00", end_time="24:00")


def test_overlap_trigger_blocks_double_booking_even_without_the_service(conn, data):
    _insert(conn, data)
    with pytest.raises(sqlite3.IntegrityError, match="booking_overlap"):
        _insert(conn, data, user_id=data["bob"], start_time="10:30", end_time="11:30")
    _insert(conn, data, user_id=data["bob"], start_time="11:00", end_time="12:00")  # back-to-back ok
    _insert(conn, data, user_id=data["bob"], start_time="10:00", end_time="11:00",
            status_id=Status.CANCELLED)                                              # cancelled ok


def test_overlap_trigger_also_guards_updates(conn, data):
    _insert(conn, data)
    _insert(conn, data, start_time="12:00", end_time="13:00")
    with pytest.raises(sqlite3.IntegrityError, match="booking_overlap"):
        conn.execute("UPDATE bookings SET start_time='10:30' WHERE start_time='12:00'")


def test_duplicate_closure_rejected(conn, data):
    conn.execute("INSERT INTO closures (closure_date, reason) VALUES ('2026-12-02', 'x')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO closures (closure_date, reason) VALUES ('2026-12-02', 'y')")


def test_opening_hours_must_close_after_opening(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE opening_hours SET open_time='18:00', close_time='09:00'"
                     " WHERE day_of_week = 0")


def test_users_with_bookings_cannot_be_hard_deleted(conn, data):
    _insert(conn, data)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM users WHERE user_id = ?", (data["alice"],))


def test_indexes_used_for_hot_queries(conn, data):
    plan = " ".join(r[3] for r in conn.execute(
        "EXPLAIN QUERY PLAN SELECT 1 FROM bookings WHERE user_id=? AND booking_date=?"
        " AND status_id != 2", (1, "2026-11-19")))
    assert "idx_bookings_user_date" in plan


# --------------------------------------------------------------- concurrency
def test_simultaneous_bookings_for_the_last_slot_only_one_wins(db_path, conn, data):
    """Both threads pass check() before either inserts; only one may succeed."""
    barrier = threading.Barrier(2)
    real_check = BookingService.check
    results = []

    def check_then_wait(self, *a, **kw):
        problems = real_check(self, *a, **kw)
        try:
            barrier.wait(timeout=1)      # the second thread can't get here: it is queued
        except threading.BrokenBarrierError:
            pass
        return problems

    BookingService.check = check_then_wait
    try:
        def worker(uid):
            c = connect(db_path)
            try:
                BookingService(c, clock=lambda: NOW).create(
                    uid, BookingRequest(data["gpu"], THURSDAY, "10:00", "11:00",
                                        "Individual study"))
                results.append("ok")
            except BookingError as e:
                results.append(str(e))
            finally:
                c.close()
        threads = [threading.Thread(target=worker, args=(u,)) for u in (data["alice"], data["bob"])]
        [t.start() for t in threads]
        [t.join() for t in threads]
    finally:
        BookingService.check = real_check
    assert results.count("ok") == 1
    assert any("already booked" in r for r in results)
    assert conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 1


def test_repositories_do_not_commit_inside_a_transaction(conn, data):
    with pytest.raises(RuntimeError), transaction(conn):
        BookingRepository(conn).create(data["alice"], data["room"], "2026-11-19",
                                       "10:00", "11:00", "Individual study")
        raise RuntimeError
    assert conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 0
