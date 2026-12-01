"""Phase 2, lifecycle: state machine changes, three-strike no-shows, the device
collection window (24 h reminder, 48 h release, holds), returns, events and
history protection. Times use the movable test clock (Europe/London)."""

from datetime import date, datetime, timedelta

import pytest

from booking_system import codes
from booking_system.db import Status
from booking_system.repositories import (
    BookingRepository,
    DirectoryRepository,
    ResourceRepository,
    SettingsRepository,
    UserRepository,
)
from booking_system.services import BookingError, BookingRequest
from booking_system.services.appeals import AppealService
from booking_system.services.events import EventService
from booking_system.services.housekeeping import Housekeeping
from booking_system.validation import ValidationError

from .conftest import THURSDAY, TODAY


def req(resource_id, day=THURSDAY, start="10:00", end="11:00", **kw):
    return BookingRequest(resource_id, day, start, end, kw.pop("reason", "Other"), **kw)


@pytest.fixture
def stu(conn, data):
    """A directory-linked student (counts land on institutional_students)."""
    DirectoryRepository(conn).add("student", "0000901", "kai@uni.ac.uk", "Kai Lee", "")
    return UserRepository(conn).create("0000901", "Kai Lee", "kai@uni.ac.uk", "",
                                       student_number="0000901", verified_at="x")


@pytest.fixture
def camera(conn, data):
    return ResourceRepository(conn).create("Cam 7", data["types"]["Camera"])


@pytest.fixture
def laptop(conn, data):
    return ResourceRepository(conn).create("Laptop 7", data["types"]["Computer"])


def record(conn):
    return DirectoryRepository(conn).get("student", "0000901")


def emails(conn, kind):
    return conn.execute("SELECT COUNT(*) FROM notification_logs WHERE notification_type = ?",
                        (kind,)).fetchone()[0]


def run(conn, clock):
    return Housekeeping(conn, clock).run()


# ------------------------------------------------------------- state machine
def test_rejected_requests_are_rejected_not_cancelled(service, conn, data, laptop):
    bid = service.create(data["alice"], req(laptop))
    service.reject(bid, data["admin"], "Not for that course")
    assert BookingRepository(conn).get(bid)["status_id"] == Status.REJECTED
    assert emails(conn, "request_rejected") == 1
    assert service.create(data["bob"], req(laptop))                 # the slot is free again


def test_cancelled_bookings_cannot_be_reinstated(service, conn, data, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    service.cancel(bid, actor_id=data["alice"])
    with pytest.raises(BookingError) as err:
        service.set_status(bid, Status.CONFIRMED, data["admin"])
    assert err.value.code == codes.INVALID_STATUS_TRANSITION


def test_approval_revalidates_the_booking(service, conn, data, laptop, stu):
    bid = service.create(stu, req(laptop))
    DirectoryRepository(conn).set_restricted("student", "0000901", True)
    with pytest.raises(BookingError) as err:
        service.approve(bid, data["admin"])
    assert err.value.code == codes.BOOKER_RESTRICTED


def test_pending_requests_stay_pending_unless_auto_release_is_on(service, conn, clock, data,
                                                                 laptop):
    bid = service.create(data["alice"], req(laptop))
    clock.now = datetime(2026, 11, 19, 10, 30)
    run(conn, clock)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.PENDING_APPROVAL
    SettingsRepository(conn).set("computer_request_auto_release", True)
    run(conn, clock)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.RELEASED


# ----------------------------------------------------------------- no-show rule
TOMORROW = TODAY + timedelta(days=1)


def _miss(service, clock, user, start, day=TODAY):
    bid = service.create(user, req(service.resources.list()[0]["resource_id"], day=day,
                                   start=start, end=f"{int(start[:2]) + 1:02d}:00"),
                         enforce_policy=False)
    clock.now = datetime.combine(day, datetime.min.time()).replace(hour=20)
    service.set_status(bid, Status.NO_SHOW)
    clock.now = datetime(2026, 11, 18, 9, 0)
    return bid


def _miss_on_two_days(service, clock, user):
    """Two no-shows today, then one tomorrow: the third is the suspension."""
    return [_miss(service, clock, user, "09:00"), _miss(service, clock, user, "11:00"),
            _miss(service, clock, user, "13:00", day=TOMORROW)]


def test_no_shows_on_one_day_warn_and_on_two_days_suspend(service, conn, clock, data, stu):
    later = service.create(stu, req(data["room2"], day=TODAY + timedelta(days=7)))
    for start in ("09:00", "11:00"):
        _miss(service, clock, stu, start)
    assert (record(conn)["no_show_count"], record(conn)["is_restricted"]) == (2, 0)
    assert emails(conn, "no_show") == 2 and emails(conn, "restriction_notice") == 0
    third = _miss(service, clock, stu, "13:00", day=TOMORROW)
    assert (record(conn)["no_show_count"], record(conn)["is_restricted"]) == (3, 1)
    assert record(conn)["restricted_by"] == "no_show_rule"
    # suspended for no_show_ban_days (14) from the day it happened
    assert record(conn)["restricted_until"] == (TOMORROW + timedelta(days=14)).isoformat()
    assert emails(conn, "restriction_notice") == 1
    assert BookingRepository(conn).get(later)["status_id"] == Status.CANCELLED
    clock.now = datetime(2026, 11, 19, 20, 0)
    service.set_status(third, Status.NO_SHOW)                     # same no-show again: no-op
    assert record(conn)["no_show_count"] == 3
    clock.now = datetime(2026, 11, 18, 9, 0)
    with pytest.raises(BookingError) as err:
        service.create(stu, req(data["room2"]))
    assert err.value.code == codes.BOOKER_RESTRICTED


def test_a_suspension_ends_by_itself(service, conn, clock, data, stu):
    _miss_on_two_days(service, clock, stu)
    clock.now = datetime(2026, 12, 3, 12, 0)                      # still the last day
    run(conn, clock)
    assert record(conn)["is_restricted"] == 1
    clock.now = datetime(2026, 12, 4, 8, 0)                       # the day after it ends
    run(conn, clock)
    assert (record(conn)["is_restricted"], record(conn)["no_show_count"]) == (0, 0)
    assert service.create(stu, req(data["room2"], day=date(2026, 12, 7)))


def test_correcting_a_no_show_lifts_an_automatic_restriction(service, conn, clock, data, stu):
    bids = _miss_on_two_days(service, clock, stu)
    clock.now = datetime(2026, 11, 19, 20, 0)
    service.set_status(bids[2], Status.COMPLETED, data["admin"])   # back to one day
    assert (record(conn)["no_show_count"], record(conn)["is_restricted"]) == (2, 0)


def test_correction_does_not_lift_a_manual_restriction(service, conn, clock, data, stu):
    bids = _miss_on_two_days(service, clock, stu)
    AppealService(conn, clock).set_restriction(stu, True, data["admin"], "misuse")
    clock.now = datetime(2026, 11, 19, 20, 0)
    service.set_status(bids[2], Status.COMPLETED, data["admin"])
    assert record(conn)["is_restricted"] == 1


def test_zero_means_no_automatic_restriction(service, conn, clock, data, stu):
    SettingsRepository(conn).set("no_show_ban_days", 0)
    _miss_on_two_days(service, clock, stu)
    assert record(conn)["is_restricted"] == 0


def test_appeal_approval_restores_booking(service, conn, clock, data, stu):
    _miss_on_two_days(service, clock, stu)
    appeals = AppealService(conn, clock)
    appeal = appeals.submit(stu, "I was in hospital for all three of those.")
    appeals.decide(appeal, data["admin"], True, "Seen the letter")
    assert (record(conn)["no_show_count"], record(conn)["is_restricted"]) == (0, 0)
    assert conn.execute("SELECT COUNT(*) FROM no_show_events WHERE forgiven_at IS NOT NULL"
                        ).fetchone()[0] == 3                     # history kept
    assert service.create(stu, req(data["room2"]))


def test_rejecting_an_appeal_needs_notes(service, conn, clock, data, stu):
    _miss_on_two_days(service, clock, stu)
    appeals = AppealService(conn, clock)
    appeal = appeals.submit(stu, "Please reconsider these three no-shows.")
    with pytest.raises(ValidationError):
        appeals.decide(appeal, data["admin"], False, "")
    appeals.decide(appeal, data["admin"], False, "No evidence given")
    assert record(conn)["is_restricted"] == 1


def test_restricted_students_cannot_join_events(service, conn, clock, data, stu):
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Python 101"))
    DirectoryRepository(conn).set_restricted("student", "0000901", True)
    with pytest.raises(BookingError) as err:
        EventService(conn, clock).register(event, stu)
    assert err.value.code == codes.BOOKER_RESTRICTED


# ------------------------------------------------------------ collection window
def test_collection_reminder_at_24h_and_release_at_48h(service, conn, clock, data, camera,
                                                         stu):
    bid = service.create(stu, req(camera, start="10:00", end="12:00"))
    clock.now = datetime(2026, 11, 20, 9, 59)                     # 23h59 after the start
    run(conn, clock)
    assert emails(conn, "collection_reminder") == 0
    clock.now = datetime(2026, 11, 20, 10, 0)
    run(conn, clock)
    run(conn, clock)                                              # twice: still one reminder
    assert emails(conn, "collection_reminder") == 1
    clock.now = datetime(2026, 11, 21, 9, 59)
    run(conn, clock)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CONFIRMED
    clock.now = datetime(2026, 11, 21, 10, 0)
    run(conn, clock)
    run(conn, clock)
    booking = BookingRepository(conn).get(bid)
    assert booking["status_id"] == Status.RELEASED and booking["released_at"]
    assert record(conn)["no_show_count"] == 1                     # counted exactly once
    assert emails(conn, "device_released") == 1


def test_an_uncollected_device_is_not_a_no_show_at_the_start(service, conn, clock, data,
                                                               camera):
    bid = service.create(data["alice"], req(camera))
    clock.now = datetime(2026, 11, 19, 11, 30)
    run(conn, clock)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CONFIRMED


def test_the_collection_window_counts_real_hours_across_the_clock_change(conn, clock, data,
                                                                         camera, stu):
    """Sat 28 Mar 2026 10:00 GMT + 24 real hours = Sun 29 Mar 11:00 BST."""
    from booking_system.services import BookingService
    clock.now = datetime(2026, 3, 27, 9, 0)
    service = BookingService(conn, clock)
    conn.execute("INSERT INTO resource_hours VALUES (?, 5, '08:00', '20:00', 0)", (camera,))
    service.create(stu, req(camera, day=date(2026, 3, 28)))
    clock.now = datetime(2026, 3, 29, 10, 30)
    run(conn, clock)
    assert emails(conn, "collection_reminder") == 0
    clock.now = datetime(2026, 3, 29, 11, 0)
    run(conn, clock)
    assert emails(conn, "collection_reminder") == 1


def test_a_hold_prevents_release_until_it_ends(service, conn, clock, data, camera, stu):
    bid = service.create(stu, req(camera))
    clock.now = datetime(2026, 11, 20, 12, 0)
    service.hold_device(bid, 3, "Student is ill", data["admin"])
    booking = BookingRepository(conn).get(bid)
    assert booking["hold_until"] == "2026-11-23T12:00"
    clock.now = datetime(2026, 11, 22, 10, 0)                     # past 48 h, still held
    run(conn, clock)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CONFIRMED
    clock.now = datetime(2026, 11, 23, 12, 0)                     # hold over: released
    run(conn, clock)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.RELEASED
    assert record(conn)["no_show_count"] == 1


def test_a_hold_cannot_run_into_another_booking(service, conn, clock, data, camera, stu):
    bid = service.create(stu, req(camera))
    service.create(data["bob"], req(camera, day=date(2026, 11, 21)))
    clock.now = datetime(2026, 11, 20, 12, 0)
    with pytest.raises(BookingError) as err:
        service.hold_device(bid, 3, "ill", data["admin"])
    assert err.value.code == codes.BOOKING_CONFLICT
    assert BookingRepository(conn).get(bid)["hold_until"] is None


def test_operational_release_is_not_a_no_show(service, conn, data, camera, stu):
    bid = service.create(stu, req(camera))
    service.release_device(bid, data["admin"], "Lens broken", counts_as_no_show=False)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.RELEASED
    assert record(conn)["no_show_count"] == 0


def test_checked_out_devices_are_never_released(service, conn, clock, data, camera):
    bid = service.create(data["alice"], req(camera))
    clock.now = datetime(2026, 11, 19, 10, 0)
    service.check_out(bid, data["staff"])
    clock.now = datetime(2026, 11, 25, 10, 0)
    run(conn, clock)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CHECKED_OUT
    with pytest.raises(BookingError):
        service.release_device(bid, data["admin"], "x", counts_as_no_show=False)


# ---------------------------------------------------------------- returns
@pytest.mark.parametrize("returned,late", [(datetime(2026, 11, 20, 10, 59), 0),
                                           (datetime(2026, 11, 20, 11, 0), 1),
                                           (datetime(2026, 11, 22, 12, 0), 3)])
def test_days_late_counts_whole_elapsed_days(service, conn, clock, data, camera, returned,
                                             late):
    bid = service.create(data["alice"], req(camera))
    clock.now = datetime(2026, 11, 19, 10, 0)
    service.check_out(bid, data["staff"])
    clock.now = returned
    service.return_device(bid, data["staff"])
    assert BookingRepository(conn).get(bid)["days_late"] == late


def test_returning_twice_changes_nothing(service, conn, clock, data, camera):
    bid = service.create(data["alice"], req(camera))
    clock.now = datetime(2026, 11, 19, 10, 0)
    service.check_out(bid, data["staff"])
    clock.now = datetime(2026, 11, 19, 10, 30)
    service.return_device(bid, data["staff"])
    clock.now = datetime(2026, 11, 21, 10, 30)
    service.return_device(bid, data["staff"])                     # repeated: no error
    booking = BookingRepository(conn).get(bid)
    assert booking["actual_return_at"] == "2026-11-19T10:30" and booking["days_late"] == 0


def test_return_reminders_follow_calendar_days(service, conn, clock, data, camera):
    SettingsRepository(conn).set("max_loan_days", 7)
    bid = service.create(data["alice"], req(camera, start="10:00", end="16:00",
                                            end_date=date(2026, 11, 21)))
    clock.now = datetime(2026, 11, 19, 10, 0)
    service.check_out(bid, data["staff"])
    steps = [(datetime(2026, 11, 19, 18, 0), 0, 0),     # two days before: nothing
             (datetime(2026, 11, 20, 9, 0), 1, 0),      # day before: one reminder
             (datetime(2026, 11, 20, 20, 0), 1, 0),     # same day again: no repeat
             (datetime(2026, 11, 21, 18, 0), 1, 0),     # due day, now late: no reminder
             (datetime(2026, 11, 22, 8, 0), 1, 1),      # day after: overdue reminder
             (datetime(2026, 11, 22, 21, 0), 1, 1),     # same day: no repeat
             (datetime(2026, 11, 23, 8, 0), 1, 2)]      # next day: another one
    for moment, before_due, overdue in steps:
        clock.now = moment
        run(conn, clock)
        assert (emails(conn, "return_reminder"), emails(conn, "overdue_reminder")) == \
            (before_due, overdue), moment
    service.return_device(bid, data["staff"])
    clock.now = datetime(2026, 11, 24, 8, 0)
    run(conn, clock)
    assert emails(conn, "overdue_reminder") == 2


def test_multi_day_loans_follow_the_loan_limit(service, data, camera):
    """Up to 7 days after collection: Thursday morning to the next Thursday at
    16:00 (the desk's last return time) is fine; a day more is not."""
    week = req(camera, start="10:00", end="16:00", end_date=date(2026, 11, 26))
    assert service.check(data["alice"], week) == []
    long = req(camera, start="10:00", end="10:00", end_date=date(2026, 11, 27))
    assert codes.POLICY_LIMIT in [p.code for p in service.check(data["alice"], long)]


# ---------------------------------------------------------------- events
def test_events_need_a_title(service, data):
    with pytest.raises(ValidationError):
        req(data["lab"], booking_type="staff_event", event_capacity=5)


def test_rescheduling_an_event_cancels_its_sign_ups(service, conn, clock, data, stu):
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Lab intro"))
    EventService(conn, clock).register(event, stu)
    service.reschedule(event, req(data["lab"], start="14:00", end="15:00"),
                       actor_id=data["staff"])
    row = conn.execute("SELECT status, cancelled_at FROM event_attendees").fetchone()
    assert row["status"] == "cancelled" and row["cancelled_at"]
    assert BookingRepository(conn).get(event)["sequence"] == 1


def test_hosts_record_attendance_after_the_event(service, conn, clock, data, stu):
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Lab intro"))
    events = EventService(conn, clock)
    attendee = events.register(event, stu)
    with pytest.raises(BookingError):                             # not over yet
        events.mark_attendance(event, attendee, False, data["staff"])
    clock.now = datetime(2026, 11, 19, 12, 0)
    with pytest.raises(BookingError) as err:                      # not the host
        events.mark_attendance(event, attendee, False, data["alice"])
    assert err.value.code == codes.PERMISSION_DENIED
    events.mark_attendance(event, attendee, False, data["staff"])
    events.mark_attendance(event, attendee, False, data["staff"])  # repeated: counted once
    assert record(conn)["no_show_count"] == 1
    events.mark_attendance(event, attendee, True, data["staff"])   # correction
    assert record(conn)["no_show_count"] == 0


# ---------------------------------------------------------------- history
def test_finished_bookings_cannot_be_changed_or_cancelled(service, conn, clock, data,
                                                          make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    clock.now = datetime(2026, 11, 19, 12, 0)
    booking = BookingRepository(conn).get(bid)
    with pytest.raises(BookingError):
        service.cancel(bid, actor_id=data["admin"], is_admin=True)
    with pytest.raises(BookingError):
        service.admin_update(bid, make_request(data["room"], start="12:00", end="13:00"),
                             booking["status_id"], data["admin"])
    with pytest.raises(BookingError):
        service.delete(bid, data["admin"])
    service.set_status(bid, Status.COMPLETED, data["admin"])        # outcomes still allowed
    assert BookingRepository(conn).get(bid)["status_id"] == Status.COMPLETED


def test_housekeeping_never_completes_devices(service, conn, clock, data, camera):
    SettingsRepository(conn).set("checkin_required", False)
    bid = service.create(data["alice"], req(camera))
    clock.now = datetime(2026, 11, 19, 13, 0)
    run(conn, clock)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CONFIRMED


# ------------------------------------------------------------ review follow-ups
def test_collection_closes_when_the_loan_ends_without_a_hold(service, clock, data, camera):
    bid = service.create(data["alice"], req(camera, start="10:00", end="12:00"))
    clock.now = datetime(2026, 11, 20, 16, 0)                     # start + 30 h
    with pytest.raises(BookingError) as err:
        service.check_out(bid, data["staff"])
    assert err.value.code == codes.INVALID_STATUS_TRANSITION


def test_a_device_collected_under_a_hold_is_due_when_the_hold_ends(service, conn, clock, data,
                                                                    camera, stu):
    bid = service.create(stu, req(camera))
    clock.now = datetime(2026, 11, 20, 12, 0)
    service.hold_device(bid, 3, "Student is ill", data["admin"])  # until Mon 23 12:00
    clock.now = datetime(2026, 11, 21, 10, 0)
    service.check_out(bid, data["staff"])
    assert BookingRepository(conn).get(bid)["expected_return_at"] == "2026-11-23T12:00"
    clock.now = datetime(2026, 11, 22, 9, 0)
    run(conn, clock)
    assert (emails(conn, "return_reminder"), emails(conn, "overdue_reminder")) == (1, 0)
    clock.now = datetime(2026, 11, 23, 11, 0)
    service.return_device(bid, data["staff"])
    assert BookingRepository(conn).get(bid)["days_late"] == 0


def test_correcting_a_no_show_never_restricts(service, conn, data, stu):
    """Four no-shows carried over by the upgrade, unrestricted: a correction only
    lowers the count (only a NEW no-show can restrict)."""
    from booking_system.repositories import NoShowRepository
    missed = [BookingRepository(conn).create(stu, data["room"], f"2026-10-0{day}", "10:00",
                                             "11:00", "Other", status_id=Status.NO_SHOW)
              for day in range(1, 5)]                       # (a no-show is for a real booking)
    for source in missed:
        NoShowRepository(conn).add(stu, "student", "0000901", "booking", source)
    service.void_penalty("booking", missed[0], stu)
    assert (record(conn)["no_show_count"], record(conn)["is_restricted"]) == (3, 0)
    assert emails(conn, "restriction_notice") == 0


def test_making_someone_exempt_lifts_an_automatic_restriction(client, login, service, conn,
                                                              clock, data, stu):
    _miss_on_two_days(service, clock, stu)
    assert record(conn)["is_restricted"] == 1
    login("admin@uni.ac.uk")
    client.post(f"/admin/users/{stu}/no-shows/exempt", data={"exempt": "1"})
    assert record(conn)["is_restricted"] == 0


def test_admins_are_told_once_when_a_late_device_blocks_the_next_booking(service, conn, clock,
                                                                         data, camera):
    loan = service.create(data["alice"], req(camera))
    service.create(data["bob"], req(camera, day=date(2026, 11, 20)))
    clock.now = datetime(2026, 11, 19, 10, 0)
    service.check_out(loan, data["staff"])
    clock.now = datetime(2026, 11, 19, 12, 0)                      # an hour late
    run(conn, clock)
    sent = emails(conn, "overdue_conflict")
    run(conn, clock)
    assert sent >= 1 and emails(conn, "overdue_conflict") == sent
    assert BookingRepository(conn).search(resource_id=camera)[1] == 2   # nothing cancelled


def test_a_no_show_release_needs_the_booking_to_have_started(service, data, camera, stu):
    bid = service.create(stu, req(camera))
    with pytest.raises(BookingError):
        service.release_device(bid, data["admin"], "not coming", counts_as_no_show=True)


def test_erasure_clears_event_absences_and_stops_new_ones(service, conn, clock, data, stu):
    from booking_system.services.accounts import AccountService
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Lab intro"))
    events = EventService(conn, clock)
    attendee = events.register(event, stu)
    clock.now = datetime(2026, 11, 19, 12, 0)
    events.mark_attendance(event, attendee, False, data["staff"])
    assert record(conn)["no_show_count"] == 1
    AccountService(conn, clock).delete_or_anonymise(stu, data["admin"])
    assert record(conn)["no_show_count"] == 0
    with pytest.raises(BookingError):
        events.mark_attendance(event, attendee, True, data["staff"])


def test_a_closure_never_cancels_a_booking_that_already_happened(service, conn, data):
    from .test_attendance import booking_at
    done = booking_at(conn, data, "07:30", "08:30")                # today, already over
    service.add_closure(TODAY, data["room"], "Leak", confirm=True,
                        actor_id=data["admin"])
    assert BookingRepository(conn).get(done)["status_id"] == Status.CONFIRMED
