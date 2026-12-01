"""Phase 1, database: the version 3 -> 4 upgrade, quarantine instead of data
loss, and the constraints / triggers that enforce the critical rules."""

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from booking_system.db import (
    SCHEMA_VERSION,
    MigrationError,
    Status,
    connect,
    init_db,
    transaction,
)
from booking_system.permissions import configure_admins, is_admin
from booking_system.repositories import (
    AttendeeRepository,
    AuditRepository,
    BookingRepository,
    DirectoryRepository,
    EmailRepository,
    ResourceRepository,
    UserRepository,
)

FIXTURES = Path(__file__).with_name("fixtures")


def _v3_database(path):
    """A version-3 database built from the frozen v3 schema, with one of everything."""
    c = sqlite3.connect(path)
    c.executescript((FIXTURES / "schema_v3.sql").read_text())
    c.executescript("""
        INSERT INTO booking_statuses VALUES (1,'Confirmed'),(2,'Cancelled'),(3,'Completed'),
                                            (4,'No-show');
        INSERT INTO resource_types (name) VALUES ('Study room'), ('Computer lab'),
            ('Specialist equipment'), ('Academic support session'), ('Group-work space'),
            ('Camera');
        INSERT INTO booking_reasons VALUES ('Individual study'), ('Other');
        INSERT INTO users (user_id, university_id, full_name, email, password_hash, is_guest)
            VALUES (1, '1000001', 'Ann Account', 'ann@uni.ac.uk', 'pbkdf2:sha256:1$x$y', 0),
                   (2, '1000002', 'Gus Guest', 'gus@uni.ac.uk', '', 1);
        INSERT INTO resources (resource_id, name, type_id, capacity)
            VALUES (1, 'Room 1', 1, 4), (2, 'GPU 1', 3, 1), (3, 'Cam A', 6, 1),
                   (4, 'Cam B', 6, 1);
        INSERT INTO bookings (booking_id, user_id, resource_id, booking_date, start_time,
                              end_time, status_id, reason)
            VALUES (1, 1, 1, '2026-11-10', '10:00', '11:00', 4, 'Individual study'),
                   (2, 2, 1, '2026-11-11', '10:00', '11:00', 1, 'Individual study'),
                   (3, 1, 3, '2026-11-12', '10:00', '11:00', 3, 'Other');
        INSERT INTO booking_events (booking_id, actor_id, action, details, created_at)
            VALUES (1, 1, 'created', 'Tue 10 Nov 10:00-11:00', '2026-11-01 09:00:00'),
                   (3, 1, 'deleted', 'GPU 2 Thu 12 Nov 10:00-11:00 for Ann Account (Completed)',
                    '2026-11-02 09:00:00'),
                   (NULL, 1, 'series_created', 'series #1: 2 of 2 booked', '2026-11-03 09:00:00');
        INSERT INTO emails (to_address, subject, body, sent_at, attempts)
            VALUES ('ann@uni.ac.uk', 'Sent', 'b', '2026-11-01 09:00:00', 1),
                   ('gus@uni.ac.uk', 'Waiting', 'b', NULL, 0),
                   ('x@uni.ac.uk', 'Gave up', 'b', NULL, 5);
        PRAGMA user_version = 3;
    """)
    c.commit()
    c.close()


@pytest.fixture
def v3_path(tmp_path):
    path = str(tmp_path / "v3.db")
    _v3_database(path)
    return path


# ------------------------------------------------------------------ upgrade
def test_v3_upgrade_keeps_every_row_and_backfills(v3_path):
    c = connect(v3_path)
    init_db(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2
    assert c.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 3
    assert c.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 3
    assert c.execute("SELECT COUNT(*) FROM notification_logs").fetchone()[0] == 3
    assert c.execute("SELECT COUNT(*) FROM migration_quarantine").fetchone()[0] == 0
    # lendable devices got unit numbers and a category; their bookings became loans
    cams = c.execute("SELECT name, category, sub_type, device_number FROM resources"
                     " WHERE type_id = 6 ORDER BY resource_id").fetchall()
    assert [tuple(r) for r in cams] == [("Cam A", "physical_device", "Camera", 1),
                                        ("Cam B", "physical_device", "Camera", 2)]
    loan = BookingRepository(c).get(3)
    assert loan["booking_type"] == "device_loan"
    assert loan["expected_return_at"] == "2026-11-12T11:00"
    # in-place specialist equipment keeps working like a room (self check-in)
    gpu = ResourceRepository(c).get(2)
    assert (gpu["category"], gpu["device_number"]) == ("specialist_equipment", None)
    # the guest booking still says it was made as a guest (who: the user row)
    guest = BookingRepository(c).get(2)
    assert (guest["booked_as_guest"], guest["full_name"], guest["email"]) == \
        (1, "Gus Guest", "gus@uni.ac.uk")
    assert BookingRepository(c).get(1)["booker_role"] == "student"
    # the old event log is now the audit log, without the person's name
    rows = {r["action"]: r for r in AuditRepository(c).recent(10)}
    assert rows["deleted"]["details"] == "GPU 2 Thu 12 Nov 10:00-11:00"
    assert rows["series_created"]["target_type"] == "series"
    assert rows["created"]["actor_role"] == "student"
    assert rows["created"]["created_at"] == "2026-11-01T09:00:00Z"
    # the email outbox is now the notification log with a true status
    statuses = {r["subject"]: r["status"] for r in EmailRepository(c).recent()}
    assert statuses == {"Sent": "sent", "Waiting": "pending", "Gave up": "failed"}
    assert Path(v3_path + ".bak-v3").exists()            # backup taken first
    c.close()


def test_upgrade_of_the_real_demo_database(tmp_path):
    """The seeded v3 demo database (2,589 bookings) upgrades with nothing lost."""
    path = tmp_path / "seeded.db"
    shutil.copy(FIXTURES / "seeded_v3.db", path)
    c = connect(str(path))
    names = ("users", "bookings", "resources", "waitlist", "closures")
    before = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in names}
    events = c.execute("SELECT COUNT(*) FROM booking_events").fetchone()[0]
    init_db(c)
    assert {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in names} == before
    assert c.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == events
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    c.close()


def test_rows_the_new_schema_refuses_are_quarantined_not_dropped(v3_path):
    c = sqlite3.connect(v3_path)
    # a guest record with a password breaks a v4 rule; it has no bookings
    c.execute("INSERT INTO users (user_id, university_id, full_name, email, password_hash,"
              " is_guest) VALUES (9, '1000009', 'Odd Guest', 'odd@uni.ac.uk', 'hash', 1)")
    c.commit()
    c.close()
    c = connect(v3_path)
    init_db(c)
    row = c.execute("SELECT * FROM migration_quarantine").fetchone()
    assert row["table_name"] == "users" and json.loads(row["row_data"])["email"] == \
        "odd@uni.ac.uk"
    assert UserRepository(c).get(9) is None
    c.close()


def test_upgrade_fails_closed_when_it_would_break_references(v3_path):
    """If a refused row is still referenced (a guest with a password AND bookings),
    the upgrade stops and the database is left exactly as it was."""
    c = sqlite3.connect(v3_path)
    c.execute("UPDATE users SET password_hash = 'hash' WHERE user_id = 2")
    c.commit()
    c.close()
    c = connect(v3_path)
    with pytest.raises(MigrationError):
        init_db(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 3
    assert c.execute("SELECT COUNT(*) FROM booking_events").fetchone()[0] == 3
    c.close()


def test_a_newer_database_is_refused(conn):
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(MigrationError):
        init_db(conn)


def test_fresh_install_twice_is_harmless(db_path):
    for _ in range(2):
        c = connect(db_path)
        init_db(c)
        c.close()
    c = connect(db_path)
    assert c.execute("SELECT COUNT(*) FROM resource_types").fetchone()[0] == 9
    assert c.execute("SELECT code FROM booking_statuses WHERE status_id = 5").fetchone()[0] == \
        "pending_approval"
    c.close()


# --------------------------------------------------------------- constraints
def _student(conn, number="0012345", email="s@uni.ac.uk"):
    DirectoryRepository(conn).add("student", number, email, "Sam Student", "MSc AI")
    return number


def test_student_numbers_keep_leading_zeros(conn):
    _student(conn, "0000042")
    assert DirectoryRepository(conn).get("student", "0000042")["student_number"] == "0000042"


def test_directory_link_must_match_role(conn):
    number = _student(conn)
    users = UserRepository(conn)
    with pytest.raises(sqlite3.IntegrityError):         # a staff account can't use a student id
        users.create(number, "X", "x@uni.ac.uk", "h", role="staff", student_number=number,
                     verified_at="2026-11-18")
    # the ID shown is always the record's (generated, so it can't disagree) ...
    shown = users.create("9999990", "X", "y@uni.ac.uk", "h", role="student",
                         student_number=number, verified_at="2026-11-18")
    assert users.get(shown)["university_id"] == number
    conn.execute("DELETE FROM users WHERE user_id = ?", (shown,))
    with pytest.raises(sqlite3.IntegrityError):         # ... and a linked account has no own ID
        conn.execute("INSERT INTO users (local_id, full_name, email, student_number,"
                     " identity_verified_at) VALUES ('9999990', 'X', 'z@uni.ac.uk', ?, 'x')",
                     (number,))
    with pytest.raises(sqlite3.IntegrityError):         # admins have no directory identity
        users.create(number, "X", "x@uni.ac.uk", "h", role="admin", student_number=number,
                     verified_at="2026-11-18")
    with pytest.raises(sqlite3.IntegrityError):         # no link to a record that isn't there
        users.create("7654321", "X", "x@uni.ac.uk", "h", role="student",
                     student_number="7654321", verified_at="2026-11-18")


def test_one_account_per_directory_identity(conn):
    number = _student(conn)
    users = UserRepository(conn)
    users.create(number, "A", "a@uni.ac.uk", "h", student_number=number, verified_at="x")
    with pytest.raises(sqlite3.IntegrityError):
        users.create("other", "B", "b@uni.ac.uk", "h", student_number=number, verified_at="x")


def test_guests_never_have_a_password(conn):
    with pytest.raises(sqlite3.IntegrityError):
        UserRepository(conn).create("1231231", "G", "g@uni.ac.uk", "hash", is_guest=True)


def test_directory_records_with_users_cannot_be_deleted(conn):
    number = _student(conn)
    UserRepository(conn).create(number, "A", "a@uni.ac.uk", "h", student_number=number,
                                verified_at="x")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM institutional_students WHERE student_number = ?", (number,))


def test_device_units_are_unique_and_numbered(conn, data):
    resources = ResourceRepository(conn)
    camera = data["types"]["Camera"]
    first = resources.create("Camera A", camera)
    second = resources.create("Camera B", camera)
    assert [resources.get(r)["device_number"] for r in (first, second)] == [1, 2]
    with pytest.raises(sqlite3.IntegrityError):
        resources.create("Camera C", camera, device_number=1)
    assert resources.get(first)["category"] == "physical_device"


def test_resource_category_always_matches_its_type(conn, data):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE resources SET category = 'study_room' WHERE resource_id = ?",
                     (data["lab"],))


def test_booking_type_must_suit_the_resource(conn, data):
    repo = BookingRepository(conn)
    with pytest.raises(sqlite3.IntegrityError, match="booking_type_category"):
        repo.create(data["alice"], data["room"], "2026-11-19", "10:00", "11:00",
                    "Individual study", booking_type="device_loan")
    with pytest.raises(sqlite3.IntegrityError, match="booking_type_category"):
        repo.create(data["staff"], data["room"], "2026-11-19", "10:00", "11:00",
                    "Individual study", booking_type="staff_event", event_capacity=2)


def test_booking_field_rules(conn, data):
    repo = BookingRepository(conn)
    args = (data["alice"], data["room"], "2026-11-19")
    with pytest.raises(sqlite3.IntegrityError):         # start must be before end
        repo.create(*args, "11:00", "10:00", "Individual study")
    with pytest.raises(sqlite3.IntegrityError):         # only room requests carry a note
        repo.create(data["staff"], data["lab"], "2026-11-19", "10:00", "11:00",
                    "Individual study", booking_type="staff_private", request_note="why")
    with pytest.raises(sqlite3.IntegrityError):         # pending without saying why: no
        repo.create(*args, "10:00", "11:00", "Individual study",
                    status_id=Status.PENDING_APPROVAL)
    assert repo.create(*args, "16:00", "17:00", "Individual study",
                       status_id=Status.PENDING_APPROVAL, request_note="extra revision")
    camera = ResourceRepository(conn).create("Cam", data["types"]["Camera"])
    with pytest.raises(sqlite3.IntegrityError):         # returned needs a return time
        repo.create(data["alice"], camera, "2026-11-19", "10:00", "11:00", "Other",
                    status_id=Status.RETURNED)
    with pytest.raises(sqlite3.IntegrityError):         # pending is for computer requests
        repo.create(*args, "10:00", "11:00", "Individual study",
                    status_id=Status.PENDING_APPROVAL)
    first = repo.create(*args, "10:00", "11:00", "Individual study", idempotency_key="k" * 20)
    with pytest.raises(sqlite3.IntegrityError):         # idempotency keys are unique
        repo.create(*args, "12:00", "13:00", "Individual study", idempotency_key="k" * 20)
    assert first


def test_half_open_intervals_allow_back_to_back(conn, data):
    repo = BookingRepository(conn)
    repo.create(data["alice"], data["room"], "2026-11-19", "10:00", "11:00", "Individual study")
    repo.create(data["bob"], data["room"], "2026-11-19", "11:00", "12:00", "Individual study")
    with pytest.raises(sqlite3.IntegrityError, match="booking_overlap"):
        repo.create(data["carol"], data["room"], "2026-11-19", "10:59", "11:30",
                    "Individual study")


def test_released_bookings_do_not_hold_the_resource(conn, data):
    computer = ResourceRepository(conn).create("Laptop 1", data["types"]["Computer"])
    repo = BookingRepository(conn)
    held = repo.create(data["alice"], computer, "2026-11-19", "10:00", "11:00", "Other",
                       status_id=Status.PENDING_APPROVAL, hold_until="2026-11-19T10:00")
    conn.execute("UPDATE bookings SET status_id = ?, hold_until = NULL WHERE booking_id = ?",
                 (Status.RELEASED, held))
    assert repo.create(data["bob"], computer, "2026-11-19", "10:00", "11:00", "Other")


def test_one_checkout_per_device(conn, data):
    repo = BookingRepository(conn)
    camera = ResourceRepository(conn).create("Cam", data["types"]["Camera"])
    a = repo.create(data["alice"], camera, "2026-11-18", "08:00", "09:00", "Other")
    b = repo.create(data["bob"], camera, "2026-11-18", "10:00", "11:00", "Other")
    conn.execute("UPDATE bookings SET status_id = ? WHERE booking_id = ?", (Status.CHECKED_OUT, a))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE bookings SET status_id = ? WHERE booking_id = ?",
                     (Status.CHECKED_OUT, b))


def _event(conn, data, places):
    conn.execute("UPDATE users SET role = 'staff' WHERE user_id = ?", (data["staff"],))
    return BookingRepository(conn).create(data["staff"], data["lab"], "2026-11-19", "10:00",
                                          "11:00", "Teaching or workshop",
                                          booking_type="staff_event", event_capacity=places,
                                          attendees=places, booker_role="staff")


def test_event_capacity_is_enforced_by_the_database(conn, data):
    event = _event(conn, data, 1)
    attendees = AttendeeRepository(conn)
    attendees.add(event, _student(conn, "0000001", "a1@uni.ac.uk"))
    number = _student(conn, "0000002", "a2@uni.ac.uk")
    with pytest.raises(sqlite3.IntegrityError, match="event_full"):
        attendees.add(event, number)
    with pytest.raises(sqlite3.IntegrityError, match="event_capacity_exceeds_room"):
        conn.execute("UPDATE bookings SET event_capacity = 999 WHERE booking_id = ?", (event,))


def test_attendees_must_be_directory_students_on_events(conn, data):
    event = _event(conn, data, 5)
    attendees = AttendeeRepository(conn)
    number = _student(conn)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):   # not on the record
        attendees.add(event, "0999999")
    room = BookingRepository(conn).create(data["alice"], data["room"], "2026-11-19", "12:00",
                                          "13:00", "Individual study")
    with pytest.raises(sqlite3.IntegrityError, match="attendee_not_event"):
        attendees.add(room, number)
    place = attendees.add(event, number)
    with pytest.raises(sqlite3.IntegrityError):         # once per event
        attendees.add(event, number)
    # name and email are read from the directory, not stored on the place
    assert attendees.get_by_id(place)["student_email"] == "s@uni.ac.uk"


def test_audit_log_is_append_only(conn):
    audit_id = AuditRepository(conn).add("created", "booking", 1, None, {"details": "x"})
    with pytest.raises(sqlite3.IntegrityError, match="append_only"):
        conn.execute("UPDATE audit_logs SET action = 'x' WHERE audit_id = ?", (audit_id,))
    with pytest.raises(sqlite3.IntegrityError, match="append_only"):
        conn.execute("DELETE FROM audit_logs WHERE audit_id = ?", (audit_id,))


def test_audit_rows_record_role_and_request(conn, data):
    from booking_system.context import request_id_var
    token = request_id_var.set("req12345")
    try:
        AuditRepository(conn).add("created", "booking", 7, data["admin"], {"from": None})
    finally:
        request_id_var.reset(token)
    row = AuditRepository(conn).recent(1)[0]
    assert (row["actor_role"], row["request_id"], row["target_id"]) == ("admin", "req12345", "7")


def test_notification_status_matches_delivery(conn):
    emails = EmailRepository(conn)
    log_id = emails.queue("a@uni.ac.uk", "S", "B", "booking_confirmed")
    row = conn.execute("SELECT * FROM notification_logs WHERE log_id = ?", (log_id,)).fetchone()
    assert (row["status"], row["sent_at"], row["notification_type"]) == \
        ("pending", None, "booking_confirmed")
    with pytest.raises(sqlite3.IntegrityError):         # 'sent' without a time is impossible
        conn.execute("UPDATE notification_logs SET status = 'sent' WHERE log_id = ?", (log_id,))
    for _ in range(EmailRepository.MAX_ATTEMPTS):
        emails.mark_failed(log_id, "down")
    assert conn.execute("SELECT status FROM notification_logs WHERE log_id = ?",
                        (log_id,)).fetchone()[0] == "failed"


def test_transaction_rolls_back_everything(conn, data):
    with pytest.raises(RuntimeError), transaction(conn):
        BookingRepository(conn).create(data["alice"], data["room"], "2026-11-19", "10:00",
                                       "11:00", "Individual study")
        AuditRepository(conn).add("created", "booking", 1)
        raise RuntimeError("boom")
    assert conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 0


# ---------------------------------------------------------------- seed and CLI
def _seed_rows(path):
    c = connect(str(path))
    rows = [tuple(r) for r in c.execute(
        "SELECT booking_id, user_id, resource_id, booking_date, start_time, end_time,"
        " status_id, booking_type FROM bookings ORDER BY booking_id")]
    counter = c.execute("SELECT SUM(no_show_count) FROM student_records").fetchone()[0]
    # a missed booking, an absent event place or an uncollected device: one event each
    no_shows = c.execute("SELECT COUNT(*) FROM no_show_events WHERE role = 'student'"
                         " AND voided_at IS NULL AND forgiven_at IS NULL").fetchone()[0]
    problems = c.execute("PRAGMA foreign_key_check").fetchall()
    c.close()
    return rows, counter, no_shows, problems


def test_seed_is_repeatable_and_consistent(tmp_path):
    from datetime import date

    import seed
    for name in ("a.db", "b.db"):
        seed.seed(db_path=tmp_path / name, today=date(2026, 11, 18), weeks_back=1,
                  weeks_ahead=1)
    a, b = _seed_rows(tmp_path / "a.db"), _seed_rows(tmp_path / "b.db")
    assert a[0] == b[0] and len(a[0]) > 50
    assert a[1] == a[2]              # the directory counter matches the real no-shows
    assert a[3] == []


def test_seed_refuses_production(tmp_path):
    import subprocess
    import sys
    project = Path(__file__).resolve().parent.parent
    env = {**__import__("os").environ, "APP_ENV": "production"}
    done = subprocess.run([sys.executable, str(project / "seed.py")], env=env, cwd=tmp_path,
                          capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode != 0 and "refuses" in (done.stdout + done.stderr)


def test_cli_imports_the_directory_without_overwriting(app, conn, tmp_path):
    csv_file = tmp_path / "students.csv"
    csv_file.write_text("institutional_id,email,full_name,course\n"
                        "0123456,New.One@uni.ac.uk,New One,MSc AI\n"
                        "1111111,changed@uni.ac.uk,Changed Name,Other\n", encoding="utf-8")
    result = app.test_cli_runner().invoke(args=["import-directory", str(csv_file),
                                                "--role", "student"])
    assert result.exit_code == 0 and "1 added, 1 already there" in result.output
    d = DirectoryRepository(conn)
    assert d.get("student", "0123456")["email"] == "new.one@uni.ac.uk"
    assert d.get("student", "1111111")["email"] == "alice@uni.ac.uk"      # untouched


def test_cli_links_legacy_accounts(app, conn, data):
    result = app.test_cli_runner().invoke(args=["link-legacy-accounts"])
    assert result.exit_code == 0 and "Linked 1" in result.output
    assert UserRepository(conn).get(data["alice"])["student_number"] == "1111111"


def test_cli_creates_the_account_of_a_listed_member_of_staff(app, conn):
    """create-admin: for an address in ADMIN_EMAILS with a staff record. The
    account is a linked staff account; ADMIN_EMAILS is what makes it an admin."""
    DirectoryRepository(conn).add("staff", "S900001", "boss@uni.ac.uk", "Boss Person", "WMG")

    def run(email, password="Very-long-admin-pass-2026"):
        return app.test_cli_runner().invoke(args=["create-admin", "--email", email],
                                            input=f"{password}\n{password}\n")
    unlisted = run("boss@uni.ac.uk")
    assert unlisted.exit_code != 0 and "isn't in ADMIN_EMAILS" in unlisted.output
    app.config["ADMIN_EMAILS"] = frozenset({"admin@uni.ac.uk", "boss@uni.ac.uk",
                                            "nobody@uni.ac.uk"})
    configure_admins(app.config["ADMIN_EMAILS"])
    no_record = run("nobody@uni.ac.uk")
    assert no_record.exit_code != 0 and "No staff record" in no_record.output
    weak = run("boss@uni.ac.uk", password="password")
    assert weak.exit_code != 0 and UserRepository(conn).get_by_email("boss@uni.ac.uk") is None
    result = run("boss@uni.ac.uk")
    assert result.exit_code == 0, result.output
    boss = UserRepository(conn).get_by_email("boss@uni.ac.uk")
    assert (boss["role"], boss["staff_id"], boss["full_name"]) == ("staff", "S900001",
                                                                    "Boss Person")
    assert is_admin(boss) and boss["password_hash"].startswith("$argon2id$")
    again = run("boss@uni.ac.uk")
    assert again.exit_code == 0 and "already has an account" in again.output
