"""Availability (round 4, devices updated in round 5): nothing is available
until an admin sets it, rooms are booked only in admin-set slots inside
08:00-20:00, devices are collected and returned 09:00-16:00 on the collection
days an admin sets. Guests follow the same rules as accounts, and the demo data
gives the owner's admin email a staff record."""

import shutil
from datetime import date, datetime
from pathlib import Path

import pytest

import booking_system
import seed
from booking_system import codes, create_app
from booking_system.db import Status, connect, init_db
from booking_system.permissions import is_admin
from booking_system.repositories import (
    AvailabilityRepository,
    BookingRepository,
    DirectoryRepository,
    ResourceRepository,
    UserRepository,
)
from booking_system.services import BookingError, BookingRequest, BookingService

from .conftest import PASSWORD, STRONG, THURSDAY, BrowserLikeClient, code_from_email

SUNDAY = date(2026, 11, 22)


def req(rid, day=THURSDAY, start="10:00", end="11:00", **kw):
    return BookingRequest(rid, day, start, end, kw.pop("reason", "Other"), **kw)


def codes_for(service, user, request, **kw):
    return [p.code for p in service.check(user, request, **kw)]


# ============================================================ default: nothing
@pytest.fixture
def bare(tmp_path, clock):
    """A brand-new database: nothing set by an admin yet."""
    conn = connect(str(tmp_path / "new.db"))
    init_db(conn)
    resources = ResourceRepository(conn)
    types = {t["name"]: t["type_id"] for t in resources.types()}
    DirectoryRepository(conn).add("student", "4000001", "sky@uni.ac.uk", "Sky Student", "MSc")
    user = UserRepository(conn).create("4000001", "Sky Student", "sky@uni.ac.uk", "x",
                                       student_number="4000001",
                                       verified_at="2026-11-01T00:00:00")
    yield {"conn": conn, "service": BookingService(conn, clock=clock), "user": user,
           "room": resources.create("Room A", types["Study room"], capacity=4),
           "lab": resources.create("Lab A", types["Computer lab"], capacity=20),
           "gpu": resources.create("Kit A", types["Specialist equipment"]),
           "camera": resources.create("Camera A", types["Camera"], device_number=1)}
    conn.close()


@pytest.mark.no_device_days
def test_a_new_database_has_no_availability(bare):
    conn = bare["conn"]
    assert all(h["is_closed"] for h in AvailabilityRepository(conn).opening_hours())
    assert conn.execute("SELECT COUNT(*) FROM resource_slots").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM resource_hours").fetchone()[0] == 0
    service, user = bare["service"], bare["user"]
    assert any("no availability set yet" in p for p in service.check(user, req(bare["room"])))
    assert codes.OUTSIDE_OPENING_HOURS in codes_for(service, user, req(bare["gpu"]))
    assert any("no collection days set yet" in p
               for p in service.check(user, req(bare["camera"])))
    assert service.find_available(THURSDAY, "10:00", "11:00") == []


@pytest.mark.no_device_days
def test_devices_are_available_on_the_days_an_admin_sets(bare):
    service, user, conn = bare["service"], bare["user"], bare["conn"]
    admin = UserRepository(conn).create("A1", "Admin", "a@uni.ac.uk", "x", role="staff")
    service.set_device_days(bare["camera"], [SUNDAY.weekday()], admin)
    assert service.check(user, req(bare["camera"], day=SUNDAY, start="09:00",
                                   end="16:00")) == []
    assert codes.OUTSIDE_OPENING_HOURS in codes_for(service, user, req(
        bare["camera"], day=SUNDAY, start="16:00", end="17:00"))
    assert any("can't be collected on a Thursday" in p
               for p in service.check(user, req(bare["camera"])))


def test_what_an_admin_sets_becomes_available(bare):
    service, user, conn = bare["service"], bare["user"], bare["conn"]
    admin = UserRepository(conn).create("A1", "Admin", "a@uni.ac.uk", "x", role="staff")
    service.set_resource_slots(bare["room"], [THURSDAY.weekday()], [("10:00", "11:00")], admin)
    service.set_campus_hours({THURSDAY.weekday(): ("09:00", "17:00", False)}, admin)
    assert service.check(user, req(bare["room"])) == []
    assert service.check(user, req(bare["gpu"])) == []
    assert codes.OUTSIDE_OPENING_HOURS in codes_for(service, user, req(bare["room"],
                                                                       start="11:00",
                                                                       end="12:00"))


# ========================================================= rooms: 8 am to 8 pm
def test_room_slots_can_only_be_set_between_8am_and_8pm(service, conn, data):
    for slots in ([("07:00", "08:00")], [("19:00", "21:00")], [("20:00", "21:00")]):
        with pytest.raises(BookingError, match="between 08:00 and 20:00") as err:
            service.set_resource_slots(data["room"], [0], slots, data["admin"])
        assert err.value.code == codes.VALIDATION_FAILED
    service.set_resource_slots(data["room"], [0], [("08:00", "09:00"), ("19:00", "20:00")],
                               data["admin"], confirm=True)
    assert [(s["start_time"], s["end_time"]) for s in
            AvailabilityRepository(conn).slots(data["room"], 0)] == [("08:00", "09:00"),
                                                                    ("19:00", "20:00")]


def test_the_admin_slot_form_refuses_times_outside_8_to_8(client, login, conn, data):
    login("admin@uni.ac.uk")
    res = client.post(f"/admin/resources/{data['lab']}/slots", follow_redirects=True,
                      data={"days": ["0"], "start": "18:00", "end": "21:00", "length": "60",
                            "gap": "0", "mode": "generate"})
    assert "between 08:00 and 20:00 only" in res.get_data(as_text=True)


def test_rooms_and_devices_have_no_opening_hours_of_their_own(service, data, conn):
    camera = ResourceRepository(conn).create("Camera X", data["types"]["Camera"],
                                             device_number=1)
    for rid in (data["room"], data["lab"], camera):
        with pytest.raises(BookingError, match="opening hours don't apply"):
            service.set_resource_hours(rid, {0: ("09:00", "17:00", False)}, data["admin"])
    service.set_resource_hours(data["gpu"], {0: ("09:00", "17:00", False)}, data["admin"],
                               confirm=True)


def test_each_resource_page_shows_how_its_availability_is_set(client, login, conn, data):
    camera = ResourceRepository(conn).create("Camera X", data["types"]["Camera"],
                                             device_number=1)
    login("admin@uni.ac.uk")
    room = client.get(f"/admin/resources/{data['room']}").get_data(as_text=True)
    assert "Availability slots" in room and "between 08:00 and 20:00 only" in room
    assert "Opening hours for this resource" not in room
    device = client.get(f"/admin/resources/{camera}").get_data(as_text=True)
    assert "Collection days" in device and "between 09:00 and 16:00" in device
    assert "Availability slots" not in device and "Opening hours for this" not in device
    kit = client.get(f"/admin/resources/{data['gpu']}").get_data(as_text=True)
    assert "Opening hours for this resource" in kit and "Availability slots" not in kit


# ================================================================== devices
def test_the_device_form_offers_9_to_4(client, login, conn, data):
    ResourceRepository(conn).create("Camera X", data["types"]["Camera"], device_number=1)
    login("alice@uni.ac.uk")
    page = client.get(f"/book?date={SUNDAY}&category=physical_device").get_data(as_text=True)
    starts = page.split('name="start"')[1].split("</select>")[0]
    assert 'value="09:00"' in starts and 'value="16:00"' in starts
    assert 'value="08:30"' not in starts and 'value="16:30"' not in starts
    assert 'min="09:00" max="16:00"' in page


def test_a_same_day_loan_follows_the_loan_rule_not_a_length_limit(service, conn, data):
    camera = ResourceRepository(conn).create("Camera X", data["types"]["Camera"],
                                             device_number=1)
    assert service.check(data["alice"], req(camera, start="09:00", end="16:00")) == []


# ==================================================================== guests
def test_a_staff_guest_moves_a_lab_booking_under_staff_rules(client, conn, data, service):
    DirectoryRepository(conn).add("staff", "S700001", "lee@uni.ac.uk", "Dr Lee", "WMG")
    from booking_system.db import transaction
    from booking_system.services.accounts import AccountService
    accounts = AccountService(conn, service.clock)
    with transaction(conn):
        guest, _ = accounts.guest_identity("staff", "S700001", "lee@uni.ac.uk")
    bid = service.create(guest, req(data["lab"], reason="Teaching or workshop"),
                         role="staff", guest=True)
    token = BookingRepository(conn).get(bid)["manage_token"]
    res = client.post(f"/booking/{token}", data={"date": THURSDAY.isoformat(),
                                                 "start": "14:00", "duration": "60"})
    assert res.status_code == 302
    moved = BookingRepository(conn).get(bid)
    assert (moved["start_time"], moved["booking_type"]) == ("14:00", "staff_private")


def _guest_book(client, conn, room, start, end_hours=1, note=None):
    """A student guest books a study room through the page and the emailed code."""
    form = {"date": THURSDAY.isoformat(), "start": start, "duration": str(60 * end_hours),
            "attendees": "1", "resource_id": room, "reason": "Individual study",
            "privacy": "1", "guest_role": "student", "guest_id": "7654321",
            "email": "gina@uni.ac.uk"}
    client.post("/book", data=form)
    return client.post("/book/verify", data={"code": code_from_email(conn, "gina@uni.ac.uk")})


def test_guests_have_the_study_room_allowance_and_can_ask_for_more(client, conn, data):
    assert _guest_book(client, conn, data["room"], "10:00").status_code == 302
    assert _guest_book(client, conn, data["room2"], "11:00").status_code == 302
    over = _guest_book(client, conn, data["room"], "14:00")       # a third hour that day
    page = over.get_data(as_text=True)
    assert over.status_code == 409 and "Why do you need the extra time?" in page
    code = code_from_email(conn, "gina@uni.ac.uk")                  # the same code works
    sent = client.post("/book/verify", data={"code": code,
                                             "request_note": "Exam tomorrow, I need to revise"})
    assert sent.status_code == 302
    rows = BookingRepository(conn).search(status_id=Status.PENDING_APPROVAL)[0]
    assert [(r["start_time"], r["request_note"]) for r in rows] == [
        ("14:00", "Exam tomorrow, I need to revise")]


def test_registering_after_guest_bookings_shows_them_in_the_account(app, conn, data):
    client = app.test_client()
    assert _guest_book(client, conn, data["room"], "10:00").status_code == 302
    guest = UserRepository(conn).get_by_identity("student", "7654321")
    stored = {k: guest[k] for k in ("full_name", "email", "role", "student_number", "course",
                                    "department_id", "identity_verified_at")}
    assert guest["is_guest"] and guest["password_hash"] == ""    # all but the password
    client.post("/register", data={"role": "student", "institutional_id": "7654321",
                                   "email": "gina@uni.ac.uk", "password": STRONG,
                                   "confirm_password": STRONG, "privacy": "1"})
    client.post("/register/verify", data={"code": code_from_email(conn, "gina@uni.ac.uk")})
    account = UserRepository(conn).get_by_identity("student", "7654321")
    assert account["user_id"] == guest["user_id"] and not account["is_guest"]
    assert {k: account[k] for k in stored} == stored               # nothing re-entered
    page = client.get("/account/").get_data(as_text=True)
    assert "Study Room 1" in page and "10:00" in page


# ============================================== the owner's admin email (seed)
@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    path = tmp_path_factory.mktemp("seeded") / "demo.db"
    seed.seed(db_path=path, today=date(2026, 11, 18))
    return path


def test_seeded_rooms_have_hourly_slots_between_8am_and_8pm(seeded):
    conn = connect(str(seeded))
    rooms = conn.execute("SELECT resource_id, name FROM resources"
                         " WHERE category IN ('study_room', 'lab_classroom')").fetchall()
    for rid, name in rooms:
        slots = conn.execute("SELECT start_time, end_time FROM resource_slots"
                             " WHERE resource_id = ?", (rid,)).fetchall()
        assert slots, name
        for start, end in slots:
            assert "08:00" <= start and end <= "20:00", name
            assert int(end[:2]) * 60 + int(end[3:]) - int(start[:2]) * 60 - int(start[3:]) == 60
    assert conn.execute("SELECT COUNT(*) FROM resource_slots s JOIN resources r"
                        " USING (resource_id) WHERE r.category = 'physical_device'"
                        ).fetchone()[0] == 0
    assert not conn.execute("SELECT 1 FROM resources WHERE name LIKE '%24-hour%'").fetchone()
    loans = conn.execute("SELECT start_time, end_time, end_date FROM bookings"
                         " WHERE booking_type IN ('device_loan', 'computer_request')").fetchall()
    assert loans and all("09:00" <= s <= "16:00" and (d == "9999-12-31" or "09:00" <= e <= "16:00")
                         for s, e, d in loans)
    conn.close()


def test_the_owner_registers_as_staff_and_is_an_admin(seeded, tmp_path, monkeypatch):
    path = tmp_path / "copy.db"
    shutil.copy(seeded, path)
    owner_id, email = seed.OWNER_STAFF[0], seed.OWNER_STAFF[1]
    conn = connect(str(path))
    assert DirectoryRepository(conn).by_email("staff", email)["staff_id"] == owner_id
    assert UserRepository(conn).get_by_email(email) is None        # no account until they make it
    app = create_app({"DATABASE": str(path), "TESTING": True, "CSRF_ENABLED": False,
                      "SECRET_KEY": "t", "HOUSEKEEPING_ON_REQUEST": False,
                      "CLOCK": lambda: datetime(2026, 11, 18, 9, 0),
                      "ADMIN_EMAILS": f"admin@uni.ac.uk,{email}"})
    app.test_client_class = BrowserLikeClient
    client = app.test_client()
    client.post("/register", data={"role": "staff", "institutional_id": owner_id,
                                   "email": email, "password": STRONG,
                                   "confirm_password": STRONG, "privacy": "1"})
    client.post("/register/verify", data={"code": code_from_email(conn, email)})
    owner = UserRepository(conn).get_by_email(email)
    assert is_admin(owner)
    assert client.get("/admin/").location == "/account/mfa"
    client.set_up_authenticator(owner["user_id"], STRONG)
    assert client.get("/admin/").status_code == 200
    conn.close()


def test_the_example_settings_list_the_owner_as_an_admin():
    root = Path(booking_system.__file__).resolve().parent.parent
    line = next(text for text in (root / ".env.example").read_text().splitlines()
                if text.startswith("ADMIN_EMAILS="))
    assert seed.OWNER_STAFF[1] in line and "admin@uni.ac.uk" in line


# ===================================================== the admin button
def test_admins_get_a_quiet_admin_button_like_log_in_and_register(app, data):
    admin = app.test_client()
    admin.post("/login", data={"email": "admin@uni.ac.uk", "password": PASSWORD})
    home = admin.get("/").get_data(as_text=True)
    assert 'class="button secondary" href="/admin/"' in home
    assert 'class="nav-cta quiet" href="/admin/"' in home
    student = app.test_client()
    student.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD})
    page = student.get("/").get_data(as_text=True)
    assert 'href="/admin/"' not in page
    visitor = app.test_client().get("/").get_data(as_text=True)
    assert 'href="/admin/"' not in visitor and 'class="nav-cta" href="/login"' in visitor
