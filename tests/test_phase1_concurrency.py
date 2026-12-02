"""Phase 1, concurrency and rollback.

Concurrency tests use real threads, each with its OWN database connection
(as separate web requests would), released together by a barrier so the
requests genuinely overlap. Rollback tests make a step fail half-way through a
transaction and check that nothing from the earlier steps was kept.
"""

import threading
from datetime import datetime

import pytest

from booking_system import codes
from booking_system.db import Status, connect
from booking_system.passwords import hash_password
from booking_system.repositories import (
    AuditRepository,
    BookingRepository,
    DirectoryRepository,
    EventRepository,
    ResourceRepository,
    SettingsRepository,
    UserRepository,
)
from booking_system.services import BookingError, BookingRequest, BookingService
from booking_system.services.accounts import AccountService
from booking_system.services.events import EventService
from booking_system.services.notifications import Notifier
from booking_system.validation import ValidationError

from .conftest import STRONG, THURSDAY, TODAY, code_from_email


def run_together(db_path, clock, work, n):
    """Run work(conn, i) in n threads at the same moment; collect results/errors."""
    barrier = threading.Barrier(n)
    results = [None] * n

    def worker(i):
        conn = connect(db_path)
        try:
            barrier.wait()
            results[i] = ("ok", work(conn, i))
        except (BookingError, ValidationError) as err:
            results[i] = ("refused", getattr(err, "code", None))
        except Exception as err:  # noqa: BLE001 - any other error is a bug to report
            results[i] = ("crash", repr(err))
        finally:
            conn.close()
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not [r for r in results if r[0] == "crash"], results
    return results


def req(resource_id, start="10:00", end="11:00", day=THURSDAY, **kw):
    return BookingRequest(resource_id, day, start, end, "Other", **kw)


@pytest.fixture
def students(conn, data):
    d, users = DirectoryRepository(conn), UserRepository(conn)
    ids = []
    for i in range(8):
        number = f"00009{i:02d}"
        d.add("student", number, f"c{i}@uni.ac.uk", f"Student {i}", "")
        ids.append(users.create(number, f"Student {i}", f"c{i}@uni.ac.uk", "",
                                student_number=number, verified_at="x"))
    return ids


# ------------------------------------------------------------ double booking
def test_only_one_of_many_simultaneous_bookings_wins(db_path, clock, data, students):
    results = run_together(db_path, clock, lambda c, i: BookingService(c, clock).create(
        students[i], req(data["room"])), 8)
    assert [r[0] for r in results].count("ok") == 1
    assert {r[1] for r in results if r[0] == "refused"} == {codes.BOOKING_CONFLICT}


def test_equipment_request_holds_the_slot_until_review(db_path, conn, clock, data, students):
    results = run_together(db_path, clock, lambda c, i: BookingService(c, clock).create(
        students[i], req(data["gpu"])), len(students))
    requests = [r[1] for r in results if r[0] == "ok"]
    assert len(requests) == 1
    assert {r[1] for r in results if r[0] == "refused"} == {codes.BOOKING_CONFLICT}
    service = BookingService(conn, clock)
    first, = requests
    assert service.bookings.get(first)["status_id"] == Status.PENDING_APPROVAL
    service.reject(first, data["admin"], "Maintenance")
    second = service.create(students[0], req(data["gpu"]))
    service.approve(second, data["admin"])
    assert service.bookings.get(second)["status_id"] == Status.CONFIRMED


def test_unapproved_equipment_request_expires_at_start(service, clock, data):
    booking_id = service.create(data["alice"], req(data["gpu"]))
    clock.now = datetime(2026, 11, 19, 10, 0)
    assert service.expire_requests() == 1
    assert service.bookings.get(booking_id)["status_id"] == Status.REJECTED


def test_moving_equipment_requests_approval_for_the_new_slot(service, data):
    booking_id = service.create(data["alice"], req(data["gpu"]))
    service.approve(booking_id, data["admin"])
    moved = service.reschedule(booking_id, req(data["gpu"], "11:00", "12:00"),
                               actor_id=data["alice"])
    assert (moved["status_id"], moved["start_time"]) == (Status.PENDING_APPROVAL, "11:00")
    assert service.create(data["bob"], req(data["gpu"]))
    with pytest.raises(BookingError) as err:
        service.create(data["bob"], req(data["gpu"], "11:00", "12:00"))
    assert err.value.code == codes.BOOKING_CONFLICT


def test_simultaneous_retries_with_one_key_create_one_booking(db_path, conn, clock, data):
    key = "retry-key-1234567890ab"
    results = run_together(db_path, clock, lambda c, i: BookingService(c, clock).create(
        data["alice"], req(data["room"]), idempotency_key=key), 6)
    ids = {r[1] for r in results if r[0] == "ok"}
    assert len(ids) == 1 and all(r[0] == "ok" for r in results)
    assert BookingRepository(conn).search()[1] == 1


def test_one_key_with_different_payloads_books_once(db_path, conn, clock, data):
    key = "clash-key-1234567890ab"
    starts = ["10:00", "12:00", "14:00", "16:00"]
    results = run_together(db_path, clock, lambda c, i: BookingService(c, clock).create(
        data["alice"], req(data["room"], starts[i], f"{int(starts[i][:2]) + 1}:00"),
        idempotency_key=key), 4)
    assert [r[0] for r in results].count("ok") == 1
    assert {r[1] for r in results if r[0] == "refused"} == {codes.IDEMPOTENCY_CONFLICT}
    assert BookingRepository(conn).search()[1] == 1


# ------------------------------------------------------------- event capacity
def test_last_event_place_goes_to_exactly_one_student(db_path, conn, clock, data, students):
    UserRepository(conn).conn.execute("UPDATE users SET role = 'staff' WHERE user_id = ?",
                                      (data["staff"],))
    event = BookingService(conn, clock).create(
        data["staff"], req(data["lab"], booking_type="staff_event", event_capacity=1,
                               event_title="Workshop"))
    results = run_together(db_path, clock, lambda c, i: EventService(c, clock).register(
        event, students[i]), 8)
    assert [r[0] for r in results].count("ok") == 1
    assert conn.execute("SELECT COUNT(*) FROM event_attendees WHERE status = 'confirmed'"
                        ).fetchone()[0] == 1


# -------------------------------------------------------------------- devices
@pytest.fixture
def camera(conn, data):
    return ResourceRepository(conn).create("Camera 9", data["types"]["Camera"])


def test_a_device_is_handed_out_once(db_path, conn, clock, data, camera):
    service = BookingService(conn, clock)
    first = service.create(data["alice"], req(camera, "10:00", "11:00"))
    second = service.create(data["bob"], req(camera, "11:00", "12:00"))
    clock.now = datetime(2026, 11, 19, 10, 50)          # both loans could be collected now
    loans = [first, second]
    results = run_together(db_path, clock, lambda c, i: BookingService(c, clock).check_out(
        loans[i], data["staff"]), 2)
    assert [r[0] for r in results].count("ok") == 1
    assert {r[1] for r in results if r[0] == "refused"} == {codes.DEVICE_UNAVAILABLE}
    assert conn.execute("SELECT COUNT(*) FROM bookings WHERE status_id = ?",
                        (Status.CHECKED_OUT,)).fetchone()[0] == 1


def test_the_same_loan_is_not_checked_out_twice(db_path, conn, clock, data, camera):
    loan = BookingService(conn, clock).create(data["alice"], req(camera))
    clock.now = datetime(2026, 11, 19, 10, 0)
    results = run_together(db_path, clock, lambda c, i: BookingService(c, clock).check_out(
        loan, data["staff"]), 4)
    assert [r[0] for r in results].count("ok") == 1
    history = AuditRepository(conn).for_target("booking", loan)
    assert sum(1 for h in history if '"to": "checked_out"' in h["metadata"]) == 1


# ------------------------------------------------------- competing changes
def test_cancel_and_reschedule_at_once_stay_consistent(db_path, conn, clock, data):
    bid = BookingService(conn, clock).create(data["alice"], req(data["room"]))

    def work(c, i):
        service = BookingService(c, clock)
        if i == 0:
            return service.cancel(bid, actor_id=data["alice"])
        return service.reschedule(bid, req(data["room"], "15:00", "16:00"),
                                  actor_id=data["alice"])
    run_together(db_path, clock, work, 2)
    booking = BookingRepository(conn).get(bid)
    actions = [h["action"] for h in AuditRepository(conn).for_target("booking", bid)]
    if "rescheduled" in actions:          # moved first, then cancelled
        assert booking["start_time"] == "15:00"
    assert booking["status_id"] == Status.CANCELLED
    assert actions.count("cancelled") == 1


def test_hold_expiry_and_approval_race(db_path, conn, clock, data):
    laptop = ResourceRepository(conn).create("Laptop 9", data["types"]["Computer"])
    SettingsRepository(conn).set("computer_request_auto_release", True)
    bid = BookingService(conn, clock).create(data["alice"], req(laptop))
    clock.now = datetime(2026, 11, 19, 10, 0)            # started, still unanswered

    def work(c, i):
        service = BookingService(c, clock)
        if i == 0:
            from booking_system.db import transaction
            with transaction(c):
                return service.release_expired_holds()
        return service.approve(bid, data["admin"])
    run_together(db_path, clock, work, 2)
    booking = BookingRepository(conn).get(bid)
    assert booking["status_id"] == Status.RELEASED and booking["hold_until"] is None
    released = [h for h in AuditRepository(conn).for_target("booking", bid)
                if '"to": "released"' in h["metadata"]]
    assert len(released) == 1


def test_parallel_housekeeping_counts_a_no_show_once(db_path, conn, clock, data, students):
    from booking_system.services.housekeeping import Housekeeping
    BookingService(conn, clock).create(students[0], req(data["room"], "09:00", "10:00",
                                                        day=TODAY), enforce_policy=False)
    clock.now = datetime(2026, 11, 18, 10, 0)
    run_together(db_path, clock, lambda c, i: Housekeeping(c, clock).run(), 3)
    assert DirectoryRepository(conn).get("student", "0000900")["no_show_count"] == 1
    assert conn.execute("SELECT COUNT(*) FROM audit_logs WHERE metadata LIKE"
                        " '%\"to\": \"no_show\"%'").fetchone()[0] == 1


# ------------------------------------------------------------------ rollback
def boom(*args, **kwargs):
    raise RuntimeError("injected failure")


def counts(conn):
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("bookings", "audit_logs", "notification_logs", "notifications",
                      "event_attendees", "users", "verification_codes")}


def test_failed_audit_undoes_the_booking(service, conn, data, monkeypatch, make_request):
    before = counts(conn)
    monkeypatch.setattr(EventRepository, "add", boom)
    with pytest.raises(RuntimeError):
        service.create(data["alice"], make_request(data["room"]))
    assert counts(conn) == before


def test_failed_notification_undoes_a_cancellation(service, conn, data, monkeypatch,
                                                   make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    before = counts(conn)
    monkeypatch.setattr(Notifier, "notify", boom)
    with pytest.raises(RuntimeError):
        service.cancel(bid, actor_id=data["admin"], is_admin=True)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CONFIRMED
    assert counts(conn) == before


def test_failed_step_undoes_a_reschedule(service, conn, data, monkeypatch, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    monkeypatch.setattr(BookingService, "_offer_waitlist", boom)
    with pytest.raises(RuntimeError):
        service.reschedule(bid, make_request(data["room"], start="15:00", end="16:00"))
    assert BookingRepository(conn).get(bid)["start_time"] == "10:00"


def test_failed_counter_update_undoes_the_no_show(service, conn, clock, data, students,
                                                   monkeypatch):
    bid = service.create(students[0], req(data["room"], "09:00", "10:00", day=TODAY),
                         enforce_policy=False)
    clock.now = datetime(2026, 11, 18, 11, 0)
    monkeypatch.setattr(BookingService, "apply_no_show_rule", boom)
    with pytest.raises(RuntimeError):
        service.set_status(bid, Status.NO_SHOW)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CONFIRMED


def test_failed_step_undoes_an_event_sign_up(service, conn, clock, data, students,
                                             monkeypatch):
    conn.execute("UPDATE users SET role = 'staff' WHERE user_id = ?", (data["staff"],))
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Workshop"))
    before = counts(conn)
    monkeypatch.setattr(Notifier, "notify", boom)
    with pytest.raises(RuntimeError):
        EventService(conn, clock).register(event, students[0])
    assert counts(conn) == before


def test_failed_step_undoes_an_admin_move(service, conn, data, monkeypatch, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    monkeypatch.setattr(Notifier, "notify", boom)
    with pytest.raises(RuntimeError):
        service.admin_update(bid, make_request(data["room2"]), Status.CONFIRMED,
                             data["admin"])
    assert BookingRepository(conn).get(bid)["resource_id"] == data["room"]


def test_failed_linking_keeps_the_guest_record_and_the_code(conn, clock, data, monkeypatch):
    DirectoryRepository(conn).add("student", "0000777", "g7@uni.ac.uk", "Guest Seven", "")
    accounts = AccountService(conn, clock)
    from booking_system.db import transaction
    with transaction(conn):
        guest_id, _ = accounts.guest_identity("student", "0000777", "g7@uni.ac.uk")
    accounts.start_registration("student", "0000777", "g7@uni.ac.uk", hash_password(STRONG),
                                "nonce-abcdefghijklmnop")
    code = code_from_email(conn, "g7@uni.ac.uk")
    monkeypatch.setattr(AuditRepository, "add", boom)
    with pytest.raises(RuntimeError):
        accounts.complete_registration("g7@uni.ac.uk", code, "nonce-abcdefghijklmnop")
    guest = UserRepository(conn).get(guest_id)
    assert guest["is_guest"] == 1 and guest["password_hash"] == ""
    assert conn.execute("SELECT used_at FROM verification_codes WHERE email = 'g7@uni.ac.uk'"
                        " ORDER BY code_id DESC").fetchone()[0] is None
    monkeypatch.undo()
    accounts.complete_registration("g7@uni.ac.uk", code, "nonce-abcdefghijklmnop")
    assert UserRepository(conn).get(guest_id)["is_guest"] == 0
