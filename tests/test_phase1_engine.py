"""Phase 1, booking engine: the state machine and error codes, booking types,
device loans, computer requests with holds, staff events with attendee
capacity, the directory's no-show counter, appeals and restrictions."""

from datetime import date, datetime

import pytest

from booking_system import codes
from booking_system.db import Status
from booking_system.repositories import (
    AuditRepository,
    BookingRepository,
    DirectoryRepository,
    ResourceRepository,
    SettingsRepository,
    UserRepository,
)
from booking_system.services import BookingError, BookingRequest
from booking_system.services.appeals import AppealService
from booking_system.services.events import EventService
from booking_system.validation import ValidationError

from .conftest import THURSDAY, TODAY


@pytest.fixture
def people(conn, data):
    """Directory-linked people: two students and a member of staff."""
    d, users = DirectoryRepository(conn), UserRepository(conn)
    d.add("student", "0000101", "s1@uni.ac.uk", "Stu One", "MSc AI")
    d.add("student", "0000102", "s2@uni.ac.uk", "Stu Two", "MSc AI")
    d.add("staff", "S000201", "t1@uni.ac.uk", "Tea Cher", "WMG")
    return {
        "s1": users.create("0000101", "Stu One", "s1@uni.ac.uk", "", student_number="0000101",
                           verified_at="2026-11-01"),
        "s2": users.create("0000102", "Stu Two", "s2@uni.ac.uk", "", student_number="0000102",
                           verified_at="2026-11-01"),
        "t1": users.create("S000201", "Tea Cher", "t1@uni.ac.uk", "", role="staff",
                           staff_id="S000201", verified_at="2026-11-01"),
    }


def request(resource_id, start="10:00", end="11:00", day=THURSDAY, **kw):
    return BookingRequest(resource_id, day, start, end, kw.pop("reason", "Other"),
                          kw.pop("attendees", 1), **kw)


def problem_codes(service, user_id, req, **kw):
    return [p.code for p in service.check(user_id, req, **kw)]


# ---------------------------------------------------------------- error codes
def test_every_rule_has_a_stable_code(service, conn, data, make_request):
    service.create(data["bob"], make_request(data["room"]))
    assert codes.BOOKING_CONFLICT in problem_codes(service, data["alice"],
                                                   make_request(data["room"]))
    assert problem_codes(service, data["alice"], make_request(999)) == [codes.RESOURCE_NOT_FOUND]
    assert codes.CAPACITY_EXCEEDED in problem_codes(service, data["alice"],
                                                    make_request(data["room"], start="12:00",
                                                                 end="13:00", attendees=9))
    assert codes.OUTSIDE_OPENING_HOURS in problem_codes(
        service, data["alice"], make_request(data["room"], start="06:00", end="07:00"))
    conn.execute("UPDATE resources SET active = 0 WHERE resource_id = ?", (data["lab"],))
    assert codes.RESOURCE_INACTIVE in problem_codes(service, data["alice"],
                                                    make_request(data["lab"]))
    err = BookingError(service.check(data["alice"], make_request(data["room"])))
    assert err.code == codes.BOOKING_CONFLICT and err.status == 409


def test_restriction_and_policy_codes(service, conn, data, people, make_request):
    DirectoryRepository(conn).set_restricted("student", "0000101", True)
    assert codes.BOOKER_RESTRICTED in problem_codes(service, people["s1"],
                                                    make_request(data["room"]))
    assert codes.POLICY_LIMIT in problem_codes(service, data["alice"],
                                               make_request(data["room"], day=date(2027, 3, 1)))


def test_clock_change_times_are_invalid(service, conn, data):
    """On 25 Oct 2026 the UK clocks go back at 02:00, so 01:30 happens twice."""
    conn.execute("INSERT INTO resource_hours VALUES (?, 6, '00:00', '24:00', 0)", (data["room"],))
    req = request(data["room"], "01:00", "01:30", day=date(2026, 10, 25))
    assert codes.INVALID_TIME_RANGE in problem_codes(service, data["alice"], req,
                                                     enforce_policy=False)
    spring = request(data["room"], "01:30", "02:30", day=date(2026, 3, 29))
    assert codes.INVALID_TIME_RANGE in problem_codes(service, data["alice"], spring,
                                                     enforce_policy=False)
    normal = request(data["room"], "10:00", "11:00", day=date(2026, 10, 25))
    assert codes.INVALID_TIME_RANGE not in problem_codes(service, data["alice"], normal,
                                                         enforce_policy=False)


# --------------------------------------------------------- types and roles
def test_students_cannot_make_staff_bookings(service, data, people):
    req = request(data["lab"], booking_type="staff_private")
    assert codes.UNAUTHORISED_BOOKING_TYPE in problem_codes(service, people["s1"], req)
    assert problem_codes(service, people["t1"], req) == []


def test_booking_type_must_suit_the_resource(service, data, people):
    req = request(data["room"], booking_type="staff_event", event_capacity=2,
                  event_title="Workshop")
    assert codes.UNAUTHORISED_BOOKING_TYPE in problem_codes(service, people["t1"], req)
    camera = ResourceRepository(service.conn).create("Cam", data["types"]["Camera"])
    req = request(camera, booking_type="standard")
    assert codes.UNAUTHORISED_BOOKING_TYPE in problem_codes(service, data["alice"], req)
    req = request(data["gpu"], booking_type="device_loan")   # in-place equipment isn't lent
    assert codes.UNAUTHORISED_BOOKING_TYPE in problem_codes(service, data["alice"], req)


def test_the_resource_decides_the_type_when_none_is_given(service, conn, data):
    equipment = BookingRepository(conn).get(service.create(data["alice"], request(data["gpu"])))
    assert (equipment["booking_type"], equipment["status_id"]) == (
        "equipment_request", Status.PENDING_APPROVAL)
    camera = ResourceRepository(conn).create("Cam", data["types"]["Camera"])
    bid = service.create(data["bob"], request(camera))
    booking = BookingRepository(conn).get(bid)
    assert booking["booking_type"] == "device_loan"
    assert booking["expected_return_at"] == f"{THURSDAY.isoformat()}T11:00"


# ----------------------------------------------------------- state machine
def test_invalid_transitions_are_refused_with_a_code(service, conn, clock, data, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    service.cancel(bid, actor_id=data["alice"])
    with pytest.raises(BookingError) as err:
        service.cancel(bid, actor_id=data["alice"])
    assert err.value.code == codes.INVALID_STATUS_TRANSITION
    clock.now = datetime(2026, 11, 19, 12, 0)
    with pytest.raises(BookingError) as err:
        service.set_status(bid, Status.NO_SHOW)              # cancelled can't be a no-show
    assert err.value.code == codes.INVALID_STATUS_TRANSITION


def test_completed_bookings_cannot_be_cancelled_or_completed_again(service, conn, clock, data,
                                                                  make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    clock.now = datetime(2026, 11, 19, 12, 0)
    service.set_status(bid, Status.COMPLETED)
    for target in (Status.CANCELLED, Status.CHECKED_OUT, Status.RETURNED):
        with pytest.raises(BookingError):
            service.set_status(bid, target)
    service.set_status(bid, Status.COMPLETED)                # same status: nothing happens
    history = [r["action"] for r in AuditRepository(conn).for_target("booking", bid)]
    assert history.count("status_changed") == 1


def test_every_transition_is_audited_with_from_and_to(service, conn, data, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    service.cancel(bid, actor_id=data["alice"], reason="plans changed")
    row = next(r for r in AuditRepository(conn).for_target("booking", bid)
               if r["action"] == "cancelled")
    assert '"from": "confirmed"' in row["metadata"] and '"to": "cancelled"' in row["metadata"]
    assert row["actor_role"] == "student"


# ------------------------------------------------------------ no-show counter
def _no_show_count(conn, number):
    return DirectoryRepository(conn).get("student", number)["no_show_count"]


def test_no_show_counter_follows_every_path(service, conn, clock, data, people):
    one = service.create(people["s1"], request(data["room"], "09:00", "10:00", day=TODAY),
                         enforce_policy=False)
    two = service.create(people["s1"], request(data["room2"], "10:00", "11:00", day=TODAY),
                         enforce_policy=False)
    clock.now = datetime(2026, 11, 18, 11, 0)
    service.set_status(one, Status.NO_SHOW)
    conn.execute("UPDATE resources SET department_id = ? WHERE resource_id = ?",
                 (data["wmg"], data["room2"]))                     # the staff's department
    service.mark_attendance(two, attended=False, actor_id=data["staff"])
    assert _no_show_count(conn, "0000101") == 2
    service.mark_attendance(two, attended=True, actor_id=data["staff"])     # correction
    assert _no_show_count(conn, "0000101") == 1
    service.set_status(one, Status.NO_SHOW)                                   # no change
    assert _no_show_count(conn, "0000101") == 1
    with pytest.raises(BookingError):                    # history can't be deleted
        service.delete(one, data["admin"])
    assert _no_show_count(conn, "0000101") == 1


def test_housekeeping_no_shows_count_on_the_record(conn, clock, data, people, service):
    from booking_system.services.housekeeping import Housekeeping
    service.create(people["s1"], request(data["room"], "09:00", "10:00", day=TODAY),
                   enforce_policy=False)
    clock.now = datetime(2026, 11, 18, 10, 0)
    Housekeeping(conn, clock).run()
    assert _no_show_count(conn, "0000101") == 1


# ------------------------------------------------------------------- devices
@pytest.fixture
def camera(conn, data):
    return ResourceRepository(conn).create("Camera 1", data["types"]["Camera"], "Media desk")


def test_device_loan_checkout_and_return(service, conn, clock, data, camera):
    bid = service.create(data["alice"], request(camera, "10:00", "12:00"))
    with pytest.raises(BookingError) as err:                 # not collectable yet
        service.check_out(bid, data["staff"])
    assert err.value.code == codes.INVALID_STATUS_TRANSITION
    clock.now = datetime(2026, 11, 19, 9, 50)
    service.check_out(bid, data["staff"])
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CHECKED_OUT
    clock.now = datetime(2026, 11, 20, 12, 0)                # 24 h after it was due
    service.return_device(bid, data["staff"])
    loan = BookingRepository(conn).get(bid)
    assert loan["status_id"] == Status.RETURNED and loan["days_late"] == 1
    assert loan["actual_return_at"] == "2026-11-20T12:00"


def test_only_checked_out_devices_can_be_returned(service, data, camera):
    bid = service.create(data["alice"], request(camera))
    with pytest.raises(BookingError) as err:
        service.return_device(bid, data["staff"])
    assert err.value.code == codes.INVALID_STATUS_TRANSITION


def test_cancelled_loans_cannot_be_checked_out(service, clock, data, camera):
    bid = service.create(data["alice"], request(camera))
    service.cancel(bid, actor_id=data["alice"])
    clock.now = datetime(2026, 11, 19, 10, 0)
    with pytest.raises(BookingError):
        service.check_out(bid, data["staff"])


def test_an_overdue_device_blocks_new_bookings_until_returned(service, conn, clock, data, camera):
    first = service.create(data["alice"], request(camera, "10:00", "11:00"))
    clock.now = datetime(2026, 11, 19, 10, 0)
    service.check_out(first, data["staff"])
    clock.now = datetime(2026, 11, 19, 13, 0)                # 2 hours overdue
    later = request(camera, "14:00", "15:00")
    assert codes.DEVICE_UNAVAILABLE in problem_codes(service, data["bob"], later)
    assert camera not in [r["resource_id"] for r in
                          service.find_available(THURSDAY, "14:00", "15:00")]
    service.return_device(first, data["staff"])
    assert problem_codes(service, data["bob"], later) == []


# ------------------------------------------------------- computer requests
@pytest.fixture
def laptop(conn, data):
    return ResourceRepository(conn).create("Laptop 1", data["types"]["Computer"], "IT desk")


def test_computer_requests_wait_for_approval(service, conn, data, laptop):
    bid = service.create(data["alice"], request(laptop))
    booking = BookingRepository(conn).get(bid)
    assert booking["status_id"] == Status.PENDING_APPROVAL
    assert booking["booking_type"] == "computer_request"
    assert booking["hold_until"] is None
    # the request reserves the computer while it waits for a decision
    assert codes.BOOKING_CONFLICT in problem_codes(service, data["bob"], request(laptop))
    service.approve(bid, data["admin"])
    approved = BookingRepository(conn).get(bid)
    assert approved["status_id"] == Status.CONFIRMED and approved["hold_until"] is None


def test_rejected_requests_free_the_computer(service, conn, data, laptop):
    bid = service.create(data["alice"], request(laptop))
    service.reject(bid, data["admin"], "Not available for that course")
    assert BookingRepository(conn).get(bid)["status_id"] == Status.REJECTED
    assert problem_codes(service, data["bob"], request(laptop)) == []


def test_expired_holds_are_released(service, conn, clock, data, laptop):
    SettingsRepository(conn).set("computer_request_auto_release", True)
    bid = service.create(data["alice"], request(laptop))
    clock.now = datetime(2026, 11, 19, 10, 0)
    with pytest.raises(BookingError) as err:
        service.approve(bid, data["admin"])
    assert err.value.code == codes.HOLD_EXPIRED
    assert BookingRepository(conn).get(bid)["status_id"] == Status.RELEASED


def test_housekeeping_releases_expired_holds(conn, clock, data, laptop, service):
    from booking_system.services.housekeeping import Housekeeping
    SettingsRepository(conn).set("computer_request_auto_release", True)
    bid = service.create(data["alice"], request(laptop))
    clock.now = datetime(2026, 11, 19, 10, 1)
    assert Housekeeping(conn, clock).run()["released"] == 1
    assert BookingRepository(conn).get(bid)["status_id"] == Status.RELEASED


def test_idempotent_create_returns_the_same_booking(service, conn, data, make_request):
    key = "k" * 22
    first = service.create(data["alice"], make_request(data["room"]), idempotency_key=key)
    again = service.create(data["alice"], make_request(data["room"]), idempotency_key=key)
    assert first == again and BookingRepository(conn).search()[1] == 1
    with pytest.raises(BookingError) as err:                 # same key, different request
        service.create(data["alice"], make_request(data["room"], start="12:00", end="13:00"),
                       idempotency_key=key)
    assert err.value.code == codes.IDEMPOTENCY_CONFLICT
    with pytest.raises(BookingError) as err:                 # same key, someone else
        service.create(data["bob"], make_request(data["room"]), idempotency_key=key)
    assert err.value.code == codes.IDEMPOTENCY_CONFLICT


# ---------------------------------------------------------------- staff events
@pytest.fixture
def event(service, conn, data, people):
    return service.create(people["t1"], request(data["lab"], "14:00", "16:00",
                                                booking_type="staff_event", event_capacity=2,
                                                event_title="Workshop",
                                                reason="Teaching or workshop"))


def test_staff_event_capacity_cannot_exceed_the_room(service, data, people):
    req = request(data["lab"], booking_type="staff_event", event_capacity=31,
                  event_title="Workshop")
    assert codes.CAPACITY_EXCEEDED in problem_codes(service, people["t1"], req)


def test_students_sign_up_to_events(conn, clock, data, people, event):
    events = EventService(conn, clock)
    events.register(event, people["s1"])
    events.register(event, people["s2"])
    d = DirectoryRepository(conn)
    d.add("student", "0000103", "s3@uni.ac.uk", "Stu Three", "")
    s3 = UserRepository(conn).create("0000103", "Stu Three", "s3@uni.ac.uk", "",
                                     student_number="0000103", verified_at="x")
    with pytest.raises(BookingError) as err:
        events.register(event, s3)
    assert err.value.code == codes.CAPACITY_EXCEEDED
    events.cancel(event, people["s1"])                       # frees a place
    events.register(event, s3)
    rows = conn.execute("SELECT student_number, status FROM event_attendees"
                        " WHERE booking_id = ? ORDER BY student_number", (event,)).fetchall()
    assert [tuple(r) for r in rows] == [("0000101", "cancelled"), ("0000102", "confirmed"),
                                        ("0000103", "confirmed")]


def test_signing_up_again_reuses_the_record(conn, clock, data, people, event):
    events = EventService(conn, clock)
    events.register(event, people["s1"])
    events.cancel(event, people["s1"])
    events.register(event, people["s1"])
    assert conn.execute("SELECT COUNT(*) FROM event_attendees WHERE booking_id = ?",
                        (event,)).fetchone()[0] == 1
    with pytest.raises(BookingError) as err:
        events.register(event, people["s1"])
    assert err.value.code == codes.BOOKING_CONFLICT


def test_only_verified_students_can_sign_up(conn, clock, data, people, event):
    events = EventService(conn, clock)
    for who in (data["alice"], people["t1"]):          # a legacy account, a member of staff
        with pytest.raises(BookingError) as err:
            events.register(event, who)
        assert err.value.code in (codes.IDENTITY_VERIFICATION_FAILED,
                                  codes.UNAUTHORISED_BOOKING_TYPE)


def test_cancelling_an_event_cancels_its_sign_ups(service, conn, clock, data, people, event):
    EventService(conn, clock).register(event, people["s1"])
    service.cancel(event, actor_id=people["t1"])
    assert conn.execute("SELECT status FROM event_attendees WHERE booking_id = ?",
                        (event,)).fetchone()[0] == "cancelled"


def test_no_sign_ups_after_an_event_starts(conn, clock, data, people, event):
    clock.now = datetime(2026, 11, 19, 14, 5)
    with pytest.raises(BookingError):
        EventService(conn, clock).register(event, people["s1"])


# ------------------------------------------------------- appeals / restriction
def test_appeal_approval_forgives_no_shows_and_lifts_restriction(service, conn, clock, data,
                                                                 people):
    bid = service.create(people["s1"], request(data["room"], "09:00", "10:00", day=TODAY),
                         enforce_policy=False)
    clock.now = datetime(2026, 11, 18, 11, 0)
    service.set_status(bid, Status.NO_SHOW)
    appeals = AppealService(conn, clock)
    appeals.set_restriction(people["s1"], True, data["admin"], "repeated no-shows")
    appeal_id = appeals.submit(people["s1"], "I was in hospital that morning.")
    with pytest.raises(BookingError):                    # one pending appeal at a time
        appeals.submit(people["s1"], "Another appeal about it.")
    with pytest.raises(BookingError) as err:             # only admins decide
        appeals.decide(appeal_id, people["t1"], True, "ok")
    assert err.value.code == codes.PERMISSION_DENIED
    appeals.decide(appeal_id, data["admin"], True, "Hospital letter seen")
    record = DirectoryRepository(conn).get("student", "0000101")
    assert record["no_show_count"] == 0 and record["is_restricted"] == 0
    appeal = conn.execute("SELECT * FROM no_show_appeals WHERE appeal_id = ?",
                          (appeal_id,)).fetchone()
    assert appeal["status"] == "approved" and appeal["reviewed_by"] == data["admin"]
    assert appeal["reviewed_at"]
    with pytest.raises(BookingError):                    # decided once only
        appeals.decide(appeal_id, data["admin"], False, "changed my mind")


def test_rejected_appeal_changes_nothing(service, conn, clock, data, people):
    bid = service.create(people["s1"], request(data["room"], "09:00", "10:00", day=TODAY),
                         enforce_policy=False)
    clock.now = datetime(2026, 11, 18, 11, 0)
    service.set_status(bid, Status.NO_SHOW)
    appeals = AppealService(conn, clock)
    appeal_id = appeals.submit(people["s1"], "My alarm did not go off, sorry.")
    appeals.decide(appeal_id, data["admin"], False, "No grounds")
    assert DirectoryRepository(conn).get("student", "0000101")["no_show_count"] == 1


def test_appeals_need_a_reason_and_a_verified_identity(conn, clock, data, people):
    appeals = AppealService(conn, clock)
    with pytest.raises(ValidationError):
        appeals.submit(people["s1"], "short")
    with pytest.raises(BookingError) as err:
        appeals.submit(data["alice"], "A legacy account without a record.")
    assert err.value.code == codes.IDENTITY_VERIFICATION_FAILED


# ------------------------------------------------------------- review fixes
def test_admin_edit_cannot_skip_the_loan_steps(service, conn, clock, data, camera, laptop,
                                               make_request):
    loan = service.create(data["alice"], request(camera))
    pending = service.create(data["bob"], request(laptop))
    clock.now = datetime(2026, 11, 19, 10, 0)
    for bid, status in ((loan, Status.CHECKED_OUT), (loan, Status.RETURNED),
                        (pending, Status.CONFIRMED), (pending, Status.RELEASED)):
        with pytest.raises(BookingError) as err:
            service.set_status(bid, status, data["admin"])
        assert err.value.code == codes.INVALID_STATUS_TRANSITION
        booking = BookingRepository(conn).get(bid)
        with pytest.raises(BookingError):
            service.admin_update(bid, service.request_for(booking), status, data["admin"])


def test_analytics_count_released_requests_as_free_and_returns_as_attended(service, conn,
                                                                           clock, data, camera,
                                                                           laptop):
    from booking_system.services.analytics import AnalyticsService
    SettingsRepository(conn).set("computer_request_auto_release", True)
    released = service.create(data["alice"], request(laptop, "10:00", "12:00"))
    loan = service.create(data["bob"], request(camera, "10:00", "11:00"))
    clock.now = datetime(2026, 11, 19, 10, 0)
    service.release_expired_holds()
    service.check_out(loan, data["staff"])
    clock.now = datetime(2026, 11, 19, 11, 0)
    service.return_device(loan, data["staff"])
    assert BookingRepository(conn).get(released)["status_id"] == Status.RELEASED
    summary = AnalyticsService(conn, clock).report(THURSDAY, THURSDAY)["summary"]
    assert summary["booked_hours"] == 1                  # the released 2h are not "used"
    assert summary["no_show_rate"] == 0 and summary["attended"] == 1


def test_erasing_an_account_clears_its_no_show_count(service, conn, clock, data, people):
    from booking_system.services.accounts import AccountService
    bid = service.create(people["s1"], request(data["room"], "09:00", "10:00", day=TODAY),
                         enforce_policy=False)
    clock.now = datetime(2026, 11, 18, 11, 0)
    service.set_status(bid, Status.NO_SHOW)
    assert _no_show_count(conn, "0000101") == 1
    AccountService(conn, clock).anonymise(people["s1"], data["admin"])
    assert _no_show_count(conn, "0000101") == 0


def test_staff_page_offers_attendance_only_for_rooms(app, conn, clock, data, camera, service):
    conn.execute("UPDATE users SET role = 'staff' WHERE user_id = ?", (data["staff"],))
    conn.execute("UPDATE resources SET department_id = ? WHERE resource_id IN (?, ?)",
                 (data["wmg"], camera, data["room"]))
    service.create(data["alice"], request(camera, "09:00", "09:30", day=TODAY),
                   enforce_policy=False)
    service.create(data["bob"], request(data["room"], "08:00", "08:30", day=TODAY),
                   enforce_policy=False)
    client = app.test_client()
    client.post("/login", data={"email": "staff@uni.ac.uk", "password": "password123"})
    html = client.get(f"/staff/?date={TODAY.isoformat()}").get_data(as_text=True)
    assert html.count('name="attended" value="1"') == 1


def test_an_approved_computer_request_cannot_be_moved_without_approval(service, conn, data,
                                                                     laptop):
    bid = service.create(data["alice"], request(laptop))
    service.approve(bid, data["admin"])
    with pytest.raises(BookingError) as err:
        service.reschedule(bid, request(laptop, "14:00", "15:00"), actor_id=data["alice"])
    assert err.value.code == codes.INVALID_STATUS_TRANSITION
    assert BookingRepository(conn).get(bid)["start_time"] == "10:00"


def test_erasure_scrubs_event_sign_ups(service, conn, clock, data, people, event):
    from booking_system.repositories import AttendeeRepository
    from booking_system.services.accounts import AccountService
    EventService(conn, clock).register(event, people["s1"])
    AccountService(conn, clock).anonymise(people["s1"], data["admin"])
    row = AttendeeRepository(conn).for_event(event)[0]
    assert row["status"] == "cancelled" and row["user_id"] is None
    assert row["student_number"] is None                      # unlinked from the record
    assert "s1@uni.ac.uk" not in (row["student_email"], row["student_name"])
    assert row["student_name"] == "Deleted user"


def test_closures_are_audited_in_the_same_transaction(service, conn, data, monkeypatch):
    from booking_system.repositories import AuditRepository as Audit
    service.add_closure(THURSDAY, data["room"], "Painting", actor_id=data["admin"])
    assert conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action = 'availability_changed'"
                        ).fetchone()[0] == 1

    def boom(*a, **k):
        raise RuntimeError("audit down")
    monkeypatch.setattr(Audit, "add", boom)
    with pytest.raises(RuntimeError):
        service.add_closure(THURSDAY, data["lab"], "Painting", actor_id=data["admin"])
    assert conn.execute("SELECT COUNT(*) FROM closures").fetchone()[0] == 1
