"""Phase 3, administration: booking search, student / staff records, appeals,
resource tables, active-resource protection and safe closures (impact preview,
then one transaction that cancels what the change breaks)."""

from datetime import datetime
from urllib.parse import quote

import pytest

from booking_system import codes
from booking_system.db import Status
from booking_system.repositories import (
    AttendeeRepository,
    BookingRepository,
    DirectoryRepository,
    ResourceRepository,
    UserRepository,
)
from booking_system.services import BookingError, BookingRequest
from booking_system.services.appeals import AppealService
from booking_system.services.booking import RESOURCE_CHANGE_REASON
from booking_system.services.events import EventService

from .conftest import THURSDAY, TODAY, set_active


def req(resource_id, day=THURSDAY, start="10:00", end="11:00", **kw):
    return BookingRequest(resource_id, day, start, end, kw.pop("reason", "Other"), **kw)


@pytest.fixture
def stu(conn, data):
    DirectoryRepository(conn).add("student", "0000901", "kai@uni.ac.uk", "Kai Lee", "BSc Design")
    return UserRepository(conn).create("0000901", "Kai Lee", "kai@uni.ac.uk", "",
                                       student_number="0000901", verified_at="x")


@pytest.fixture
def camera(conn, data):
    return ResourceRepository(conn).create("Cam 7", data["types"]["Camera"])


def page(client, url):
    return client.get(url).get_data(as_text=True)


# ------------------------------------------------------------ booking search
def test_booking_search_by_email_number_and_reference(client, login, service, data, stu):
    bid = service.create(stu, req(data["room"]))
    service.create(data["bob"], req(data["room2"]))
    login("admin@uni.ac.uk")
    for q in ("kai@uni.ac.uk", "0000901", f"#{bid}"):
        html = page(client, f"/admin/bookings?q={quote(q)}")
        assert f"#{bid}" in html and "Bob Student" not in html, q


def test_booking_filters_combine(client, login, service, data, stu, camera):
    service.create(stu, req(data["room"]))
    service.create(data["staff"], req(data["lab"], booking_type="staff_event", event_capacity=5,
                                      event_title="Python 101"))
    service.create(data["bob"], req(camera))
    login("admin@uni.ac.uk")
    def shown(html):          # resources in the result rows (not the filter options)
        return {name for name in ("Lab 1", "Study Room 1", "Cam 7") if f'<td data-label="Space">{name}<br>' in html}
    assert shown(page(client, "/admin/bookings?category=lab_classroom")) == {"Lab 1"}
    assert shown(page(client, "/admin/bookings?mode=staff_event&role=staff")) == {"Lab 1"}
    html = page(client, f"/admin/bookings?category=physical_device&type_id={data['types']['Camera']}")
    assert shown(html) == {"Cam 7"}
    for label in ("Labs and Classrooms", "Study Rooms", "Physical Devices"):
        assert label in html
    assert "No bookings match" in page(client, "/admin/bookings?category=study_room&mode=device_loan")
    assert "ignored" in page(client, "/admin/bookings?category=bogus")       # bad filter dropped


# ------------------------------------------------------------ records
def test_student_records_include_people_without_an_account(client, login, service, conn, data,
                                                           stu):
    service.create(stu, req(data["room"]))
    login("admin@uni.ac.uk")
    html = page(client, "/admin/records?kind=student")
    assert "New Person" in html and "Kai Lee" in html and "Not registered" in html
    html = page(client, "/admin/records?kind=student&registered=no")
    assert "New Person" in html and "Kai Lee" not in html
    html = page(client, "/admin/records?kind=student&q=0000901")
    assert "Kai Lee" in html and "New Person" not in html


def test_record_counts_come_from_the_identity(service, conn, clock, data, stu):
    done = service.create(stu, req(data["room"], day=TODAY, start="09:00", end="10:00"),
                          enforce_policy=False)
    service.create(stu, req(data["room2"]))
    clock.now = datetime(2026, 11, 18, 10, 30)
    service.set_status(done, Status.COMPLETED)
    rows, total = DirectoryRepository(conn).records("student", text="Kai",
                                                    now_text="2026-11-18T10:30")
    row = rows[0]
    assert (total, row["total_bookings"], row["completed_bookings"], row["upcoming_bookings"]) \
        == (1, 2, 1, 1)


def test_record_detail_shows_history_without_secrets(client, login, service, conn, clock, data,
                                                     stu):
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Python 101"))
    EventService(conn, clock).register(event, stu)
    service.create(stu, req(data["room"], start="12:00", end="13:00"))
    login("admin@uni.ac.uk")
    html = page(client, "/admin/records/student/0000901")
    assert "Kai Lee" in html and "BSc Design" in html and "Python 101" in html
    assert "Study Room 1" in html and "password" not in html.lower()


def test_an_unregistered_person_can_be_restricted_and_lifted(client, login, conn, data):
    login("admin@uni.ac.uk")
    client.post("/admin/records/student/3456789/restriction",
                data={"restricted": "1", "reason": "Damaged a room"})
    record = DirectoryRepository(conn).get("student", "3456789")
    assert (record["is_restricted"], record["restricted_by"]) == (1, "admin")
    client.post("/admin/records/student/3456789/restriction", data={"restricted": "0"})
    assert DirectoryRepository(conn).get("student", "3456789")["is_restricted"] == 0


def test_staff_records_list(client, login, conn, data):
    DirectoryRepository(conn).add("staff", "S810001", "zoe@uni.ac.uk", "Zoe Tutor", "WMG")
    login("admin@uni.ac.uk")
    assert "Zoe Tutor" in page(client, "/admin/records?kind=staff")


# ------------------------------------------------------------ appeals tab
def _restricted_with_appeal(service, conn, clock, stu, data):
    for start in ("09:00", "11:00", "13:00"):
        bid = service.create(stu, req(data["room"], day=TODAY, start=start,
                                      end=f"{int(start[:2]) + 1:02d}:00"), enforce_policy=False)
        clock.now = datetime(2026, 11, 18, 20, 0)
        service.set_status(bid, Status.NO_SHOW)
        clock.now = datetime(2026, 11, 18, 9, 0)
    return AppealService(conn, clock).submit(stu, "I was ill on all three days, sorry.")


def test_appeals_tab_shows_count_history_and_filters(client, login, service, conn, clock, data,
                                                     stu):
    appeal = _restricted_with_appeal(service, conn, clock, stu, data)
    login("admin@uni.ac.uk")
    html = page(client, "/admin/appeals?status=pending")
    assert "I was ill" in html and "3 no-shows" in html
    assert "I was ill" not in page(client, "/admin/appeals?status=approved")
    res = client.post(f"/admin/appeals/{appeal}/decide", data={"decision": "reject", "notes": ""},
                      follow_redirects=True)
    assert res.status_code == 200 and "Say why" in res.get_data(as_text=True)
    assert "pending" in page(client, "/admin/appeals?status=pending")
    decision_url = f"/admin/appeals/{appeal}/decide"
    form = html.split(f'action="{decision_url}"', 1)[1].split("</form>", 1)[0]
    assert 'name="notes"' in form
    assert 'name="decision" value="approve" formnovalidate' in form
    note = "Supporting evidence reviewed."
    client.post(decision_url, data={"decision": "approve", "notes": note})
    assert note in page(client, "/admin/appeals?status=approved")


# ------------------------------------------------------------ resources
def test_resources_are_shown_in_three_tables(client, login, data, camera):
    login("admin@uni.ac.uk")
    html = page(client, "/admin/resources")
    for heading in ("Labs and Classrooms", "Study Rooms", "Physical Devices"):
        assert heading in html
    assert "#1" in html                                         # the camera's unit number


def test_resource_description_specs_and_unit_number(client, login, conn, data, camera):
    other = ResourceRepository(conn).create("Cam 8", data["types"]["Camera"])
    login("admin@uni.ac.uk")
    form = {"name": "Cam 7", "type_id": data["types"]["Camera"], "capacity": 1, "active": "1",
            "accessible": "1", "description": "Mirrorless body with a 24-70 lens",
            "specs": "Sensor: full frame\nVideo: 4K", "device_number": "5"}
    client.post(f"/admin/resources/{camera}", data=form)
    saved = ResourceRepository(conn).get(camera)
    assert saved["description"].startswith("Mirrorless") and saved["device_number"] == 5
    assert '"Video": "4K"' in saved["attributes"]
    res = client.post(f"/admin/resources/{other}", data={**form, "name": "Cam 8"},
                      follow_redirects=True)
    assert "already has unit #5" in res.get_data(as_text=True)


def test_a_resource_in_use_cannot_be_edited(client, login, service, conn, clock, data, camera):
    service.create(data["alice"], req(data["room"], day=TODAY, start="09:00", end="10:00"),
                   enforce_policy=False)
    clock.now = datetime(2026, 11, 18, 9, 30)
    assert service.resource_in_use(data["room"]) is not None
    login("admin@uni.ac.uk")
    res = client.post(f"/admin/resources/{data['room']}", follow_redirects=True, data={
        "name": "Study Room One", "type_id": data["types"]["Study room"], "capacity": 4,
        "active": "1", "accessible": "1"})
    assert "in use" in res.get_data(as_text=True)
    assert ResourceRepository(conn).get(data["room"])["name"] == "Study Room 1"


def test_a_checked_out_device_protects_its_resource(service, clock, data, camera):
    bid = service.create(data["alice"], req(camera))
    clock.now = datetime(2026, 11, 19, 10, 0)
    service.check_out(bid, data["staff"])
    clock.now = datetime(2026, 11, 25, 10, 0)                     # long overdue, still out
    assert service.resource_in_use(camera)["booking_id"] == bid
    with pytest.raises(BookingError) as err:
        set_active(service, camera, False, data["admin"], confirm=True)
    assert err.value.code == codes.RESOURCE_IN_USE


# ------------------------------------------------------------ closures
def test_closure_preview_changes_nothing(service, conn, clock, data, stu):
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Python 101"))
    EventService(conn, clock).register(event, stu)
    impact = service.add_closure(THURSDAY, data["lab"], "Flood", actor_id=data["admin"])
    assert not impact["applied"]
    assert (impact["count"], impact["events"], impact["attendees"]) == (1, 1, 1)
    assert impact["dates"] == [THURSDAY.isoformat()] and impact["resources"] == ["Lab 1"]
    assert service.availability.closure_for(THURSDAY.isoformat(), data["lab"]) is None
    assert BookingRepository(conn).get(event)["status_id"] == Status.CONFIRMED


def test_confirmed_closure_cancels_only_what_it_breaks(service, conn, clock, data, stu):
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Python 101"))
    EventService(conn, clock).register(event, stu)
    hit = service.create(stu, req(data["room"], start="14:00", end="15:00"))
    spared = service.create(data["bob"], req(data["room2"], start="16:00", end="17:00"))
    impact = service.add_closure(THURSDAY, None, "Power cut", "13:30", "16:00",
                                 actor_id=data["admin"], confirm=True)
    assert impact["applied"] and impact["count"] == 1
    bookings = BookingRepository(conn)
    assert bookings.get(hit)["status_id"] == Status.CANCELLED
    assert bookings.get(hit)["cancel_source"] == "closure"
    assert bookings.get(event)["status_id"] == Status.CONFIRMED     # 10:00-11:00, outside
    assert bookings.get(spared)["status_id"] == Status.CONFIRMED
    history = service.events.for_booking(hit)
    assert any(RESOURCE_CHANGE_REASON in e["metadata"] for e in history)
    assert DirectoryRepository(conn).get("student", "0000901")["no_show_count"] == 0


def test_a_whole_day_closure_cancels_events_and_their_places(service, conn, clock, data, stu):
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Python 101"))
    attendee = EventService(conn, clock).register(event, stu)
    service.add_closure(THURSDAY, data["lab"], "Flood", actor_id=data["admin"], confirm=True)
    assert BookingRepository(conn).get(event)["status_id"] == Status.CANCELLED
    assert AttendeeRepository(conn).get_by_id(attendee)["status"] == "cancelled"


def test_a_closure_is_refused_while_an_affected_booking_is_in_progress(service, conn, clock,
                                                                      data):
    service.create(data["alice"], req(data["room"], day=TODAY, start="09:00", end="11:00"),
                   enforce_policy=False)
    clock.now = datetime(2026, 11, 18, 9, 30)
    with pytest.raises(BookingError) as err:
        service.add_closure(TODAY, data["room"], "Leak", actor_id=data["admin"], confirm=True)
    assert err.value.code == codes.RESOURCE_IN_USE
    assert service.availability.closure_for(TODAY.isoformat(), data["room"]) is None


def test_a_failed_closure_rolls_everything_back(service, conn, data, stu, monkeypatch):
    bid = service.create(stu, req(data["room"]))

    def boom(*args, **kwargs):
        raise RuntimeError("mail server down")
    monkeypatch.setattr(service.notifier, "notify", boom)
    with pytest.raises(RuntimeError):
        service.add_closure(THURSDAY, data["room"], "Leak", actor_id=data["admin"], confirm=True)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CONFIRMED
    assert service.availability.closure_for(THURSDAY.isoformat(), data["room"]) is None


def test_narrowing_campus_hours_previews_then_cancels(service, conn, data, stu):
    """Campus hours are for resources booked by opening hours (here equipment)."""
    # specialist equipment is collected and returned in office hours (09:00-16:00)
    late = service.create(stu, req(data["gpu"], start="15:00", end="16:00"))
    early = service.create(data["bob"], req(data["gpu"], start="10:00", end="11:00"))
    for booking_id in (late, early):
        service.approve(booking_id, data["admin"])
    thursday = THURSDAY.weekday()
    impact = service.set_campus_hours({thursday: ("08:00", "15:00", False)}, data["admin"])
    assert not impact["applied"] and impact["count"] == 1
    assert BookingRepository(conn).get(late)["status_id"] == Status.CONFIRMED
    service.set_campus_hours({thursday: ("08:00", "15:00", False)}, data["admin"], confirm=True)
    assert BookingRepository(conn).get(late)["status_id"] == Status.CANCELLED
    assert BookingRepository(conn).get(early)["status_id"] == Status.CONFIRMED


def test_deactivating_a_resource_cancels_its_upcoming_bookings(service, conn, data, stu):
    bid = service.create(stu, req(data["room"]))
    impact = set_active(service, data["room"], False, data["admin"])
    assert not impact["applied"] and impact["count"] == 1
    assert ResourceRepository(conn).get(data["room"])["active"] == 1
    set_active(service, data["room"], False, data["admin"], confirm=True)
    assert ResourceRepository(conn).get(data["room"])["active"] == 0
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CANCELLED


def test_a_change_that_breaks_nothing_applies_at_once(service, conn, data):
    impact = service.add_closure(THURSDAY, data["gpu"], "Service", actor_id=data["admin"])
    assert impact["applied"] and impact["count"] == 0
    assert service.availability.closure_for(THURSDAY.isoformat(), data["gpu"]) is not None


def test_closure_pages_preview_then_confirm(client, login, service, conn, data, stu):
    bid = service.create(stu, req(data["room"]))
    login("admin@uni.ac.uk")
    form = {"closure_date": THURSDAY.isoformat(), "resource_id": data["room"], "reason": "Leak"}
    html = client.post("/admin/availability/closures", data=form).get_data(as_text=True)
    assert "1 booking" in html and "Confirm" in html
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CONFIRMED
    client.post("/admin/availability/closures", data={**form, "confirm": "1"})
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CANCELLED


# ------------------------------------------------------------ device controls
def test_hold_and_release_from_the_booking_page(client, login, service, conn, clock, data, stu,
                                                camera):
    bid = service.create(stu, req(camera))
    clock.now = datetime(2026, 11, 20, 12, 0)
    login("admin@uni.ac.uk")
    assert "Hold device" in page(client, f"/admin/bookings/{bid}")
    client.post(f"/admin/bookings/{bid}/hold", data={"days": "2", "reason": "Ill"})
    assert BookingRepository(conn).get(bid)["hold_until"] == "2026-11-22T12:00"
    client.post(f"/admin/bookings/{bid}/release",
                data={"reason": "Not needed after all", "counts_as_no_show": ""})
    booking = BookingRepository(conn).get(bid)
    assert booking["status_id"] == Status.RELEASED and booking["release_reason"]
    assert DirectoryRepository(conn).get("student", "0000901")["no_show_count"] == 0


def test_loans_page_lists_uncollected_and_blocked_bookings(client, login, service, clock, data,
                                                           camera):
    loan = service.create(data["alice"], req(camera))
    nxt = service.create(data["bob"], req(camera, start="12:00", end="13:00"))
    clock.now = datetime(2026, 11, 19, 10, 0)
    service.check_out(loan, data["staff"])
    clock.now = datetime(2026, 11, 19, 11, 30)
    login("admin@uni.ac.uk")
    html = page(client, "/admin/loans")
    assert f"#{nxt}" in html and "Next booking" in html
