"""Version 12: the database rules added after the database review.

Each rule is checked at the database itself (so it holds even with a bug in the
Python code), and the code paths that used to break it are checked too. Older
accounts with no university record ("legacy") keep working.
"""

import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from booking_system.db import SCHEMA_VERSION, Status, connect, init_db
from booking_system.repositories import (
    BookingRepository,
    DirectoryRepository,
    AttendeeRepository,
    NoShowRepository,
    UserRepository,
)
from booking_system.services.accounts import AccountService
from booking_system.timeutil import parse_utc, utc_stamp, utc_text_to_local

from .conftest import NOW, PW_HASH, STRONG, code_from_email

FIXTURES = Path(__file__).with_name("fixtures")
UTC_TEXT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
VERIFIED = "2026-09-01T09:00:00Z"


def linked_student(conn, number="0000501", email="lee@uni.ac.uk", course="MSc AI",
                   department="", guest=False):
    DirectoryRepository(conn).add("student", number, email, "Lee Park", course, department)
    record = DirectoryRepository(conn).get("student", number)
    return UserRepository(conn).create(number, "Lee Park", email, "" if guest else PW_HASH,
                                       course=course, department_id=record["department_id"],
                                       is_guest=guest, student_number=number,
                                       verified_at=VERIFIED)


def missed_booking(conn, user_id, room, day="2026-11-10"):
    return BookingRepository(conn).create(user_id, room, day, "10:00", "11:00", "Other",
                                          status_id=Status.NO_SHOW)


# ============================================================ students, staff, guests
def test_the_database_is_version_12(conn):
    assert SCHEMA_VERSION >= 12
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_a_new_guest_must_be_a_verified_student_or_staff_record(conn, data):
    users = UserRepository(conn)
    with pytest.raises(sqlite3.IntegrityError, match="guest_without_record"):
        users.create("X0001", "No Record", "nobody@uni.ac.uk", "", is_guest=True)
    with pytest.raises(sqlite3.IntegrityError, match="guest_without_record"):
        conn.execute("UPDATE users SET is_guest = 1, password_hash = '' WHERE user_id = ?",
                     (data["alice"],))                      # an unlinked account
    # a guest linked to their record (student or staff) is fine
    guest = linked_student(conn, guest=True)
    assert users.get(guest)["is_guest"] == 1
    DirectoryRepository(conn).add("staff", "S700009", "gus@uni.ac.uk", "Gus Guest", "WMG")
    staff_guest = users.create("S700009", "Gus Guest", "gus@uni.ac.uk", "", role="staff",
                               is_guest=True, staff_id="S700009", verified_at=VERIFIED)
    assert users.get(staff_guest)["role"] == "staff"
    with pytest.raises(sqlite3.IntegrityError, match="guest_without_record"):
        conn.execute("UPDATE users SET staff_id = NULL, local_id = 'S700009',"
                     " identity_verified_at = NULL WHERE user_id = ?", (staff_guest,))


def test_legacy_accounts_and_guests_without_a_record_keep_working(tmp_path):
    """An older guest row with no record (from before identities were verified)
    survives the upgrade, can still be changed, and links to its record later."""
    path = tmp_path / "v3.db"
    shutil.copy(FIXTURES / "seeded_v3.db", path)
    c = connect(str(path))
    legacy = c.execute("SELECT user_id, university_id, email FROM users WHERE role = 'student'"
                       " ORDER BY user_id LIMIT 1").fetchone()
    c.execute("UPDATE users SET is_guest = 1, password_hash = '' WHERE user_id = ?",
              (legacy["user_id"],))
    init_db(c)
    row = UserRepository(c).get(legacy["user_id"])
    assert (row["is_guest"], row["student_number"], row["local_id"]) == (
        1, None, legacy["university_id"])
    c.execute("UPDATE users SET full_name = 'Renamed' WHERE user_id = ?", (legacy["user_id"],))
    assert c.execute("SELECT COUNT(*) FROM users WHERE student_number IS NULL"
                     " AND staff_id IS NULL AND is_guest = 0").fetchone()[0] > 100
    # it links to its record as before (same ID and email)
    DirectoryRepository(c).add("student", legacy["university_id"], legacy["email"], "Renamed")
    UserRepository(c).link_identity(legacy["user_id"], "student", legacy["university_id"],
                                    VERIFIED)
    assert UserRepository(c).get(legacy["user_id"])["student_number"] == legacy["university_id"]
    c.close()


def test_a_course_belongs_to_students_only(conn, data):
    with pytest.raises(sqlite3.IntegrityError, match="course IS NULL OR role"):
        conn.execute("UPDATE users SET course = 'Maths' WHERE user_id = ?", (data["staff"],))
    users = UserRepository(conn)
    users.update_profile(data["staff"], "Sam Staff", data["wmg"], "Maths")   # dropped, not stored
    assert users.get(data["staff"])["course"] is None
    users.update_profile(data["alice"], "Alice Student", data["wmg"], "MSc Data")
    assert users.get(data["alice"])["course"] == "MSc Data"


def test_making_a_student_account_staff_drops_its_course(client, login, conn, data):
    login("admin@uni.ac.uk")
    client.post(f"/admin/users/{data['bob']}/role", data={"role": "staff"})
    bob = UserRepository(conn).get(data["bob"])
    assert (bob["role"], bob["course"]) == ("staff", None)


def test_emails_and_suspensions_are_stored_consistently(conn, data):
    with pytest.raises(sqlite3.IntegrityError, match="lower"):
        conn.execute("UPDATE users SET email = 'Alice@Uni.ac.uk' WHERE user_id = ?",
                     (data["alice"],))
    with pytest.raises(sqlite3.IntegrityError, match="suspended_until"):
        conn.execute("UPDATE users SET suspended_until = 'next week' WHERE user_id = ?",
                     (data["alice"],))
    with pytest.raises(sqlite3.IntegrityError, match="suspension_reason"):
        conn.execute("UPDATE users SET suspension_reason = 'x' WHERE user_id = ?",
                     (data["alice"],))
    UserRepository(conn).set_suspension(data["alice"], "2026-12-01", "Misuse")
    UserRepository(conn).set_suspension(data["alice"], None, None)        # lifted


# ============================================================ student departments
def test_student_records_have_a_department_like_staff_records(conn, data):
    linked_student(conn, department="WMG")
    record = DirectoryRepository(conn).get("student", "0000501")
    assert record["department"] == "WMG" and record["department_id"] == data["wmg"]
    assert record["extra"] == "MSc AI"                       # the course, as before


def test_registering_copies_the_records_department(client, conn, data):
    DirectoryRepository(conn).add("student", "0045678", "nia@uni.ac.uk", "Nia Okafor",
                                  "MSc AI", "Computer Science")
    form = {"role": "student", "institutional_id": "0045678", "email": "nia@uni.ac.uk",
            "password": STRONG, "confirm_password": STRONG, "privacy": "1"}
    client.post("/register", data=form)
    client.post("/register/verify", data={"code": code_from_email(conn, "nia@uni.ac.uk")})
    nia = UserRepository(conn).get_by_email("nia@uni.ac.uk")
    assert (nia["course"], nia["department_id"], nia["department"]) == (
        "MSc AI", data["cs"], "Computer Science")


def test_moving_to_another_record_takes_that_records_department(conn, clock, data):
    directory = DirectoryRepository(conn)
    kim = linked_student(conn, "0000777", "kim@uni.ac.uk", department="Computer Science")
    directory.add("staff", "S12345", "k.ng@uni.ac.uk", "Kim Ng", "WMG")
    directory.add("student", "0000778", "kim.phd@uni.ac.uk", "Kim Ng", "PhD", "")
    accounts = AccountService(conn, clock)
    accounts.move_to_record(kim, "staff", "S12345", data["admin"])
    user = UserRepository(conn).get(kim)
    assert (user["role"], user["department_id"], user["course"]) == ("staff", data["wmg"], None)
    accounts.move_to_record(kim, "student", "0000778", data["admin"])
    user = UserRepository(conn).get(kim)
    # no department on the new record: the staff department is not carried over
    assert (user["role"], user["department_id"], user["course"]) == ("student", None, "PhD")


def test_importing_students_reads_an_optional_department_column(app, conn, tmp_path):
    csv_file = tmp_path / "students.csv"
    csv_file.write_text("institutional_id,email,full_name,course,department\n"
                        "0000901,a@uni.ac.uk,Amy Ray,MSc AI,WMG\n"
                        "0000902,b@uni.ac.uk,Ben Ray,BSc CS,\n", encoding="utf-8")
    result = app.test_cli_runner().invoke(args=["import-directory", str(csv_file),
                                                "--role", "student"])
    assert result.exit_code == 0 and "2 added" in result.output
    directory = DirectoryRepository(conn)
    assert directory.get("student", "0000901")["department"] == "WMG"
    assert directory.get("student", "0000902")["department_id"] is None
    csv_file.write_text("institutional_id,email,full_name,course,department\n"
                        "0000902,b@uni.ac.uk,Ben Ray,BSc CS,Computer Science\n",
                        encoding="utf-8")
    result = app.test_cli_runner().invoke(args=["import-directory", str(csv_file),
                                                "--role", "student", "--update"])
    assert "1 updated" in result.output
    assert directory.get("student", "0000902")["department"] == "Computer Science"


# ============================================================ who a booking is for
def test_a_booking_always_records_its_persons_role(conn, data):
    bid = BookingRepository(conn).create(data["staff"], data["lab"], "2026-11-19", "10:00",
                                         "11:00", "Other")
    assert BookingRepository(conn).get(bid)["booker_role"] == "staff"   # from the account
    sql = ("INSERT INTO bookings (user_id, resource_id, booking_date, end_date, start_time,"
           " end_time, reason, booker_role) VALUES (?, ?, '2026-11-19', '2026-11-19', '12:00',"
           " '13:00', 'Other', ?)")
    with pytest.raises(sqlite3.IntegrityError, match="booker_role"):     # never empty
        conn.execute(sql, (data["alice"], data["room"], None))
    notnull = {r["name"]: r["notnull"] for r in conn.execute("PRAGMA table_info(bookings)")}
    assert notnull["booker_role"] == 1
    with pytest.raises(sqlite3.IntegrityError, match="booker_role_mismatch"):
        conn.execute(sql, (data["alice"], data["room"], "staff"))         # Alice is a student


def test_only_a_guest_identity_can_hold_a_guest_booking(conn, data):
    with pytest.raises(sqlite3.IntegrityError, match="guest_booking_by_account"):
        BookingRepository(conn).create(data["alice"], data["room"], "2026-11-19", "10:00",
                                       "11:00", "Other", guest=True)
    guest = linked_student(conn, guest=True)
    bid = BookingRepository(conn).create(guest, data["room"], "2026-11-19", "10:00", "11:00",
                                         "Other", guest=True)
    # the guest registers later: the booking keeps its flag
    UserRepository(conn).upgrade_guest(guest, "Lee Park", PW_HASH, None, "MSc AI")
    assert BookingRepository(conn).get(bid)["booked_as_guest"] == 1


def test_a_booking_cannot_be_moved_to_a_person_of_another_role(conn, data):
    bid = BookingRepository(conn).create(data["alice"], data["room"], "2026-11-19", "10:00",
                                         "11:00", "Other")
    with pytest.raises(sqlite3.IntegrityError, match="booker_role_mismatch"):
        conn.execute("UPDATE bookings SET user_id = ? WHERE booking_id = ?",
                     (data["staff"], bid))


# ============================================================ event places
def test_an_event_place_says_when_it_was_cancelled_and_has_no_outcome_then(conn, data):
    event = BookingRepository(conn).create(data["staff"], data["lab"], "2026-11-25", "14:00",
                                           "15:00", "Teaching or workshop",
                                           booking_type="staff_event", event_capacity=5)
    linked_student(conn)
    place = AttendeeRepository(conn).add(event, "0000501")
    with pytest.raises(sqlite3.IntegrityError, match="cancelled_at"):
        conn.execute("UPDATE event_attendees SET status = 'cancelled' WHERE attendee_id = ?",
                     (place,))
    AttendeeRepository(conn).set_status(place, "cancelled")
    with pytest.raises(sqlite3.IntegrityError, match="outcome IS NULL"):
        conn.execute("UPDATE event_attendees SET outcome = 'attended' WHERE attendee_id = ?",
                     (place,))
    AttendeeRepository(conn).set_status(place, "confirmed")          # rejoined
    row = AttendeeRepository(conn).get_by_id(place)
    assert (row["status"], row["cancelled_at"]) == ("confirmed", None)


def test_erasing_an_account_cancels_its_future_places_with_a_time(conn, clock, data):
    """The erasure used to cancel places without saying when."""
    event = BookingRepository(conn).create(data["staff"], data["lab"], "2026-11-25", "14:00",
                                           "15:00", "Teaching or workshop",
                                           booking_type="staff_event", event_capacity=5)
    lee = linked_student(conn)
    place = AttendeeRepository(conn).add(event, "0000501")
    AccountService(conn, clock).anonymise(lee, data["admin"])
    row = conn.execute("SELECT * FROM event_attendees WHERE attendee_id = ?", (place,)).fetchone()
    assert (row["status"], row["student_number"]) == ("cancelled", None)
    assert UTC_TEXT.fullmatch(row["cancelled_at"])


# ============================================================ no-shows
def test_a_no_show_is_for_a_real_booking_or_event_place(conn, data):
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        NoShowRepository(conn).add(data["alice"], None, None, "booking", 424242)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        NoShowRepository(conn).add(data["alice"], None, None, "attendee", 424242)
    missed = missed_booking(conn, data["alice"], data["room"])
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):              # neither
        conn.execute("INSERT INTO no_show_events (user_id) VALUES (?)", (data["alice"],))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):              # both
        conn.execute("INSERT INTO no_show_events (user_id, booking_id, attendee_id)"
                     " VALUES (?, ?, 1)", (data["alice"], missed))
    assert NoShowRepository(conn).add(data["alice"], None, None, "booking", missed)
    assert not NoShowRepository(conn).add(data["alice"], None, None, "booking", missed)
    row = conn.execute("SELECT source_type, source_id FROM no_show_events").fetchone()
    assert tuple(row) == ("booking", missed)                      # generated, as before


def test_a_booking_with_a_no_show_cannot_be_deleted(conn, data):
    missed = missed_booking(conn, data["alice"], data["room"])
    NoShowRepository(conn).add(data["alice"], None, None, "booking", missed)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        BookingRepository(conn).delete(missed)


def test_a_no_show_counts_against_the_accounts_own_record(conn, data):
    lee = linked_student(conn)
    DirectoryRepository(conn).add("student", "0000502", "max@uni.ac.uk", "Max Ray", "")
    missed = missed_booking(conn, lee, data["room"])
    with pytest.raises(sqlite3.IntegrityError, match="no_show_wrong_record"):
        NoShowRepository(conn).add(lee, "student", "0000502", "booking", missed)
    with pytest.raises(sqlite3.IntegrityError, match="no_show_wrong_record"):
        NoShowRepository(conn).add(lee, "staff", "9999999", "booking", missed)
    assert NoShowRepository(conn).add(lee, "student", "0000501", "booking", missed)
    assert DirectoryRepository(conn).get("student", "0000501")["no_show_count"] == 1


# ============================================================ timestamps
def test_record_keeping_timestamps_are_utc_in_one_format(conn, clock, data):
    UserRepository(conn).record_login(data["alice"], utc_stamp(clock()))
    bid = BookingRepository(conn).create(data["alice"], data["room"], "2026-11-19", "10:00",
                                         "11:00", "Other")
    BookingRepository(conn).update(bid, reason="Group project work")
    AccountService(conn, clock).send_code("new@uni.ac.uk", "register", "Hello")
    lee = linked_student(conn)
    values = [
        *conn.execute("SELECT created_at, last_login_at FROM users WHERE user_id = ?",
                      (data["alice"],)).fetchone(),
        *conn.execute("SELECT created_at, updated_at FROM bookings WHERE booking_id = ?",
                      (bid,)).fetchone(),
        *conn.execute("SELECT created_at, expires_at FROM verification_codes").fetchone(),
        conn.execute("SELECT created_at FROM notification_logs").fetchone()[0],
        conn.execute("SELECT identity_verified_at FROM users WHERE user_id = ?",
                     (lee,)).fetchone()[0],
        conn.execute("SELECT created_at FROM institutional_students").fetchone()[0],
    ]
    assert all(UTC_TEXT.fullmatch(v) for v in values), values


def test_the_app_clock_is_stored_as_utc_whatever_the_time_zone():
    winter, summer = datetime(2026, 1, 15, 9, 0), datetime(2026, 7, 15, 9, 0)
    assert utc_stamp(winter, "Europe/London") == "2026-01-15T09:00:00Z"
    assert utc_stamp(summer, "Europe/London") == "2026-07-15T08:00:00Z"     # BST
    assert utc_stamp(winter, "Asia/Dubai") == "2026-01-15T05:00:00Z"
    assert utc_text_to_local("2026-01-15T05:00:00Z", "Asia/Dubai") == "2026-01-15 09:00"
    assert parse_utc("2026-01-15T05:00:00Z") == parse_utc("2026-01-15 05:00:00")


def test_sign_in_lockout_is_counted_in_utc(app, client, conn, clock, monkeypatch):
    """Failed attempts are stored in UTC; the lockout still ends on time in a zone
    far from UTC (the app clock is local)."""
    monkeypatch.setenv("APP_TIMEZONE", "Asia/Dubai")
    for _ in range(5):
        client.post("/login", data={"email": "alice@uni.ac.uk", "password": "wrong"})
    stored = conn.execute("SELECT created_at FROM login_attempts ORDER BY attempt_id DESC"
                          ).fetchone()[0]
    assert stored == utc_stamp(NOW, "Asia/Dubai")
    res = client.post("/login", data={"email": "alice@uni.ac.uk", "password": "password123"})
    assert "/account" not in (res.headers.get("Location") or "")          # still locked
    clock.advance(minutes=16)
    res = client.post("/login", data={"email": "alice@uni.ac.uk", "password": "password123"})
    assert res.status_code == 302 and "/login" not in res.headers["Location"]


# ============================================================ the upgrade to v12
@pytest.fixture
def v11_database(tmp_path):
    """A version 11 database (the schema before this review) holding the kinds of
    rows version 12 no longer accepts as they were."""
    path = tmp_path / "v11.db"
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.executescript((FIXTURES / "schema_v11.sql").read_text(encoding="utf-8"))
    c.executescript("""
        PRAGMA foreign_keys = OFF;
        INSERT INTO departments (department_id, name) VALUES (1, 'WMG');
        INSERT INTO booking_statuses (status_id, name, code) VALUES
            (1, 'Confirmed', 'confirmed'), (4, 'No-show', 'no_show');
        INSERT INTO booking_reasons (name) VALUES ('Other');
        INSERT INTO resource_types (type_id, name, category, sub_type)
            VALUES (1, 'Study room', 'study_room', 'Study room'),
                   (6, 'Classroom', 'lab_classroom', 'Classroom');
        INSERT INTO resources (resource_id, name, type_id, category, sub_type, capacity)
            VALUES (1, 'Room 1', 1, 'study_room', 'Study room', 4),
                   (2, 'Class 1', 6, 'lab_classroom', 'Classroom', 30);
        INSERT INTO institutional_students (student_number, email, full_name, course)
            VALUES ('0000601', 'ana@uni.ac.uk', 'Ana Lim', 'MSc AI');
        INSERT INTO users (user_id, full_name, email, role, student_number, identity_verified_at,
                           department_id, course, created_at, last_login_at)
            VALUES (1, 'Ana Lim', 'ana@uni.ac.uk', 'student', '0000601', '2026-11-01T12:00:00',
                    1, 'MSc AI', '2026-11-01 12:00:00', '2026-11-02T08:30:00');
        -- an older staff account with no record: upper-case email, a course, a reason
        -- without a suspension date
        INSERT INTO users (user_id, local_id, full_name, email, role, course,
                           suspension_reason)
            VALUES (2, 'S000002', 'Old Staff', 'Old.Staff@Uni.ac.uk', 'staff', 'Maths', 'x');
        INSERT INTO bookings (booking_id, user_id, resource_id, booking_date, end_date,
                              start_time, end_time, status_id, reason, booker_role, created_at)
            VALUES (1, 1, 1, '2026-11-10', '2026-11-10', '10:00', '11:00', 4, 'Other', NULL,
                    '2026-11-09 10:00:00'),
                   (2, 2, 2, '2026-11-11', '2026-11-11', '10:00', '11:00', 1, 'Other', NULL,
                    '2026-11-09 10:00:00');
        INSERT INTO bookings (booking_id, user_id, resource_id, booking_type, booker_role,
                              booking_date, end_date, start_time, end_time, status_id, reason,
                              event_capacity)
            VALUES (3, 2, 2, 'staff_event', 'staff', '2026-11-20', '2026-11-20', '14:00',
                    '15:00', 1, 'Other', 10);
        INSERT INTO event_attendees (attendee_id, booking_id, student_number, status, outcome,
                                     cancelled_at, updated_at)
            VALUES (1, 3, '0000601', 'cancelled', 'attended', NULL, '2026-11-12T10:00:00Z');
        INSERT INTO no_show_events (no_show_id, user_id, student_number, source_type, source_id)
            VALUES (1, 1, '0000601', 'booking', 1),
                   (2, 1, '0000601', 'booking', 999);   -- a booking that doesn't exist
        PRAGMA user_version = 11;
    """)
    c.commit()
    c.close()
    return path


def test_upgrading_from_v11_keeps_every_row_and_applies_the_new_rules(v11_database,
                                                                      monkeypatch, caplog):
    monkeypatch.setenv("APP_TIMEZONE", "Asia/Dubai")       # local times are converted
    c = connect(str(v11_database))
    init_db(c)
    tidied = " ".join(r.getMessage() for r in caplog.records)
    for change in ("a course on a staff account", "an email in capitals",
                   "a suspension reason with no suspension",
                   "an attendance outcome on a cancelled place"):
        assert change in tidied                     # nothing is changed without a word
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    assert Path(f"{v11_database}.bak-v11").exists()
    ana, old = (UserRepository(c).get(i) for i in (1, 2))
    # timestamps: SQLite's UTC and the app's local time both become UTC ...Z
    assert ana["created_at"] == "2026-11-01T12:00:00Z"
    assert ana["identity_verified_at"] == "2026-11-01T08:00:00Z"            # 12:00 in Dubai
    assert ana["last_login_at"] == "2026-11-02T04:30:00Z"
    assert BookingRepository(c).get(1)["created_at"] == "2026-11-09T10:00:00Z"
    # the older staff account (no record) is kept, tidied to the new rules
    assert (old["local_id"], old["email"], old["course"], old["suspension_reason"]) == (
        "S000002", "old.staff@uni.ac.uk", None, None)
    # every booking has the role of its person
    assert [BookingRepository(c).get(i)["booker_role"] for i in (1, 2, 3)] == [
        "student", "staff", "staff"]
    # the cancelled place gets a time and loses the outcome it couldn't have
    place = c.execute("SELECT * FROM event_attendees WHERE attendee_id = 1").fetchone()
    assert (place["cancelled_at"], place["outcome"]) == ("2026-11-12T10:00:00Z", None)
    # the student record takes the account's department
    assert DirectoryRepository(c).get("student", "0000601")["department"] == "WMG"
    # the real no-show is a foreign key now; the dangling one is kept aside, not lost
    assert [tuple(r) for r in c.execute("SELECT booking_id FROM no_show_events")] == [(1,)]
    kept = c.execute("SELECT row_data FROM migration_quarantine WHERE table_name ="
                     " 'no_show_events'").fetchall()
    assert len(kept) == 1 and '"source_id":999' in kept[0][0].replace(" ", "")
    c.close()
