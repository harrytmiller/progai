"""Phases 2-4, database: the v4 -> v5 upgrade and the v5 rules (multi-day
device loans, admin holds, rejected requests, no-show events)."""

import shutil
import sqlite3
from pathlib import Path

import pytest

from booking_system.db import MigrationError, Status, connect, init_db
from booking_system.repositories import BookingRepository, ResourceRepository

FIXTURES = Path(__file__).with_name("fixtures")


def test_v4_upgrade_keeps_rows_and_restricts_nobody(tmp_path):
    path = tmp_path / "v4.db"
    shutil.copy(FIXTURES / "seeded_v4.db", path)
    c = connect(str(path))
    names = ("users", "bookings", "event_attendees", "no_show_appeals", "audit_logs",
             "notification_logs", "resources")
    before = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in names}
    no_shows = c.execute("SELECT COUNT(*) FROM bookings WHERE status_id = 4").fetchone()[0]
    restricted = c.execute("SELECT COUNT(*) FROM institutional_students"
                           " WHERE is_restricted = 1").fetchone()[0]
    init_db(c)
    assert {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in names} == before
    assert c.execute("SELECT COUNT(*) FROM bookings WHERE end_date != booking_date"
                     ).fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM no_show_events").fetchone()[0] == no_shows
    assert c.execute("SELECT COUNT(*) FROM institutional_students WHERE is_restricted = 1"
                     ).fetchone()[0] == restricted              # nobody newly restricted
    counted = c.execute("SELECT SUM(no_show_count) FROM student_records").fetchone()[0]
    active = c.execute("SELECT COUNT(*) FROM no_show_events WHERE role = 'student'"
                       " AND forgiven_at IS NULL").fetchone()[0]
    assert counted == active
    assert c.execute("SELECT COUNT(*) FROM bookings WHERE status_id = 5"
                     " AND hold_until IS NOT NULL").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM migration_quarantine").fetchone()[0] == 0
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    c.close()


def test_an_upgrade_that_would_empty_a_table_is_refused(tmp_path, monkeypatch):
    from booking_system import db
    path = tmp_path / "v4.db"
    shutil.copy(FIXTURES / "seeded_v4.db", path)
    # simulate a broken migration: end_date copied from nowhere
    monkeypatch.setattr(db, "COPY_EXPRESSIONS", {"bookings": {"end_date": "NULL"}})
    c = connect(str(path))
    with pytest.raises(MigrationError, match="none of the"):
        init_db(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 4
    c.close()


@pytest.fixture
def camera(conn, data):
    return ResourceRepository(conn).create("Cam", data["types"]["Camera"])


def test_multi_day_loans_block_every_day_they_cover(conn, data, camera):
    repo = BookingRepository(conn)
    repo.create(data["alice"], camera, "2026-11-19", "10:00", "10:00", "Other",
                end_date="2026-11-21")
    with pytest.raises(sqlite3.IntegrityError, match="booking_overlap"):
        repo.create(data["bob"], camera, "2026-11-20", "12:00", "13:00", "Other")
    repo.create(data["bob"], camera, "2026-11-21", "10:00", "11:00", "Other")  # back to back


def test_room_bookings_go_no_further_than_the_next_morning(conn, data):
    """v6: a room booking may end the next day (overnight), never later."""
    with pytest.raises(sqlite3.IntegrityError):
        BookingRepository(conn).create(data["alice"], data["room"], "2026-11-19", "22:00",
                                       "02:00", "Other", end_date="2026-11-21")
    with pytest.raises(sqlite3.IntegrityError):              # over 24 hours
        BookingRepository(conn).create(data["alice"], data["room"], "2026-11-19", "10:00",
                                       "11:00", "Other", end_date="2026-11-20")


def test_an_admin_hold_keeps_the_device_reserved(conn, data, camera):
    repo = BookingRepository(conn)
    held = repo.create(data["alice"], camera, "2026-11-19", "10:00", "11:00", "Other")
    repo.update(held, hold_until="2026-11-21T09:00")
    with pytest.raises(sqlite3.IntegrityError, match="booking_overlap"):
        repo.create(data["bob"], camera, "2026-11-20", "10:00", "11:00", "Other")
    repo.create(data["bob"], camera, "2026-11-21", "09:00", "10:00", "Other")
    # and a hold can't be stretched over someone else's booking
    with pytest.raises(sqlite3.IntegrityError, match="booking_overlap"):
        repo.update(held, hold_until="2026-11-21T09:30")


def test_rejected_requests_free_the_computer(conn, data):
    laptop = ResourceRepository(conn).create("Laptop", data["types"]["Computer"])
    repo = BookingRepository(conn)
    first = repo.create(data["alice"], laptop, "2026-11-19", "10:00", "11:00", "Other",
                        status_id=Status.PENDING_APPROVAL)
    conn.execute("UPDATE bookings SET status_id = ? WHERE booking_id = ?",
                 (Status.REJECTED, first))
    assert repo.create(data["bob"], laptop, "2026-11-19", "10:00", "11:00", "Other")
    with pytest.raises(sqlite3.IntegrityError):              # only requests are rejected
        conn.execute("UPDATE bookings SET status_id = ? WHERE resource_id = ?",
                     (Status.REJECTED, data["room"]))
        repo.create(data["alice"], data["room"], "2026-11-19", "12:00", "13:00", "Other",
                    status_id=Status.REJECTED)


def test_a_no_show_is_counted_once_per_source(conn, data):
    missed = BookingRepository(conn).create(data["alice"], data["room"], "2026-11-10", "10:00",
                                            "11:00", "Other", status_id=Status.NO_SHOW)
    conn.execute("INSERT INTO no_show_events (user_id, booking_id) VALUES (?, ?)",
                 (data["alice"], missed))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO no_show_events (user_id, booking_id) VALUES (?, ?)",
                     (data["alice"], missed))


def test_upgrade_counts_only_recent_no_shows_for_accounts_without_a_record(tmp_path):
    """Such accounts have no restriction flag, so the upgrade keeps only the
    no-shows the old 30-day rule still counted: nobody is newly restricted."""
    path = tmp_path / "v4.db"
    shutil.copy(FIXTURES / "seeded_v4.db", path)
    c = connect(str(path))
    c.execute("UPDATE users SET student_number = NULL, identity_verified_at = NULL"
              " WHERE user_id IN (SELECT user_id"
              " FROM bookings WHERE status_id = 4)")
    init_db(c)
    old_active = c.execute(
        "SELECT COUNT(*) FROM no_show_events e JOIN bookings b ON b.booking_id = e.source_id"
        " WHERE e.role IS NULL AND e.forgiven_at IS NULL"
        " AND b.booking_date < date('now', '-30 days')").fetchone()[0]
    assert old_active == 0
    c.close()
