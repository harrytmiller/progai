"""Role permissions, the staff area, admin student records and anonymisation."""

from datetime import date, timedelta

import pytest

from booking_system.db import Status
from booking_system.permissions import ADMIN_ONLY, ROLE_PERMISSIONS, can, permissions_of
from booking_system.repositories import (
    BookingRepository,
    ResourceRepository,
    UserRepository,
)

from .conftest import PASSWORD, THURSDAY, TODAY


# ---------------------------------------------------------------- permissions
def test_permission_matrix():
    admin = {"role": "staff", "staff_id": "9999999", "is_guest": 0, "anonymised_at": None,
             "email": "admin@uni.ac.uk"}                  # listed in ADMIN_EMAILS (conftest)
    assert can(admin, "manage_users")
    assert can({"role": "staff"}, "mark_attendance") and not can({"role": "staff"}, "manage_users")
    assert can({"role": "staff"}, "create_recurring")
    assert not can({"role": "student"}, "mark_attendance")
    assert not can(None, "book")
    assert ROLE_PERMISSIONS["staff"] >= ROLE_PERMISSIONS["student"]
    # admins are staff with admin access on top: they book and wait like any staff
    assert permissions_of(admin) == ROLE_PERMISSIONS["staff"] | ADMIN_ONLY
    assert can(admin, "book") and can(admin, "join_waitlist")
    assert not can({"role": "admin"}, "manage_users")    # a stored "admin" role means nothing


def test_staff_have_their_own_limits(service, data, make_request):
    six_hours = make_request(data["lab"], start="09:00", end="15:00")
    assert service.check(data["staff"], six_hours, role="staff") == []
    assert service.check(data["alice"], six_hours, role="student")        # too long for students
    ten_hours = make_request(data["lab"], start="09:00", end="19:00")
    assert any("at most 8h" in p for p in service.check(data["staff"], ten_hours, role="staff"))
    far = make_request(data["lab"], day=TODAY + timedelta(days=100))
    assert any("90 days" in p for p in service.check(data["staff"], far, role="staff"))
    past = make_request(data["lab"], day=date(2026, 11, 10))
    assert any("already passed" in p for p in service.check(data["staff"], past, role="staff"))


def test_staff_booking_through_the_site_uses_staff_limits(client, login, conn, data):
    login("staff@uni.ac.uk")
    client.post("/book", data={"date": THURSDAY.isoformat(), "start": "09:00",
                               "duration": "360", "resource_id": data["lab"],
                               "reason": "Teaching or workshop", "attendees": 20})
    assert BookingRepository(conn).search(user_id=data["staff"])[1] == 1


# ------------------------------------------------------------------ staff area
@pytest.fixture
def wmg_lab(conn, data):
    r = ResourceRepository(conn).get(data["lab"])
    ResourceRepository(conn).update(data["lab"], r["name"], r["type_id"], r["location"],
                                    r["capacity"], r["accessible"], data["wmg"], 1)
    return data["lab"]


def test_staff_see_bookings_for_their_departments_resources(client, login, conn, data, wmg_lab,
                                                           service, make_request):
    service.create(data["staff"], make_request(wmg_lab, day=TODAY, start="10:00", end="11:00"))
    service.create(data["alice"], make_request(data["room"], day=TODAY, start="10:00", end="11:00"))
    login("staff@uni.ac.uk")
    html = client.get("/staff/").get_data(as_text=True)
    assert "Lab 1" in html and "Sam Staff" in html
    assert "Study Room 1" not in html                                 # not their department


def test_staff_mark_attendance_only_for_their_department(client, login, conn, data, wmg_lab):
    repo = BookingRepository(conn)
    mine = repo.create(data["bob"], wmg_lab, TODAY.isoformat(), "08:00", "08:30", "Other")
    other = repo.create(data["alice"], data["room"], TODAY.isoformat(), "08:00", "08:30", "Other")
    login("staff@uni.ac.uk")
    client.post(f"/staff/bookings/{mine}/attendance", data={"attended": "0"})
    assert repo.get(mine)["status_id"] == Status.NO_SHOW
    assert client.post(f"/staff/bookings/{other}/attendance",
                       data={"attended": "0"}).status_code == 403


def test_admin_without_mfa_cannot_use_elevated_staff_permissions(client, login, conn, data):
    client.enroll_admin = False
    repo = BookingRepository(conn)
    booking = repo.create(data["alice"], data["room"], TODAY.isoformat(), "08:00", "08:30", "Other")
    login("admin@uni.ac.uk")
    page = client.get("/staff/").get_data(as_text=True)
    assert "Alice Student" not in page
    assert client.post(f"/staff/bookings/{booking}/attendance",
                       data={"attended": "0"}).status_code == 403
    assert repo.get(booking)["status_id"] == Status.CONFIRMED


def test_staff_analytics_cover_only_their_department(client, login, conn, data, wmg_lab):
    BookingRepository(conn).create(data["bob"], wmg_lab, "2026-11-10", "10:00", "11:00", "Other",
                                   status_id=Status.COMPLETED)
    BookingRepository(conn).create(data["bob"], data["room"], "2026-11-10", "12:00", "13:00",
                                   "Other", status_id=Status.COMPLETED)
    login("staff@uni.ac.uk")
    html = client.get("/staff/analytics?from=2026-11-09&to=2026-11-13").get_data(as_text=True)
    assert "Lab 1" in html and "Study Room 1" not in html


def test_role_access(client, login, data):
    login("staff@uni.ac.uk")
    assert client.get("/admin/bookings").status_code == 403
    assert client.get("/staff/").status_code == 200
    client.post("/logout")
    login("alice@uni.ac.uk")
    assert client.get("/staff/").status_code == 403
    client.post("/logout")
    login("admin@uni.ac.uk")
    assert client.get("/staff/").status_code == 200


# ------------------------------------------------------------ student records
def test_student_record_page(client, login, conn, data):
    repo = BookingRepository(conn)
    repo.create(data["alice"], data["room"], "2026-11-10", "10:00", "11:00", "Other",
                status_id=Status.NO_SHOW)
    repo.create(data["alice"], data["room"], "2026-11-11", "10:00", "11:00", "Other",
                status_id=Status.COMPLETED)
    login("admin@uni.ac.uk")
    html = client.get(f"/admin/users/{data['alice']}").get_data(as_text=True)
    assert "Alice Student" in html and "1 no-show" in html and "1 completed" in html.lower()
    assert "Booking history" in html


def test_admin_edits_identity_and_duplicates_are_explained(client, login, conn, data):
    login("admin@uni.ac.uk")
    form = {"full_name": "Alice A", "email": "alice.a@uni.ac.uk", "university_id": "1111111",
            "department_id": data["wmg"], "course": "MSc AI"}
    client.post(f"/admin/users/{data['alice']}/details", data=form)
    assert UserRepository(conn).get(data["alice"])["email"] == "alice.a@uni.ac.uk"
    res = client.post(f"/admin/users/{data['alice']}/details", follow_redirects=True,
                      data={**form, "email": "bob@uni.ac.uk"})
    assert res.status_code == 200 and "already used" in res.get_data(as_text=True)


def test_admin_suspends_and_unsuspends(client, login, conn, data, service, make_request):
    login("admin@uni.ac.uk")
    client.post(f"/admin/users/{data['alice']}/suspend",
                data={"until": "2026-12-01", "reason": "Damage to room"})
    assert any("suspended" in p.lower()
               for p in service.check(data["alice"], make_request(data["room"])))
    client.post(f"/admin/users/{data['alice']}/unsuspend")
    assert service.check(data["alice"], make_request(data["room"])) == []


def test_admin_clears_no_shows_and_sets_exemption(client, login, conn, data, service):
    from booking_system.repositories import NoShowRepository
    missed = BookingRepository(conn).create(data["alice"], data["room"], "2026-11-10", "10:00",
                                            "11:00", "Other", status_id=Status.NO_SHOW)
    NoShowRepository(conn).add(data["alice"], None, None, "booking", missed)
    login("admin@uni.ac.uk")
    client.post(f"/admin/users/{data['alice']}/no-shows/reset")
    client.post(f"/admin/users/{data['alice']}/no-shows/exempt", data={"exempt": "1"})
    user = UserRepository(conn).get(data["alice"])
    assert user["no_show_exempt"] == 1
    # forgiveness is recorded on each no-show (the history is kept, it stops counting)
    assert service.no_show_status(data["alice"])["count"] == 0
    assert conn.execute("SELECT forgiven_at FROM no_show_events WHERE booking_id = ?",
                        (missed,)).fetchone()[0]


def test_deleting_someone_with_history_anonymises_them(client, login, conn, data):
    BookingRepository(conn).create(data["alice"], data["room"], "2026-11-10", "10:00", "11:00",
                                   "Other", status_id=Status.COMPLETED)
    login("admin@uni.ac.uk")
    client.post(f"/admin/users/{data['alice']}/delete")
    user = UserRepository(conn).get(data["alice"])
    assert user is not None and user["anonymised_at"] and user["full_name"] == "Deleted user"
    assert BookingRepository(conn).search()[1] == 1


def test_deleting_someone_without_history_removes_them(client, login, conn, data):
    login("admin@uni.ac.uk")
    client.post(f"/admin/users/{data['carol']}/delete")
    assert UserRepository(conn).get(data["carol"]) is None


def test_deleting_your_own_account_anonymises_and_logs_out(client, login, conn, data):
    BookingRepository(conn).create(data["alice"], data["room"], "2026-11-10", "10:00", "11:00",
                                   "Other", status_id=Status.COMPLETED)
    login("alice@uni.ac.uk")
    client.post("/account/delete", data={"password": PASSWORD})
    assert UserRepository(conn).get(data["alice"])["anonymised_at"]
    assert client.get("/account/").status_code == 302
    assert client.post("/login", data={"email": "alice@uni.ac.uk",
                                       "password": PASSWORD}).status_code == 401


def test_activity_log_and_outbox(client, login, conn, data, service, make_request):
    service.create(data["alice"], make_request(data["room"]))
    conn.execute("INSERT INTO notification_logs (recipient_email, subject, body) VALUES ('x@uni.ac.uk', 'Hi', 'B')")
    login("admin@uni.ac.uk")
    assert "created" in client.get("/admin/activity").get_data(as_text=True)
    assert "x@uni.ac.uk" in client.get("/admin/outbox").get_data(as_text=True)


def test_admin_users_page_filters_by_role(client, login, data):
    login("admin@uni.ac.uk")
    html = client.get("/admin/users?role=staff").get_data(as_text=True)
    assert "Sam Staff" in html and "Alice Student" not in html
