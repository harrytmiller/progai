"""Admin and staff pages end to end: resources, hours, settings, users, staff tools."""

from booking_system.db import Status
from booking_system.repositories import (
    AvailabilityRepository,
    BookingRepository,
    ResourceRepository,
    SettingsRepository,
    UserRepository,
)

from .conftest import THURSDAY, TODAY


def test_resource_create_edit_and_duplicate_name(client, login, conn, data):
    login("admin@uni.ac.uk")
    form = {"name": "New Pod", "type_id": data["types"]["Study room"], "location": "Lib",
            "capacity": 2, "accessible": "1", "active": "1", "department_id": ""}
    client.post("/admin/resources/new", data=form)
    rid = conn.execute("SELECT resource_id FROM resources WHERE name='New Pod'").fetchone()[0]
    client.post(f"/admin/resources/{rid}", data={**form, "capacity": 3})
    assert ResourceRepository(conn).get(rid)["capacity"] == 3
    res = client.post("/admin/resources/new", data={**form}, follow_redirects=True)
    assert "already exists" in res.get_data(as_text=True)
    res = client.post("/admin/resources/new", data={**form, "name": "X", "capacity": "0"},
                      follow_redirects=True)
    assert "at least 1" in res.get_data(as_text=True)


def test_resource_without_history_can_be_deleted(client, login, conn, data):
    login("admin@uni.ac.uk")
    client.post(f"/admin/resources/{data['gpu']}/delete")
    assert ResourceRepository(conn).get(data["gpu"]) is None


def test_resource_hours_validation_and_reset(client, login, conn, data):
    login("admin@uni.ac.uk")
    res = client.post(f"/admin/resources/{data['gpu']}/hours", follow_redirects=True,
                      data={"custom_2": "1", "open_2": "16:00", "close_2": "10:00"})
    assert "closing time must be after opening" in res.get_data(as_text=True)
    client.post(f"/admin/resources/{data['gpu']}/hours",
                data={"custom_2": "1", "open_2": "10:00", "close_2": "16:00"})
    assert AvailabilityRepository(conn).resource_hours_for(data["gpu"], 2) is not None
    client.post(f"/admin/resources/{data['gpu']}/hours", data={})        # back to campus hours
    assert AvailabilityRepository(conn).resource_hours_for(data["gpu"], 2) is None
    assert "Own hours" in client.get(f"/admin/resources/{data['gpu']}").get_data(as_text=True)


def test_campus_opening_hours(client, login, conn, data):
    login("admin@uni.ac.uk")
    form = {}
    for d in range(7):
        form.update({f"open_{d}": "09:00", f"close_{d}": "17:00"})
    form["closed_6"] = "1"
    client.post("/admin/availability", data=form)
    assert AvailabilityRepository(conn).hours_for(0)["open_time"] == "09:00"
    res = client.post("/admin/availability", follow_redirects=True,
                      data={**form, "close_1": "08:00"})
    assert "closing time must be after opening" in res.get_data(as_text=True)


def test_closure_removal(client, login, conn, data):
    cid = AvailabilityRepository(conn).add_closure("2026-12-01", "x")
    login("admin@uni.ac.uk")
    client.post(f"/admin/availability/closures/{cid}/delete")
    assert conn.execute("SELECT 1 FROM closures WHERE closure_id = ?", (cid,)).fetchone() is None


def test_settings_page_saves_and_validates(client, login, conn, data):
    login("admin@uni.ac.uk")
    html = client.get("/admin/settings").get_data(as_text=True)
    assert "suspend booking for this many days" in html and "study-room minutes a week" in html
    client.post("/admin/settings", data={"registration_enabled": "1", "checkin_required": "1",
                                         "no_show_ban_days": "21", "staff_max_advance_days": "60",
                                         "study_room_weekly_minutes": "480"})
    settings = SettingsRepository(conn)
    assert settings.get_int("no_show_ban_days") == 21
    assert settings.get_int("staff_max_advance_days") == 60
    assert settings.get_int("study_room_weekly_minutes") == 480
    res = client.post("/admin/settings", follow_redirects=True,
                      data={"max_duration_minutes": "45"})
    assert "multiple of 30" in res.get_data(as_text=True)
    res = client.post("/admin/settings", follow_redirects=True, data={"lockout_threshold": "x"})
    assert "whole number" in res.get_data(as_text=True)


def test_role_change_and_bad_role(client, login, conn, data):
    login("admin@uni.ac.uk")
    client.post(f"/admin/users/{data['bob']}/role", data={"role": "staff"})
    assert UserRepository(conn).get(data["bob"])["role"] == "staff"
    assert client.post(f"/admin/users/{data['bob']}/role",
                       data={"role": "superuser"}).status_code == 400


def test_admin_cannot_delete_themselves_or_the_last_admin(client, login, conn, data):
    login("admin@uni.ac.uk")
    client.post(f"/admin/users/{data['admin']}/delete")
    assert UserRepository(conn).get(data["admin"]) is not None


def test_suspension_must_be_in_the_future(client, login, conn, data):
    login("admin@uni.ac.uk")
    res = client.post(f"/admin/users/{data['alice']}/suspend", follow_redirects=True,
                      data={"until": "2020-01-01"})
    assert "from today onwards" in res.get_data(as_text=True)


def test_admin_new_booking_unknown_person_and_double_submit(client, login, conn, data):
    login("admin@uni.ac.uk")
    form = {"university_id": "1234560", "resource_id": data["room"], "booking_date": "2026-11-19",
            "start_time": "09:00", "end_time": "10:00", "reason": "Other", "attendees": 1}
    assert "No user" in client.post("/admin/bookings/new", data=form).get_data(as_text=True)
    form = {**form, "university_id": "1111111", "form_token": "admin-token-000000001"}
    client.post("/admin/bookings/new", data=form)
    client.post("/admin/bookings/new", data=form)
    assert BookingRepository(conn).search()[1] == 1


def test_admin_cancel_with_reason_and_series_cancel(client, login, conn, data, service):
    result = service.create_series(data["staff"], data["lab"], THURSDAY, "10:00", "11:00",
                                   occurrences=3, interval_weeks=1, reason="Teaching or workshop",
                                   attendees=1, actor_id=data["staff"])
    login("admin@uni.ac.uk")
    first = result["created"][0]
    assert "Cancel rest of series" in client.get(f"/admin/bookings/{first}").get_data(as_text=True)
    client.post(f"/admin/series/{result['series_id']}/cancel", data={"from_date": "2026-11-20"})
    rows, _ = BookingRepository(conn).search(series_id=result["series_id"], order="oldest")
    assert [r["status_id"] for r in rows] == [Status.CONFIRMED, Status.CANCELLED,
                                             Status.CANCELLED]
    client.post(f"/admin/bookings/{first}/cancel", data={"reason": "Room flooded"})
    assert BookingRepository(conn).get(first)["status_id"] == Status.CANCELLED


def test_missing_things_are_404(client, login, data):
    login("admin@uni.ac.uk")
    for path in ("/admin/bookings/9999", "/admin/resources/9999", "/admin/users/9999"):
        assert client.get(path).status_code == 404
    assert client.post("/admin/bookings/9999/delete").status_code == 404


def test_analytics_filters_with_bad_values_fall_back(client, login, data):
    login("admin@uni.ac.uk")
    html = client.get("/admin/analytics?from=2026-11-20&to=2026-11-01").get_data(as_text=True)
    assert "end date must be after" in html and "<svg" in html


def test_outbox_and_activity_filters(client, login, data, service, make_request):
    service.create(data["alice"], make_request(data["room"]))
    login("admin@uni.ac.uk")
    assert "created" in client.get("/admin/activity?action=created").get_data(as_text=True)
    assert "Booking confirmed" in client.get("/admin/outbox").get_data(as_text=True)


# --------------------------------------------------------------------- staff
def test_staff_day_view_and_bad_date(client, login, conn, data):
    login("staff@uni.ac.uk")
    html = client.get("/staff/?date=nonsense").get_data(as_text=True)
    assert "valid date" in html and TODAY.strftime("%d %b") in html


def test_staff_without_department_sees_a_message(client, login, conn, data):
    conn.execute("UPDATE users SET department_id = NULL WHERE user_id = ?", (data["staff"],))
    login("staff@uni.ac.uk")
    assert "isn't linked to a department" in client.get("/staff/").get_data(as_text=True)
    assert client.get("/staff/analytics").status_code == 302


def test_staff_recurring_rules(client, login, conn, data):
    login("staff@uni.ac.uk")
    form = {"resource_id": data["lab"], "first_date": THURSDAY.isoformat(),
            "start_time": "10:00", "end_time": "11:00", "occurrences": 2, "interval_weeks": 1,
            "reason": "Teaching or workshop", "attendees": 1}
    res = client.post("/staff/recurring", data={**form, "university_id": "1111111"})
    assert "Only admins" in res.get_data(as_text=True)
    page = client.get("/staff/recurring").get_data(as_text=True)
    assert "For someone else" not in page
    client.post("/staff/recurring", data={**form, "form_token": "staff-token-000000001"})
    client.post("/staff/recurring", data={**form, "form_token": "staff-token-000000001"})
    assert BookingRepository(conn).search(user_id=data["staff"])[1] == 2


def test_admin_books_a_series_for_someone_else(client, login, conn, data):
    login("admin@uni.ac.uk")
    client.post("/staff/recurring", data={
        "university_id": "1111111", "resource_id": data["room"],
        "first_date": THURSDAY.isoformat(), "start_time": "10:00", "end_time": "11:00",
        "occurrences": 2, "interval_weeks": 2, "reason": "Teaching or workshop", "attendees": 1})
    rows, total = BookingRepository(conn).search(user_id=data["alice"], order="oldest")
    assert total == 2 and rows[1]["booking_date"] == "2026-12-03"


def test_staff_analytics_export(client, login, conn, data):
    login("staff@uni.ac.uk")
    res = client.get("/staff/analytics/export/by_type.csv")
    assert res.mimetype == "text/csv" and res.get_data(as_text=True).startswith("type,")
    assert client.get("/staff/analytics/export/bogus.csv").status_code == 404


def test_attendance_on_a_future_booking_is_refused_politely(client, login, conn, data):
    r = ResourceRepository(conn).get(data["lab"])
    ResourceRepository(conn).update(data["lab"], r["name"], r["type_id"], r["location"],
                                    r["capacity"], r["accessible"], data["wmg"], 1)
    bid = BookingRepository(conn).create(data["bob"], data["lab"], THURSDAY.isoformat(),
                                         "10:00", "11:00", "Other")
    login("staff@uni.ac.uk")
    res = client.post(f"/staff/bookings/{bid}/attendance", data={"attended": "1"},
                      follow_redirects=True)
    assert "started yet" in res.get_data(as_text=True)
