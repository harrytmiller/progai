"""Round 5: device collection days set by an admin, devices at a time (students
one, staff three and a request for more), requests / appeals everywhere they
apply (guests included), more notifications (OTP, welcome, security, loans,
admin alerts), and the demo data following every rule."""

import sqlite3
from datetime import date, datetime, timedelta

import pytest

import seed
from booking_system import codes
from booking_system.db import Status, connect, init_db
from booking_system.repositories import (
    AppealRepository,
    AvailabilityRepository,
    BookingRepository,
    DirectoryRepository,
    ExtensionRepository,
    ResourceRepository,
    SettingsRepository,
    UserRepository,
)
from booking_system.services import BookingError, BookingRequest, BookingService
from booking_system.services.accounts import AccountService
from booking_system.services.appeals import AppealService
from booking_system.services.housekeeping import Housekeeping

from .conftest import PASSWORD, PW_HASH, STRONG, THURSDAY, code_from_email

FRIDAY, SATURDAY = date(2026, 11, 20), date(2026, 11, 21)
MONDAY, TUESDAY = date(2026, 11, 23), date(2026, 11, 24)
WEEKDAYS = [0, 1, 2, 3, 4]


def loan(rid, day=THURSDAY, start="10:00", end_day=None, end="12:00", **kw):
    return BookingRequest(rid, day, start, end, kw.pop("reason", "Other"),
                          end_date=end_day or day, **kw)


def emails(conn, kind, to=None):
    sql = "SELECT COUNT(*) FROM notification_logs WHERE notification_type = ?"
    return conn.execute(sql + (" AND recipient_email = ?" if to else ""),
                        (kind, to) if to else (kind,)).fetchone()[0]


def status(conn, bid):
    return BookingRepository(conn).get(bid)["status_id"]


@pytest.fixture
def cams(conn, data):
    repo = ResourceRepository(conn)
    return [repo.create(f"Cam {n}", data["types"]["Camera"], device_number=n)
            for n in range(1, 6)]


@pytest.fixture
def stu(conn, data):
    """A student whose account is linked to their university record."""
    DirectoryRepository(conn).add("student", "0000901", "rio@uni.ac.uk", "Rio Student", "MSc")
    return UserRepository(conn).create("0000901", "Rio Student", "rio@uni.ac.uk", PW_HASH,
                                       student_number="0000901",
                                       verified_at="2026-11-01T00:00:00")


def three_loans_and_a_request(service, data, cams, day=THURSDAY):
    for cam in cams[:3]:
        service.create(data["staff"], loan(cam, day), role="staff")
    return service.create(data["staff"], loan(cams[3], day), role="staff",
                          request_note="A workshop with four groups, one camera each.")


# ====================================================== collection days
@pytest.mark.no_device_days
def test_a_new_device_has_no_collection_days_until_an_admin_sets_them(client, login, conn,
                                                                     data, service):
    cam = ResourceRepository(conn).create("Cam N", data["types"]["Camera"], device_number=1)
    assert any("no collection days set yet" in p for p in service.check(data["alice"],
                                                                         loan(cam)))
    login("admin@uni.ac.uk")
    page = client.get(f"/admin/resources/{cam}").get_data(as_text=True)
    assert "No collection days set" in page
    res = client.post(f"/admin/resources/{cam}/device-days",
                      data={"days": [str(d) for d in WEEKDAYS]})
    assert res.status_code == 302
    assert AvailabilityRepository(conn).device_days(cam) == WEEKDAYS
    assert service.check(data["alice"], loan(cam)) == []
    listing = client.get("/admin/resources").get_data(as_text=True)
    assert "Mon-Fri" in listing


@pytest.mark.no_device_days
def test_collection_days_can_be_given_to_every_unit_of_a_kind(service, conn, data):
    repo = ResourceRepository(conn)
    one = repo.create("Cam A", data["types"]["Camera"], device_number=1)
    two = repo.create("Cam B", data["types"]["Camera"], device_number=2)
    laptop = repo.create("Laptop A", data["types"]["Computer"], device_number=1)
    service.set_device_days(one, [0, 2, 4], data["admin"], same_type=True)
    days = AvailabilityRepository(conn)
    assert days.device_days(one) == days.device_days(two) == [0, 2, 4]
    assert days.device_days(laptop) == []
    with pytest.raises(BookingError, match="Only devices"):
        service.set_device_days(data["room"], WEEKDAYS, data["admin"])


def test_a_loan_is_collected_and_returned_on_collection_days(service, data, cams):
    service.set_device_days(cams[0], WEEKDAYS, data["admin"])
    problems = service.check(data["alice"], loan(cams[0], end_day=SATURDAY))
    assert problems and "can't be returned on a Saturday" in problems[0]
    assert "Mon-Fri" in problems[0]
    problems = service.check(data["alice"], loan(cams[0], day=SATURDAY, end_day=MONDAY))
    assert "can't be collected on a Saturday" in problems[0]
    assert service.check(data["alice"], loan(cams[0], end_day=MONDAY)) == []


def test_removing_a_collection_day_previews_then_cancels_what_no_longer_fits(service, conn,
                                                                            data, cams):
    bid = service.create(data["alice"], loan(cams[0]))
    impact = service.set_device_days(cams[0], [0, 1, 2, 4], data["admin"])     # no Thursday
    assert not impact["applied"] and impact["count"] == 1
    assert AvailabilityRepository(conn).device_days(cams[0]) == list(range(7))  # rolled back
    impact = service.set_device_days(cams[0], [0, 1, 2, 4], data["admin"], confirm=True)
    assert impact["applied"] and status(conn, bid) == Status.CANCELLED
    assert emails(conn, "resource_closure") == 1


def test_collection_days_are_for_devices_and_slots_for_rooms(conn, data, cams):
    with pytest.raises(sqlite3.IntegrityError, match="not_a_device"):
        conn.execute("INSERT INTO device_days (resource_id, day_of_week) VALUES (?, 0)",
                     (data["room"],))
    with pytest.raises(sqlite3.IntegrityError, match="not_a_room"):
        conn.execute("INSERT INTO resource_slots (resource_id, day_of_week, start_time,"
                     " end_time) VALUES (?, 0, '09:00', '10:00')", (cams[0],))


def test_a_unit_booked_in_the_middle_of_a_loan_is_not_offered(service, data, cams):
    service.create(data["bob"], loan(cams[0], FRIDAY, "10:00", FRIDAY, "12:00"))
    offered = [r["resource_id"] for r in service.find_available(
        THURSDAY, "10:00", "12:00", type_id=data["types"]["Camera"], end_date=MONDAY)]
    assert cams[0] not in offered and cams[1] in offered


def test_the_booking_page_shows_collection_days_and_offers_no_times_on_other_days(
        client, login, conn, data, cams, service):
    for cam in cams:
        service.set_device_days(cam, WEEKDAYS, data["admin"])
    login("alice@uni.ac.uk")
    page = client.get("/book?category=physical_device&date=2026-11-21").get_data(as_text=True)
    assert "Camera: Mon-Fri" in page and 'value="09:00"' not in page    # a Saturday
    page = client.get("/book?category=physical_device&date=2026-11-19").get_data(as_text=True)
    assert 'value="09:00"' in page and "one device" in page


def test_upgrading_to_version_11_keeps_existing_devices_bookable_every_day(tmp_path, data):
    path = str(tmp_path / "old.db")
    old = connect(path)
    init_db(old)
    types = {t["name"]: t["type_id"] for t in ResourceRepository(old).types()}
    cam = ResourceRepository(old).create("Cam", types["Camera"], device_number=1)
    old.execute("DROP TABLE device_days")          # as version 10 was
    old.execute("PRAGMA user_version = 10")
    old.close()
    upgraded = connect(path)
    init_db(upgraded)
    assert AvailabilityRepository(upgraded).device_days(cam) == list(range(7))
    upgraded.close()


# ====================================================== devices at a time
def test_students_have_one_device_at_a_time(service, conn, data, cams, clock):
    first = service.create(data["alice"], loan(cams[0], THURSDAY, "10:00", FRIDAY, "12:00"))
    with pytest.raises(BookingError) as err:
        service.create(data["alice"], loan(cams[1], FRIDAY, "10:00", FRIDAY, "11:00"))
    assert err.value.code == codes.POLICY_LIMIT and "one device at a time" in str(err.value)
    service.create(data["alice"], loan(cams[1], FRIDAY, "13:00", FRIDAY, "15:00"))  # after it
    clock.now = datetime(2026, 11, 19, 9, 55)
    service.check_out(first, data["admin"])
    clock.now = datetime(2026, 11, 20, 15, 30)           # due back 12:00 Friday: overdue
    with pytest.raises(BookingError, match="overdue"):
        service.create(data["alice"], loan(cams[2], TUESDAY))


def test_students_cannot_ask_for_a_second_device(service, data, cams):
    service.create(data["alice"], loan(cams[0]))
    with pytest.raises(BookingError) as err:
        service.create(data["alice"], loan(cams[1]),
                       request_note="I need two cameras for my project.")
    assert err.value.code == codes.POLICY_LIMIT


def test_staff_have_three_devices_and_ask_an_admin_for_more(service, conn, data, cams):
    for cam in cams[:3]:
        service.create(data["staff"], loan(cam), role="staff")
    with pytest.raises(BookingError) as err:
        service.create(data["staff"], loan(cams[3]), role="staff")
    assert err.value.code == codes.DEVICE_ALLOWANCE and "up to 3 devices" in str(err.value)
    bid = service.create(data["staff"], loan(cams[3]), role="staff",
                         request_note="A workshop with four groups, one camera each.")
    booking = BookingRepository(conn).get(bid)
    assert booking["status_id"] == Status.PENDING_APPROVAL and booking["request_note"]
    assert emails(conn, "request_received") == 1
    assert emails(conn, "admin_request", "admin@uni.ac.uk") == 1
    service.approve(bid, data["admin"])
    assert status(conn, bid) == Status.CONFIRMED and emails(conn, "request_approved") == 1


def test_the_limits_are_settings(service, conn, data, cams):
    SettingsRepository(conn).set("student_max_devices", 2)
    service.create(data["alice"], loan(cams[0]))
    service.create(data["alice"], loan(cams[1]))
    with pytest.raises(BookingError, match="2 devices at a time"):
        service.create(data["alice"], loan(cams[2]))


def test_an_approved_request_cannot_be_moved_by_the_person(service, conn, data, cams):
    bid = three_loans_and_a_request(service, data, cams)
    service.approve(bid, data["admin"])
    with pytest.raises(BookingError, match="approved as a request"):
        service.reschedule(bid, loan(cams[3], FRIDAY), enforce_policy=True, role="staff",
                           actor_id=data["staff"])


def test_an_undecided_device_request_is_withdrawn_when_it_starts(service, conn, data, cams,
                                                                 clock):
    bid = three_loans_and_a_request(service, data, cams)
    clock.now = datetime(2026, 11, 19, 10, 1)
    Housekeeping(conn, clock).run()
    assert status(conn, bid) == Status.REJECTED and emails(conn, "request_rejected") == 1


def test_auto_release_only_releases_computer_requests(service, conn, data, cams, clock):
    SettingsRepository(conn).set("computer_request_auto_release", True)
    laptop = ResourceRepository(conn).create("Laptop Z", data["types"]["Computer"],
                                             device_number=1)
    computer = service.create(data["bob"], loan(laptop))
    request = three_loans_and_a_request(service, data, cams)
    clock.now = datetime(2026, 11, 19, 10, 1)
    Housekeeping(conn, clock).run()            # once crashed on a non-computer request
    assert status(conn, computer) == Status.RELEASED
    assert status(conn, request) == Status.REJECTED


def test_staff_over_the_limit_are_offered_a_request_on_the_booking_page(client, login, conn,
                                                                         data, cams, service):
    for cam in cams[:3]:
        service.create(data["staff"], loan(cam), role="staff")
    login("staff@uni.ac.uk")
    form = {"date": THURSDAY.isoformat(), "start": "10:00",
            "return_date": THURSDAY.isoformat(), "return_time": "12:00",
            "resource_id": cams[3], "reason": "Teaching or workshop",
            "category": "physical_device", "type_id": data["types"]["Camera"]}
    res = client.post("/book", data=form)
    assert "request_extra=" in res.headers["Location"]
    assert "Ask for another device" in client.get(res.headers["Location"]).get_data(
        as_text=True)
    client.post("/book", data={**form, "request_extra": "1",
                               "request_note": "Four groups each need a camera."})
    latest = conn.execute("SELECT status_id, request_note FROM bookings WHERE resource_id = ?",
                          (cams[3],)).fetchone()
    assert latest["status_id"] == Status.PENDING_APPROVAL and latest["request_note"]
    login("admin@uni.ac.uk")
    page = client.get("/admin/requests").get_data(as_text=True)
    assert "More devices for staff (1)" in page and "Four groups each need a camera." in page


# ====================================================== extensions
def test_an_extension_ends_on_a_collection_day_in_desk_hours(service, conn, data, cams):
    bid = service.create(data["alice"], loan(cams[0], end_day=FRIDAY))
    service.set_device_days(cams[0], WEEKDAYS, data["admin"], confirm=True)
    why = "My project needs it for longer."
    with pytest.raises(BookingError, match="Saturday"):
        service.request_extension(bid, data["alice"], "until", why, "2026-11-21T12:00")
    with pytest.raises(BookingError, match="between 09:00 and 16:00"):
        service.request_extension(bid, data["alice"], "until", why, "2026-11-23T18:00")
    service.request_extension(bid, data["alice"], "until", why, "2026-11-23T12:00")
    assert emails(conn, "admin_request", "admin@uni.ac.uk") == 1


def test_a_student_cannot_extend_a_loan_into_their_next_device(service, data, cams):
    first = service.create(data["alice"], loan(cams[0], end_day=FRIDAY))
    service.create(data["alice"], loan(cams[1], day=MONDAY))
    why = "My project needs it for longer."
    with pytest.raises(BookingError, match="one device at a time"):
        service.request_extension(first, data["alice"], "until", why, "2026-11-24T12:00")
    service.request_extension(first, data["alice"], "until", why, "2026-11-20T15:00")


def test_collection_and_return_are_confirmed_by_email(service, conn, data, cams, clock):
    bid = service.create(data["alice"], loan(cams[0]))
    clock.now = datetime(2026, 11, 19, 9, 55)
    service.check_out(bid, data["admin"])
    clock.now = datetime(2026, 11, 19, 12, 30)
    service.return_device(bid, data["admin"])
    assert emails(conn, "device_collected") == emails(conn, "device_returned") == 1
    body = conn.execute("SELECT body FROM notification_logs WHERE notification_type ="
                        " 'device_returned'").fetchone()[0]
    assert "0h 30m after it was due" in body


# ====================================================== guests
@pytest.fixture
def guest(conn, data, clock):
    guest_id, _ = AccountService(conn, clock).guest_identity("student", "7654321",
                                                             "gina@uni.ac.uk")
    return guest_id


def test_a_guest_asks_for_an_extension_from_their_booking_link(client, conn, data, cams,
                                                               service, guest):
    bid = service.create(guest, loan(cams[0], end_day=FRIDAY), guest=True)
    token = BookingRepository(conn).get(bid)["manage_token"]
    assert "Ask for an extension" in client.get(f"/booking/{token}").get_data(as_text=True)
    res = client.post(f"/booking/{token}/extend",
                      data={"kind": "until", "until_date": "2026-11-23", "until_time": "12:00",
                            "reason": "Filming moved to Monday."})
    assert res.status_code == 302 and res.headers["Location"].endswith(f"/booking/{token}")
    assert [x["status"] for x in ExtensionRepository(conn).for_booking(bid)] == ["pending"]


def test_a_guest_appeals_from_their_booking_link(client, conn, data, service, guest):
    bid = service.create(guest, BookingRequest(data["room"], THURSDAY, "10:00", "11:00",
                                               "Individual study"), guest=True)
    token = BookingRepository(conn).get(bid)["manage_token"]
    DirectoryRepository(conn).set_restricted("student", "7654321", True, by="admin")
    page = client.get(f"/booking/{token}").get_data(as_text=True)
    assert "Send appeal" in page
    client.post(f"/booking/{token}/appeal", data={"reason": "I was in hospital that week."})
    assert [a["status"] for a in AppealRepository(conn).for_identity("student", "7654321")] \
        == ["pending"]
    assert emails(conn, "appeal_submitted", "gina@uni.ac.uk") == 1
    assert emails(conn, "admin_request", "admin@uni.ac.uk") == 1


def test_a_staff_guest_over_the_device_limit_can_send_a_request(client, conn, data, cams,
                                                                 service):
    DirectoryRepository(conn).add("staff", "S900001", "gus@uni.ac.uk", "Gus Staff", "WMG")
    guest_id, _ = AccountService(conn, lambda: datetime(2026, 11, 18, 9)).guest_identity(
        "staff", "S900001", "gus@uni.ac.uk")
    for cam in cams[:3]:
        service.create(guest_id, loan(cam), role="staff", guest=True)
    form = {"date": THURSDAY.isoformat(), "start": "10:00", "return_date": THURSDAY.isoformat(),
            "return_time": "12:00", "resource_id": cams[3], "reason": "Teaching or workshop",
            "category": "physical_device", "as": "staff", "guest_role": "staff",
            "guest_id": "S900001", "email": "gus@uni.ac.uk", "privacy": "1"}
    assert client.post("/book", data=form).headers["Location"].endswith("/book/verify")
    code = code_from_email(conn, "gus@uni.ac.uk")
    res = client.post("/book/verify", data={"code": code})
    assert res.status_code == 409 and "Why do you need another device then?" in \
        res.get_data(as_text=True)
    client.post("/book/verify", data={"code": code, "request_note": "Four groups to film."})
    row = conn.execute("SELECT status_id FROM bookings WHERE resource_id = ?",
                       (cams[3],)).fetchone()
    assert row["status_id"] == Status.PENDING_APPROVAL


# ====================================================== suspensions and appeals
def test_an_admin_suspension_is_told_appealable_and_lifted_by_the_appeal(conn, data, stu,
                                                                         clock):
    appeals = AppealService(conn, clock)
    appeals.suspend(stu, date(2026, 12, 31), "Damaged equipment", data["admin"])
    assert emails(conn, "restriction", "rio@uni.ac.uk") == 1
    appeal = appeals.submit(stu, "The damage was there before I collected it.")
    appeals.decide(appeal, data["admin"], True)
    assert UserRepository(conn).get(stu)["suspended_until"] is None
    assert emails(conn, "appeal_approved", "rio@uni.ac.uk") == 1
    appeals.unsuspend(stu, data["admin"])             # already lifted: nothing more to tell
    assert emails(conn, "restriction_lifted", "rio@uni.ac.uk") == 0


def test_admins_cannot_suspend_themselves(conn, data, clock):
    with pytest.raises(BookingError, match="another admin"):
        AppealService(conn, clock).suspend(data["admin"], date(2026, 12, 31), "x",
                                           data["admin"])


# ====================================================== accounts and security
def test_registration_is_confirmed_by_code_and_then_welcomed(client, conn, data):
    client.post("/register", data={"role": "student", "institutional_id": "3456789",
                                   "email": "new@uni.ac.uk", "password": STRONG,
                                   "confirm_password": STRONG, "privacy": "1"})
    page = client.get("/register/verify").get_data(as_text=True)
    assert "Running locally without email?" in page          # console mail backend
    assert emails(conn, "register_code", "new@uni.ac.uk") == 1
    client.post("/register/verify", data={"code": code_from_email(conn, "new@uni.ac.uk")})
    assert emails(conn, "account_created", "new@uni.ac.uk") == 1


def test_a_lockout_is_reported_to_the_account_holder_once_a_day(client, conn, data):
    for _ in range(8):
        client.post("/login", data={"email": "alice@uni.ac.uk", "password": "wrong-password"})
    assert emails(conn, "security_notice", "alice@uni.ac.uk") == 1
    for _ in range(3):                                    # nobody is told about strangers
        client.post("/login", data={"email": "nobody@uni.ac.uk", "password": "x"})
    assert conn.execute("SELECT COUNT(*) FROM notification_logs WHERE recipient_email ="
                        " 'nobody@uni.ac.uk'").fetchone()[0] == 0


def test_password_and_two_step_changes_are_reported(client, login, conn, data):
    login("alice@uni.ac.uk")
    client.post("/account/password", data={"current": PASSWORD, "new": STRONG,
                                            "confirm": STRONG})
    assert emails(conn, "security_notice", "alice@uni.ac.uk") == 1
    client.post("/account/mfa/start", data={"password": STRONG})
    UserRepository(conn).set_mfa(data["alice"], None, False)
    client.post("/login", data={"email": "alice@uni.ac.uk", "password": STRONG})
    client.post("/account/mfa/disable", data={"password": STRONG})
    assert emails(conn, "security_notice", "alice@uni.ac.uk") == 2


def test_admin_alerts_can_be_switched_off(service, conn, data, cams):
    SettingsRepository(conn).set("admin_request_alerts", False)
    three_loans_and_a_request(service, data, cams)
    assert emails(conn, "admin_request") == 0
    assert emails(conn, "request_received") == 1          # the person is still told


# ====================================================== the demo data
@pytest.fixture(scope="module")
def demo_db(tmp_path_factory):
    path = tmp_path_factory.mktemp("seeded") / "demo.db"
    seed.seed(db_path=path, today=date(2026, 11, 18))
    conn = connect(str(path))
    yield conn
    conn.close()


def test_the_demo_devices_are_collected_on_weekdays(demo_db):
    days = AvailabilityRepository(demo_db).summary()[1]
    devices = [r[0] for r in demo_db.execute(
        "SELECT resource_id FROM resources WHERE category = 'physical_device'")]
    assert devices and all(days.get(rid) == WEEKDAYS for rid in devices)
    for b in demo_db.execute(
            "SELECT * FROM bookings WHERE booking_type IN ('device_loan', 'computer_request')"):
        ends = [(b["booking_date"], b["start_time"])]
        if b["end_date"] != "9999-12-31" and b["status_id"] != Status.RETURNED:
            ends.append((b["end_date"], b["end_time"]))
        for day, at in ends:
            assert date.fromisoformat(day).weekday() < 5 and "09:00" <= at <= "16:00", dict(b)


def test_no_demo_student_has_two_devices_at_once(demo_db):
    service = BookingService(demo_db, clock=lambda: datetime(2026, 11, 18, 9))
    held = demo_db.execute(
        """SELECT b.* FROM bookings b JOIN users u ON u.user_id = b.user_id
           WHERE u.role = 'student' AND b.booking_type IN ('device_loan', 'computer_request')
             AND b.status_id IN (1, 5, 6)""").fetchall()
    for b in held:
        assert service.devices_held(b["user_id"], service.request_for(b), b["booking_id"]) \
            == [], dict(b)


def test_the_demo_has_a_staff_request_for_a_fourth_device(demo_db):
    row = demo_db.execute("""SELECT COUNT(*) FROM bookings WHERE booking_type = 'device_loan'
                             AND status_id = ? AND request_note IS NOT NULL""",
                          (Status.PENDING_APPROVAL,)).fetchone()[0]
    assert row == 1


def test_seeding_works_from_another_folder_and_uses_booking_db(tmp_path, monkeypatch):
    target = tmp_path / "elsewhere.db"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOOKING_DB", str(target))
    assert seed.database_path() == target
    monkeypatch.setenv("BOOKING_DB", "relative.db")
    assert seed.database_path() == seed.ROOT / "relative.db"
    monkeypatch.delenv("BOOKING_DB")
    assert seed.database_path() == seed.ROOT / "bookings.db"


def test_the_week_ahead_never_seeds_a_weekend_return(tmp_path):
    for offset in range(7):                     # whatever weekday it is run on
        path = tmp_path / f"d{offset}.db"
        seed.seed(db_path=path, today=date(2026, 11, 16) + timedelta(days=offset))
        conn = connect(str(path))
        bad = conn.execute(
            """SELECT COUNT(*) FROM bookings WHERE booking_type IN ('device_loan',
               'computer_request') AND end_date != '9999-12-31'
               AND CAST(strftime('%w', end_date) AS INTEGER) IN (0, 6)""").fetchone()[0]
        conn.close()
        assert bad == 0, offset


# ====================================================== series and waiting list
def test_devices_cannot_repeat_as_a_recurring_series(service, data, cams):
    with pytest.raises(BookingError, match="one loan at a time"):
        service.create_series(data["staff"], cams[0], THURSDAY, "10:00", "12:00", 4, 1,
                              "Other", 1, data["staff"])


def test_the_waiting_list_is_only_for_what_the_person_could_book(service, data, cams):
    taken = BookingRequest(data["room"], THURSDAY, "10:00", "11:00", "Individual study")
    service.create(data["bob"], taken)
    service.create(data["staff"], BookingRequest(data["lab"], THURSDAY, "10:00", "11:00",
                                                 "Teaching or workshop"), role="staff")
    with pytest.raises(BookingError, match="Devices have no waiting list"):
        service.join_waitlist(data["alice"], loan(cams[0]))
    with pytest.raises(BookingError, match="booked by staff"):
        service.join_waitlist(data["alice"], BookingRequest(data["lab"], THURSDAY, "10:00",
                                                            "11:00", "Individual study"))
    assert service.join_waitlist(data["alice"], taken)


# ====================================================== confirmed rules (29 Nov)
def test_at_a_time_means_loans_whose_dates_overlap(service, conn, data, cams):
    """A student can book one loan for next week and another for the week after,
    but not a second device during either of them."""
    next_week = service.create(data["alice"], loan(cams[0], MONDAY, "10:00",
                                                   date(2026, 11, 27), "12:00"))
    week_after = service.create(data["alice"], loan(cams[1], date(2026, 11, 30), "10:00",
                                                    date(2026, 12, 2), "12:00"))
    assert status(conn, next_week) == status(conn, week_after) == Status.CONFIRMED
    with pytest.raises(BookingError, match="one device at a time"):
        service.create(data["alice"], loan(cams[2], date(2026, 11, 26)))


def test_students_are_never_offered_a_request_for_a_second_device(client, login, conn, data,
                                                                  cams, service):
    service.create(data["alice"], loan(cams[0]))
    login("alice@uni.ac.uk")
    res = client.post("/book", data={
        "date": THURSDAY.isoformat(), "start": "10:00", "return_date": THURSDAY.isoformat(),
        "return_time": "12:00", "resource_id": cams[1], "reason": "Other",
        "category": "physical_device", "type_id": data["types"]["Camera"]})
    assert "request_extra" not in res.headers["Location"]
    page = client.get(res.headers["Location"]).get_data(as_text=True)
    assert "one device at a time" in page and "Ask for another device" not in page
    assert conn.execute("SELECT COUNT(*) FROM bookings WHERE resource_id = ?",
                        (cams[1],)).fetchone()[0] == 0


def test_an_admin_cannot_give_a_student_a_second_device(service, data, cams):
    """The students' limit is firm on every path; the staff limit is fair use."""
    service.create(data["alice"], loan(cams[0]))
    with pytest.raises(BookingError, match="one device at a time"):
        service.create(data["alice"], loan(cams[1]), enforce_policy=False,
                       actor_id=data["admin"])
    for cam in cams[:4]:              # an admin may go past the staff limit
        service.create(data["staff"], loan(cam, FRIDAY), enforce_policy=False, role="staff",
                       actor_id=data["admin"])


def test_approving_an_extension_never_gives_a_student_two_devices(service, conn, data, cams):
    first = service.create(data["alice"], loan(cams[0], end_day=FRIDAY))
    ext = service.request_extension(first, data["alice"], "until",
                                    "My filming day moved to Monday.", "2026-11-23T12:00")
    service.create(data["alice"], loan(cams[1], day=SATURDAY))    # after it is due back
    with pytest.raises(BookingError, match="Decline this"):
        service.decide_extension(ext, data["admin"], True)
    assert BookingRepository(conn).get(first)["end_date"] == FRIDAY.isoformat()
