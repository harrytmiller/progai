"""Admin access comes only from ADMIN_EMAILS (the .env file): a member of staff
whose email is listed, on an account linked to their staff record. Admins keep
their staff access, book as staff, and never decide about their own things."""

import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

import booking_system
import seed
from booking_system import codes, create_app
from booking_system.db import SCHEMA_VERSION, Status, connect, init_db
from booking_system.permissions import (
    ADMIN_ONLY,
    admin_emails,
    can,
    configure_admins,
    is_admin,
    parse_admin_emails,
)
from booking_system.repositories import (
    AuditRepository,
    BookingRepository,
    DirectoryRepository,
    ResourceRepository,
    UserRepository,
)
from booking_system.services import BookingError, BookingRequest
from booking_system.services.accounts import AccountService
from booking_system.services.appeals import AppealService
from booking_system.services.housekeeping import Housekeeping

from .conftest import PASSWORD, PW_HASH, STRONG, THURSDAY, code_from_email

FIXTURES = Path(__file__).parent / "fixtures"
SATURDAY = "2026-11-21"


def req(rid, start="10:00", end="11:00", **kw):
    return BookingRequest(rid, THURSDAY, start, end, "Other", **kw)


def staff_account(conn, staff_id, email, name="Second Admin"):
    """A member of staff with an account linked to their staff record."""
    DirectoryRepository(conn).add("staff", staff_id, email, name, "WMG")
    return UserRepository(conn).create(staff_id, name, email, PW_HASH, role="staff",
                                       staff_id=staff_id, verified_at="2026-11-01T00:00:00")


@pytest.fixture
def second_admin(conn, data):
    """Another member of staff, also listed in ADMIN_EMAILS."""
    user_id = staff_account(conn, "S700001", "second@uni.ac.uk")
    configure_admins({"admin@uni.ac.uk", "second@uni.ac.uk"})
    return user_id


def admin_client(app, email="admin@uni.ac.uk", **kwargs):
    client = app.test_client(**kwargs)
    client.post("/login", data={"email": email, "password": PASSWORD})
    return client


# ================================================================ the setting
def test_admin_emails_are_read_however_they_are_separated():
    assert parse_admin_emails(" A@Uni.ac.uk; b@uni.ac.uk\n c@uni.ac.uk,, ") == {
        "a@uni.ac.uk", "b@uni.ac.uk", "c@uni.ac.uk"}
    assert parse_admin_emails("") == frozenset() and parse_admin_emails(None) == frozenset()
    with pytest.raises(ValueError, match="not-an-email"):
        parse_admin_emails("admin@uni.ac.uk, not-an-email")


def test_a_mistyped_admin_list_stops_the_app_starting(db_path):
    with pytest.raises(RuntimeError, match="ADMIN_EMAILS: not an email address: oops"):
        create_app({"DATABASE": db_path, "TESTING": True, "SECRET_KEY": "t",
                    "ADMIN_EMAILS": "admin@uni.ac.uk oops"})


def test_the_env_file_is_read_but_never_beats_the_real_environment(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("# comment\nCRBS_TEST_FROM_FILE=file\nCRBS_TEST_BOTH=file\n")
    monkeypatch.setenv("CRBS_TEST_BOTH", "real")
    monkeypatch.setenv("CRBS_TEST_FROM_FILE", "placeholder")   # so the test cleans it up
    monkeypatch.delenv("CRBS_TEST_FROM_FILE")
    assert booking_system.load_env_file(env)
    assert os.environ["CRBS_TEST_FROM_FILE"] == "file"
    assert os.environ["CRBS_TEST_BOTH"] == "real"
    assert not booking_system.load_env_file(tmp_path / "missing.env")


def test_a_real_start_up_takes_admin_emails_from_the_env_file(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(f"ADMIN_EMAILS=boss@uni.ac.uk, deputy@uni.ac.uk\n"
                   f"BOOKING_DB={tmp_path / 'real.db'}\n")
    for key in ("ADMIN_EMAILS", "BOOKING_DB"):              # restored after the test
        monkeypatch.setenv(key, "placeholder")
        monkeypatch.delenv(key)
    monkeypatch.setenv("SECRET_KEY", "test-only")
    monkeypatch.setenv("BOOKING_LOG", str(tmp_path / "app.log"))
    monkeypatch.setattr(booking_system, "ENV_FILE", env)
    app = create_app()
    assert app.config["ADMIN_EMAILS"] == {"boss@uni.ac.uk", "deputy@uni.ac.uk"}
    assert app.config["DATABASE"] == str(tmp_path / "real.db")
    assert admin_emails() == {"boss@uni.ac.uk", "deputy@uni.ac.uk"}


def test_tests_and_other_configured_apps_never_read_the_env_file(db_path, monkeypatch):
    def refuse(*_):
        raise AssertionError(".env read by a configured app")
    monkeypatch.setattr(booking_system, "load_env_file", refuse)
    create_app({"DATABASE": db_path, "TESTING": True, "SECRET_KEY": "t"})


def test_the_example_env_file_documents_admin_emails_and_env_is_never_committed():
    root = Path(booking_system.__file__).resolve().parent.parent
    assert "ADMIN_EMAILS=" in (root / ".env.example").read_text()
    assert ".env" in (root / ".gitignore").read_text().split()


def test_seed_creates_an_env_file_only_when_there_is_none(tmp_path):
    env = tmp_path / ".env"
    assert seed._ensure_env_file(env, seed.ENV_EXAMPLE)
    assert "ADMIN_EMAILS=admin@uni.ac.uk" in env.read_text()
    env.write_text("ADMIN_EMAILS=someone.else@uni.ac.uk\n")
    assert not seed._ensure_env_file(env, seed.ENV_EXAMPLE)
    assert env.read_text() == "ADMIN_EMAILS=someone.else@uni.ac.uk\n"    # never changed


# ============================================================ who is an admin
def test_only_a_listed_member_of_staff_with_a_linked_account_is_an_admin(conn, data):
    users = UserRepository(conn)
    assert is_admin(users.get(data["admin"]))
    # listed, but not a linked staff account: never an admin
    configure_admins({"admin@uni.ac.uk", "alice@uni.ac.uk", "staff@uni.ac.uk"})
    assert not is_admin(users.get(data["alice"]))           # a student
    assert not is_admin(users.get(data["staff"]))           # staff, but no staff record link
    # a guest is always linked to their record (v12) - even then, never an admin
    DirectoryRepository(conn).add("staff", "S700002", "gus@uni.ac.uk", "Gus Guest", "")
    guest = users.create("S700002", "Gus Guest", "gus@uni.ac.uk", "", role="staff",
                         is_guest=True, staff_id="S700002", verified_at="2026-09-01T09:00:00")
    configure_admins({"admin@uni.ac.uk", "gus@uni.ac.uk"})
    assert not is_admin(users.get(guest))
    # a linked member of staff who isn't listed
    other = staff_account(conn, "S700003", "other@uni.ac.uk")
    assert not is_admin(users.get(other))
    # nobody, when the list is empty
    configure_admins(set())
    assert not is_admin(users.get(data["admin"]))


def test_the_email_is_matched_without_regard_to_case(conn, data):
    configure_admins(parse_admin_emails("ADMIN@UNI.AC.UK"))
    assert is_admin(UserRepository(conn).get(data["admin"]))


def test_an_erased_admin_is_no_longer_an_admin(conn, clock, data, second_admin):
    AccountService(conn, clock).anonymise(second_admin, data["admin"])
    assert not is_admin(UserRepository(conn).get(second_admin))


def test_the_database_cannot_store_admin_as_a_role(conn, data):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute("UPDATE users SET role = 'admin' WHERE user_id = ?", (data["staff"],))


def test_admins_keep_every_staff_permission(conn, data):
    admin = UserRepository(conn).get(data["admin"])
    for permission in ("book", "join_waitlist", "view_department_bookings", "mark_attendance",
                       "create_recurring", "view_department_analytics", *ADMIN_ONLY):
        assert can(admin, permission), permission
    assert not any(can(UserRepository(conn).get(data["staff"]), p) for p in ADMIN_ONLY)


# ================================================================ the website
def test_a_listed_admin_gets_the_admin_pages_and_others_do_not(app, conn, data):
    admin = admin_client(app)
    page = admin.get("/book").get_data(as_text=True)
    assert 'href="/admin/"' in page
    assert admin.get("/admin/").status_code == 200
    assert admin.get("/staff/").status_code == 200           # still staff too
    staff = admin_client(app, "staff@uni.ac.uk")
    assert staff.get("/admin/").status_code == 403
    assert 'href="/admin/"' not in staff.get("/book").get_data(as_text=True)


def test_a_listed_member_of_staff_who_registers_is_an_admin_and_a_student_is_not(
        app, conn, data):
    directory = DirectoryRepository(conn)
    directory.add("staff", "S700010", "dana@uni.ac.uk", "Dana Lee", "WMG")
    directory.add("student", "0070010", "sid@uni.ac.uk", "Sid Lee", "MSc AI")
    configure_admins({"admin@uni.ac.uk", "dana@uni.ac.uk", "sid@uni.ac.uk"})
    for role, number, email, expected in (("staff", "S700010", "dana@uni.ac.uk", 200),
                                          ("student", "0070010", "sid@uni.ac.uk", 403)):
        client = app.test_client()
        client.post("/register", data={"role": role, "institutional_id": number,
                                       "email": email, "password": STRONG,
                                       "confirm_password": STRONG, "privacy": "1"})
        client.post("/register/verify", data={"code": code_from_email(conn, email)})
        if role == "staff":
            client.set_up_authenticator(UserRepository(conn).get_by_email(email)["user_id"], STRONG)
        assert client.get("/admin/").status_code == expected, email
    assert UserRepository(conn).get_by_email("dana@uni.ac.uk")["role"] == "staff"


def test_taking_an_address_off_the_list_ends_admin_access_at_once(app, conn, data):
    admin = admin_client(app)
    assert admin.get("/admin/users").status_code == 200
    configure_admins(set())                     # what a restart without the address does
    assert admin.get("/admin/users").status_code == 403
    assert admin.get("/staff/").status_code == 200           # still a member of staff
    assert UserRepository(conn).get(data["admin"])["role"] == "staff"    # nothing stored


def test_admins_are_shown_as_admins_in_the_user_list(app, data):
    page = admin_client(app).get("/admin/users?role=admin").get_data(as_text=True)
    assert "Ada Admin" in page and "<strong>admin</strong>" in page
    assert "Sam Staff" not in page and "Alice Student" not in page


def test_admin_tools_require_an_authenticator_after_email_verification(app):
    admin = admin_client(app, enroll_admin=False)
    assert "/account/mfa" in admin.get("/admin/").headers["Location"]
    assert admin.get("/staff/").status_code == 200


# ======================================================= booking as staff
def test_an_admin_books_a_lab_from_the_book_page_under_staff_rules(app, conn, data):
    admin = admin_client(app)
    admin.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00",
                              "duration": "60", "attendees": "1",
                              "resource_id": data["lab"], "reason": "Other"})
    rows = BookingRepository(conn).search()[0]
    assert [(b["user_id"], b["booking_type"], b["booker_role"]) for b in rows] == [
        (data["admin"], "staff_private", "staff")]


def test_an_admin_hosts_an_event_like_any_member_of_staff(service, conn, data):
    bid = service.create(data["admin"], req(data["lab"], booking_type="staff_event",
                                            event_capacity=10, event_title="Workshop"))
    assert BookingRepository(conn).get(bid)["booking_type"] == "staff_event"


def test_the_admin_booking_form_cannot_book_for_yourself(app, conn, data):
    res = admin_client(app).post("/admin/bookings/new", data={
        "university_id": "9999999", "resource_id": data["lab"], "booking_date": "2026-11-19",
        "start_time": "10:00", "end_time": "11:00", "reason": "Other", "attendees": "1"},
        follow_redirects=True)
    assert "book it from the Book page" in res.get_data(as_text=True)
    assert BookingRepository(conn).search()[1] == 0


# ====================================================== never your own things
@pytest.fixture
def laptop(conn, data):
    return ResourceRepository(conn).create("Laptop 9", data["types"]["Computer"])


@pytest.fixture
def camera(conn, data):
    return ResourceRepository(conn).create("Camera 9", data["types"]["Camera"],
                                           device_number=1)


def test_an_admin_cannot_approve_their_own_request_but_another_admin_can(
        service, conn, data, laptop, second_admin):
    bid = service.create(data["admin"], req(laptop))
    assert BookingRepository(conn).get(bid)["status_id"] == Status.PENDING_APPROVAL
    for decide in (lambda: service.approve(bid, data["admin"]),
                   lambda: service.reject(bid, data["admin"], "no")):
        with pytest.raises(BookingError, match="your own request") as err:
            decide()
        assert err.value.code == codes.PERMISSION_DENIED
    service.approve(bid, second_admin)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CONFIRMED
    entry = [e for e in AuditRepository(conn).for_target("booking", bid)
             if e["actor_id"] == second_admin][-1]
    assert entry["actor_role"] == "admin"


def test_an_admin_cannot_decide_their_own_extension(service, conn, clock, data, camera,
                                                    second_admin):
    bid = service.create(data["admin"], req(camera, start="10:00", end="16:00",
                                            end_date=datetime.fromisoformat(SATURDAY).date()))
    clock.now = datetime(2026, 11, 19, 9, 50)
    service.check_out(bid, data["staff"])
    clock.now = datetime(2026, 11, 19, 12, 0)
    ext = service.request_extension(bid, data["admin"], "until", "Filming moved by a week.",
                                    until="2026-11-24T16:00")
    with pytest.raises(BookingError, match="your own extension request"):
        service.decide_extension(ext, data["admin"], True)
    service.decide_extension(ext, second_admin, True)
    assert BookingRepository(conn).get(bid)["end_date"] == "2026-11-24"


def test_an_admin_cannot_decide_their_own_appeal(conn, clock, data, second_admin):
    DirectoryRepository(conn).set_restricted("staff", "9999999", True)
    appeals = AppealService(conn, clock)
    appeal = appeals.submit(data["admin"], "I was teaching off-site that week.")
    with pytest.raises(BookingError, match="your own appeal"):
        appeals.decide(appeal, data["admin"], True, "fine")
    appeals.decide(appeal, second_admin, True, "Agreed")
    assert DirectoryRepository(conn).get("staff", "9999999")["is_restricted"] == 0


def test_an_admin_cannot_change_their_own_booking_from_the_admin_pages(service, data):
    bid = service.create(data["admin"], req(data["lab"]))
    with pytest.raises(BookingError, match="your own booking"):
        service.admin_update(bid, req(data["lab"], start="12:00", end="13:00"),
                             Status.CONFIRMED, actor_id=data["admin"])


def test_nobody_records_whether_they_came_to_their_own_booking(app, service, conn, clock,
                                                               data, second_admin):
    bid = service.create(data["admin"], req(data["lab"]))
    clock.now = datetime(2026, 11, 19, 10, 30)
    with pytest.raises(BookingError, match="Someone else records"):
        service.mark_attendance(bid, True, data["admin"])
    page = admin_client(app).get("/staff/?date=2026-11-19").get_data(as_text=True)
    assert "Your own booking: someone else records it" in page
    service.mark_attendance(bid, True, second_admin)
    assert BookingRepository(conn).get(bid)["checked_in_at"]


@pytest.mark.parametrize("path", ["/admin/users/{me}/suspend", "/admin/users/{me}/unsuspend",
                                  "/admin/users/{me}/no-shows/reset",
                                  "/admin/users/{me}/no-shows/exempt",
                                  "/admin/users/{me}/restriction",
                                  "/admin/users/{me}/details",
                                  "/admin/users/{me}/delete",
                                  "/admin/records/staff/9999999/restriction"])
def test_the_admin_pages_refuse_actions_on_your_own_account(app, conn, data, path):
    client = admin_client(app)
    before = dict(UserRepository(conn).get(data["admin"]))
    res = client.post(path.format(me=data["admin"]),
                                 data={"until": "2026-12-31", "reason": "x", "exempt": "1",
                                       "restricted": "1", "full_name": "Changed"},
                                 follow_redirects=True)
    assert "another admin needs to do this" in res.get_data(as_text=True)
    assert dict(UserRepository(conn).get(data["admin"])) == before
    assert DirectoryRepository(conn).get("staff", "9999999")["is_restricted"] == 0


def test_the_admin_pages_refuse_deciding_your_own_request(app, service, conn, data, laptop):
    bid = service.create(data["admin"], req(laptop))
    res = admin_client(app).post(f"/admin/loans/{bid}/approve", follow_redirects=True)
    assert "your own booking, so another admin needs to do this" in res.get_data(as_text=True)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.PENDING_APPROVAL


def test_the_admin_pages_refuse_your_own_series_extension_and_appeal(
        app, service, conn, clock, data, camera):
    series = service.create_series(data["admin"], data["lab"], THURSDAY, "10:00", "11:00",
                                   occurrences=2, interval_weeks=1, reason="Other",
                                   attendees=1, actor_id=data["admin"])
    loan = service.create(data["admin"], req(camera, start="12:00", end="16:00",
                                             end_date=datetime.fromisoformat(SATURDAY).date()))
    clock.now = datetime(2026, 11, 19, 11, 55)
    service.check_out(loan, data["staff"])
    clock.now = datetime(2026, 11, 19, 13, 0)
    ext = service.request_extension(loan, data["admin"], "until", "Filming moved by a week.",
                                    until="2026-11-24T16:00")
    DirectoryRepository(conn).set_restricted("staff", "9999999", True)
    appeal = AppealService(conn, clock).submit(data["admin"], "I was teaching off-site.")
    client = admin_client(app)
    for path, what in ((f"/admin/series/{series['series_id']}/cancel", "recurring booking"),
                       (f"/admin/extensions/{ext}/decide", "extension request"),
                       (f"/admin/appeals/{appeal}/decide", "appeal")):
        res = client.post(path, data={"from_date": "2026-11-19", "decision": "approve",
                                      "notes": "ok"}, follow_redirects=True)
        assert f"your own {what}, so another admin" in res.get_data(as_text=True), path
    assert conn.execute("SELECT COUNT(*) FROM bookings WHERE series_id = ? AND status_id = ?",
                        (series["series_id"], Status.CANCELLED)).fetchone()[0] == 0
    assert conn.execute("SELECT status FROM loan_extensions WHERE extension_id = ?",
                        (ext,)).fetchone()[0] == "pending"
    assert conn.execute("SELECT status FROM no_show_appeals WHERE appeal_id = ?",
                        (appeal,)).fetchone()[0] == "pending"


# ============================================================ keeping one admin
def test_the_only_admin_cannot_delete_their_own_account(app, conn, data):
    res = admin_client(app).post("/account/delete", data={"password": PASSWORD},
                                 follow_redirects=True)
    assert "only admin" in res.get_data(as_text=True)
    assert UserRepository(conn).get(data["admin"])["anonymised_at"] is None


def test_with_two_admins_one_may_leave(conn, clock, data, second_admin):
    AccountService(conn, clock).anonymise(data["admin"], second_admin)
    assert UserRepository(conn).count_admins(admin_emails()) == 1
    with pytest.raises(BookingError, match="only admin"):
        AccountService(conn, clock).anonymise(second_admin, second_admin)


# ====================================================== jobs that find admins
def test_alerts_for_admins_go_to_the_listed_staff_accounts(conn, data, second_admin):
    configure_admins({"admin@uni.ac.uk", "second@uni.ac.uk", "staff@uni.ac.uk"})
    assert UserRepository(conn).admin_ids(admin_emails()) == [data["admin"], second_admin]


def test_data_retention_keeps_listed_admins(conn, clock, data):
    conn.execute("UPDATE users SET created_at = '2020-01-01 00:00:00', last_login_at = NULL"
                 " WHERE user_id IN (?, ?)", (data["admin"], data["staff"]))
    Housekeeping(conn, clock).run()
    users = UserRepository(conn)
    assert users.get(data["admin"])["anonymised_at"] is None
    assert users.get(data["staff"])["anonymised_at"]


# =========================================================== command line
def test_the_admins_command_says_where_each_listed_address_stands(app, data):
    app.config["ADMIN_EMAILS"] = frozenset({"admin@uni.ac.uk", "alice@uni.ac.uk",
                                            "staff@uni.ac.uk", "ghost@uni.ac.uk"})
    out = app.test_cli_runner().invoke(args=["admins"]).output
    assert "admin@uni.ac.uk: admin (staff 9999999, Ada Admin)" in out
    assert "alice@uni.ac.uk: a student account" in out
    assert "staff@uni.ac.uk: an account not linked to a staff record" in out
    assert "ghost@uni.ac.uk: no staff record has this email" in out


# =================================================================== upgrade
def _upgrade_v7(tmp_path, add_staff_record):
    path = tmp_path / "v7.db"
    shutil.copy(FIXTURES / "seeded_v7.db", path)
    c = connect(str(path))
    old_admin = c.execute("SELECT user_id, university_id FROM users WHERE role = 'admin'"
                          ).fetchone()
    if add_staff_record:
        c.execute("INSERT INTO institutional_staff (staff_id, email, full_name)"
                  " VALUES ('S799999', 'admin@uni.ac.uk', 'Alex Morgan')")
        c.commit()
    init_db(c)
    return c, old_admin


def test_upgrading_links_a_former_admin_to_their_staff_record(tmp_path):
    c, (user_id, _) = _upgrade_v7(tmp_path, add_staff_record=True)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    row = UserRepository(c).get(user_id)
    assert (row["role"], row["staff_id"], row["university_id"], row["full_name"]) == (
        "staff", "S799999", "S799999", "Alex Morgan")
    assert row["identity_verified_at"] and is_admin(row)      # listed in ADMIN_EMAILS
    assert c.execute("SELECT COUNT(*) FROM users WHERE role NOT IN ('student', 'staff')"
                     ).fetchone()[0] == 0
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    c.close()


def test_upgrading_keeps_a_former_admin_without_a_staff_record_as_unlinked_staff(tmp_path):
    c, (user_id, old_id) = _upgrade_v7(tmp_path, add_staff_record=False)
    row = UserRepository(c).get(user_id)
    assert (row["role"], row["staff_id"], row["university_id"]) == ("staff", None, old_id)
    assert not is_admin(row)            # admin access needs a staff record and the list
    roles = {r[0] for r in c.execute("SELECT DISTINCT actor_role FROM audit_logs")}
    assert "admin" in roles             # what admins did before keeps its label
    c.close()


def test_create_admin_links_a_former_admin_account_after_the_upgrade(tmp_path, clock):
    """No staff record at upgrade time: import it, then create-admin links the old
    account (its history kept) and sets the password given on the server."""
    c, (user_id, _) = _upgrade_v7(tmp_path, add_staff_record=False)
    bookings_before = c.execute("SELECT COUNT(*) FROM audit_logs WHERE actor_id = ?",
                                (user_id,)).fetchone()[0]
    DirectoryRepository(c).add("staff", "S799999", "admin@uni.ac.uk", "Alex Morgan",
                               "Learning Resources")
    c.commit()
    c.close()
    app = create_app({"DATABASE": str(tmp_path / "v7.db"), "TESTING": True, "SECRET_KEY": "t",
                      "CLOCK": clock, "ADMIN_EMAILS": "admin@uni.ac.uk"})
    result = app.test_cli_runner().invoke(args=["create-admin", "--email", "admin@uni.ac.uk"],
                                          input=f"{STRONG}\n" * 2)
    assert result.exit_code == 0 and "now linked to staff record S799999" in result.output
    c = connect(str(tmp_path / "v7.db"))
    row = UserRepository(c).get(user_id)
    assert (row["staff_id"], row["full_name"], row["role"]) == ("S799999", "Alex Morgan", "staff")
    assert is_admin(row) and row["password_hash"].startswith("$argon2id$")
    assert c.execute("SELECT COUNT(*) FROM audit_logs WHERE actor_id = ?",
                     (user_id,)).fetchone()[0] == bookings_before        # history kept
    c.close()
