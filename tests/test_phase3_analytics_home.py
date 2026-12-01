"""Phase 3: analytics (KPIs, most booked, demand vs occupancy, outcome rates by
category, underused resources), the home page and the legal pages."""

from datetime import date, datetime

import pytest

from booking_system.db import Status
from booking_system.repositories import (
    AvailabilityRepository,
    BookingRepository,
    DirectoryRepository,
    ResourceRepository,
    UserRepository,
)
from booking_system.services import BookingRequest
from booking_system.services.analytics import AnalyticsService

from .conftest import THURSDAY, TODAY

WEEK = (date(2026, 11, 16), date(2026, 11, 22))


def req(resource_id, day=THURSDAY, start="10:00", end="11:00", **kw):
    return BookingRequest(resource_id, day, start, end, kw.pop("reason", "Other"), **kw)


@pytest.fixture
def camera(conn, data):
    return ResourceRepository(conn).create("Cam 7", data["types"]["Camera"])


@pytest.fixture
def stu(conn, data):
    DirectoryRepository(conn).add("student", "0000901", "kai@uni.ac.uk", "Kai Lee", "BSc")
    return UserRepository(conn).create("0000901", "Kai Lee", "kai@uni.ac.uk", "",
                                       student_number="0000901", verified_at="x")


def raw(conn, data, resource, status, start="10:00", end="11:00", day="2026-11-17", user="alice",
        **extra):
    """A past booking with a known outcome, written directly (history)."""
    bid = BookingRepository(conn).create(data[user], data[resource] if isinstance(resource, str)
                                         else resource, day, start, end, "Other",
                                         status_id=status, **extra)
    return bid


# ------------------------------------------------------------------ analytics
def test_outcomes_by_category_tell_cancellations_apart(service, conn, clock, data, camera):
    raw(conn, data, "room", Status.COMPLETED)
    raw(conn, data, "room", Status.NO_SHOW, start="11:00", end="12:00")
    for source in ("user", "admin", "closure"):
        bid = raw(conn, data, "room2", Status.CONFIRMED, start="13:00", end="14:00",
                  day=f"2026-11-{19 + ('user', 'admin', 'closure').index(source)}")
        BookingRepository(conn).update(bid, status_id=Status.CANCELLED, cancel_source=source)
    raw(conn, data, "room", Status.CONFIRMED, day="2026-11-20")   # unresolved: not counted
    out = raw(conn, data, camera, Status.CONFIRMED, booking_type="device_loan")
    service.penalise(data["alice"], "booking", out)                 # released, uncollected
    BookingRepository(conn).update(out, status_id=Status.RELEASED)
    report = AnalyticsService(conn, clock).report(*WEEK)
    rows = {r["category"]: r for r in report["outcomes_by_category"]}
    rooms = rows["study_room"]
    assert (rooms["resolved"], rooms["completed"], rooms["no_shows"], rooms["user_cancelled"],
            rooms["admin_cancelled"], rooms["closure_cancelled"]) == (5, 1, 1, 1, 1, 1)
    assert rooms["rates"]["no_shows"] == pytest.approx(0.2)
    devices = rows["physical_device"]
    assert (devices["resolved"], devices["uncollected"], devices["no_shows"]) == (1, 1, 0)


def test_most_booked_counts_confirmed_and_completed_only(conn, clock, data):
    raw(conn, data, "room", Status.COMPLETED)
    raw(conn, data, "room", Status.CONFIRMED, start="12:00", end="13:00")
    raw(conn, data, "room2", Status.COMPLETED)
    raw(conn, data, "room2", Status.CANCELLED, start="12:00", end="13:00")
    raw(conn, data, "lab", Status.CONFIRMED, user="staff", booking_type="staff_private")
    report = AnalyticsService(conn, clock).report(*WEEK, category="study_room")
    assert [(r["label"], r["count"]) for r in report["most_booked"]] == \
        [("Study Room 1", 2), ("Study Room 2", 1)]


def test_demand_counts_starts_and_occupancy_counts_hours(conn, clock, data):
    raw(conn, data, "room", Status.COMPLETED, start="10:00", end="13:00")   # a Tuesday
    report = AnalyticsService(conn, clock).report(*WEEK)
    assert report["starts_heatmap"]["cells"][1][10] == 1
    assert sum(report["starts_heatmap"]["cells"][1]) == 1
    assert sum(report["heatmap"]["cells"][1]) == 3


def test_kpis_come_from_the_database(service, conn, clock, data, camera, stu):
    laptop = ResourceRepository(conn).create("Laptop 9", data["types"]["Computer"])
    service.create(data["alice"], req(laptop))                     # pending request
    loan = service.create(data["bob"], req(camera))
    clock.now = datetime(2026, 11, 19, 10, 0)
    service.check_out(loan, data["staff"])
    clock.now = datetime(2026, 11, 19, 12, 0)                      # overdue now
    DirectoryRepository(conn).set_restricted("student", "0000901", True)
    kpis = AnalyticsService(conn, clock).kpis(*WEEK)
    assert (kpis["pending_requests"], kpis["checked_out"], kpis["overdue"],
            kpis["restricted"]) == (1, 1, 1, 1)
    assert kpis["active_resources"] == len(ResourceRepository(conn).list(active_only=True))
    assert kpis["total"] == 2 and kpis["pending_appeals"] == 0


def test_underused_resources_use_open_time_and_skip_zero(conn, clock, data):
    clock.now = datetime(2026, 11, 18, 9, 0)
    for day in range(1, 8):
        raw(conn, data, "room", Status.COMPLETED, day=f"2026-11-{day:02d}")
    for dow in range(7):                                           # the GPU never opens
        AvailabilityRepository(conn).set_resource_hours(data["gpu"], dow, "09:00", "17:00", True)
    rows = AnalyticsService(conn, clock).underused(TODAY)
    by_name = {r["name"]: r for r in rows}
    assert "GPU 1" not in by_name                                  # no open time: not ranked
    room = by_name["Study Room 1"]
    assert room["occupied_minutes"] == 7 * 60
    assert room["utilisation"] == pytest.approx(room["occupied_minutes"] / room["open_minutes"])
    assert rows[0]["utilisation"] <= rows[-1]["utilisation"]


def test_analytics_page_shows_the_new_sections(client, login, data):
    login("admin@uni.ac.uk")
    html = client.get("/admin/analytics?category=study_room").get_data(as_text=True)
    for text in ("Requests waiting", "Most booked resources", "When bookings start",
                 "Cancellations and no-shows by category", "Underused resources",
                 "Uncollected device releases"):
        assert text in html, text


# ------------------------------------------------------------------ home
def test_home_page_explains_the_portal(client, data):
    html = client.get("/").get_data(as_text=True)
    for text in ("Log in", "Register", "Book as a guest", "Labs and Classrooms", "Study Rooms",
                 "Physical Devices", "Free now", "How it works", "Verify", "Students", "Staff",
                 "Verified guests", "48 hours", "two different days", "appeal", "Questions",
                 "Privacy policy", "Terms of service"):
        assert text in html, text


@pytest.mark.parametrize("url,texts", [
    ("/privacy-policy", ["lawful basis", "public task", "Information Commissioner",
                         "ICO data protection fee", "has not been paid",
                         "not publicly accessible", "Right of access", "retention",
                         "Extension requests", "before launch"]),
    ("/terms-of-service", ["Eligibility", "Acceptable use", "Cancelling and rescheduling",
                           "Computer requests", "Collecting and returning devices",
                           "No-shows and restrictions", "Appeals", "closures"]),
])
def test_legal_pages(client, data, url, texts):
    html = client.get(url).get_data(as_text=True)
    for text in texts:
        assert text in html, text
    assert "fully compliant" not in html.lower() and "is exempt" not in html.lower()


def test_legal_pages_are_linked_where_people_agree(client, data):
    for url in ("/register", "/login", "/book"):
        html = client.get(url).get_data(as_text=True)
        assert 'href="/privacy-policy"' in html and 'href="/terms-of-service"' in html, url
