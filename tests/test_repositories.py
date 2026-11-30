"""CRUD tests for the data-access layer."""

import sqlite3

import pytest

from booking_system.db import Status
from booking_system.repositories import (BookingRepository, ResourceRepository,
                                         SettingsRepository, UserRepository)


def test_reference_data_created(conn):
    statuses = [r["name"] for r in BookingRepository(conn).statuses()]
    assert statuses == ["Confirmed", "Cancelled", "Completed", "No-show"]
    assert len(ResourceRepository(conn).types()) == 5


# ---- bookings: create / read / update / delete
def test_booking_crud(conn, data):
    repo = BookingRepository(conn)
    bid = repo.create(data["alice"], data["room"], "2026-11-19", "10:00", "11:00",
                      "Individual study")
    row = repo.get(bid)  # read (joined with user, resource, status)
    assert row["full_name"] == "Alice Student"
    assert row["resource_name"] == "Study Room 1"
    assert row["status"] == "Confirmed"
    assert row["user_department"] == "WMG"

    repo.update(bid, start_time="12:00", end_time="13:00", status_id=Status.CANCELLED)
    row = repo.get(bid)
    assert (row["start_time"], row["status"]) == ("12:00", "Cancelled")

    repo.delete(bid)
    assert repo.get(bid) is None


def test_update_rejects_unknown_columns(conn, data):
    repo = BookingRepository(conn)
    bid = repo.create(data["alice"], data["room"], "2026-11-19", "10:00", "11:00", "Other")
    with pytest.raises(ValueError):
        repo.update(bid, user_id=data["bob"])


def test_database_enforces_end_after_start(conn, data):
    with pytest.raises(sqlite3.IntegrityError):
        BookingRepository(conn).create(data["alice"], data["room"], "2026-11-19",
                                       "11:00", "10:00", "Other")


def test_search_filters(conn, data):
    repo = BookingRepository(conn)
    repo.create(data["alice"], data["room"], "2026-11-19", "10:00", "11:00", "Other")
    repo.create(data["bob"], data["lab"], "2026-11-20", "10:00", "11:00", "Other")
    repo.create(data["bob"], data["gpu"], "2026-11-21", "10:00", "11:00", "Other",
                status_id=Status.CANCELLED)

    assert repo.search()[1] == 3
    assert repo.search(text="alice")[1] == 1
    assert repo.search(text="2222222")[1] == 2  # by University ID
    assert repo.search(type_id=data["types"]["Computer lab"])[1] == 1
    assert repo.search(status_id=Status.CANCELLED)[1] == 1
    assert repo.search(date_from="2026-11-20", date_to="2026-11-20")[1] == 1
    assert repo.search(department_id=data["cs"])[1] == 2
    rows, total = repo.search(limit=2)
    assert len(rows) == 2 and total == 3


def test_search_text_is_parameterised(conn, data):
    """SQL injection attempt is treated as a plain search string."""
    repo = BookingRepository(conn)
    repo.create(data["alice"], data["room"], "2026-11-19", "10:00", "11:00", "Other")
    rows, total = repo.search(text="' OR 1=1 --")
    assert total == 0


def test_overlap_query(conn, data):
    repo = BookingRepository(conn)
    repo.create(data["alice"], data["room"], "2026-11-19", "10:00", "11:00", "Other")
    assert repo.overlapping(data["room"], "2026-11-19", "10:30", "11:30")
    assert not repo.overlapping(data["room"], "2026-11-19", "11:00", "12:00")  # touching is fine
    assert not repo.overlapping(data["lab"], "2026-11-19", "10:00", "11:00")


def test_resource_crud(conn, data):
    repo = ResourceRepository(conn)
    rid = repo.create("Pod X", data["types"]["Study room"], "Floor 3", 1, accessible=False)
    assert repo.get(rid)["accessible"] == 0
    repo.update(rid, "Pod Y", data["types"]["Study room"], "Floor 4", 2, True, None, False)
    row = repo.get(rid)
    assert (row["name"], row["capacity"], row["active"]) == ("Pod Y", 2, 0)
    assert rid not in [r["resource_id"] for r in repo.list(active_only=True)]
    repo.delete(rid)
    assert repo.get(rid) is None


def test_resource_list_filters(conn, data):
    repo = ResourceRepository(conn)
    assert {r["name"] for r in repo.list(min_capacity=5)} == {"Lab 1"}
    assert {r["name"] for r in repo.list(type_id=data["types"]["Study room"])} == {"Study Room 1"}


def test_deleting_user_with_bookings_is_refused(conn, data):
    """History is kept: people with bookings are anonymised, not deleted."""
    BookingRepository(conn).create(data["alice"], data["room"], "2026-11-19",
                                   "10:00", "11:00", "Other")
    with pytest.raises(sqlite3.IntegrityError):
        UserRepository(conn).delete(data["alice"])
    assert BookingRepository(conn).search()[1] == 1


def test_anonymise_keeps_bookings_but_erases_personal_data(conn, data):
    BookingRepository(conn).create(data["alice"], data["room"], "2026-11-19",
                                   "10:00", "11:00", "Other")
    UserRepository(conn).anonymise(data["alice"], "2026-11-18T09:00")
    user = UserRepository(conn).get(data["alice"])
    assert user["full_name"] == "Deleted user" and "alice" not in user["email"]
    assert user["password_hash"] == "" and user["anonymised_at"]
    assert BookingRepository(conn).search()[1] == 1


def test_duplicate_email_rejected(conn, data):
    with pytest.raises(sqlite3.IntegrityError):
        UserRepository(conn).create("3333333", "Dup", "alice@uni.ac.uk", "x")


def test_settings_roundtrip(conn):
    s = SettingsRepository(conn)
    assert s.get_bool("registration_enabled") is True
    s.set("registration_enabled", False)
    assert s.get_bool("registration_enabled") is False
    s.set("max_advance_days", 30)
    assert s.get_int("max_advance_days") == 30


def test_mark_past_completed(conn, data):
    repo = BookingRepository(conn)
    past = repo.create(data["alice"], data["room"], "2026-11-10", "10:00", "11:00", "Other")
    future = repo.create(data["alice"], data["room"], "2026-11-25", "10:00", "11:00", "Other")
    assert repo.mark_past_completed("2026-11-18") == 1
    assert repo.get(past)["status_id"] == Status.COMPLETED
    assert repo.get(future)["status_id"] == Status.CONFIRMED
