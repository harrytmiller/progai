"""Phase 1, identity: registration and guest booking are verified against the
institutional directory, email ownership is proven, roles come from the
server, guest history is linked on registration, and passwords use Argon2id."""

import re
import threading
from datetime import UTC

import pytest
from werkzeug.security import generate_password_hash

from booking_system import codes
from booking_system.db import connect
from booking_system.passwords import hash_password, verify_password
from booking_system.permissions import admin_emails
from booking_system.repositories import (
    AuditRepository,
    BookingRepository,
    DirectoryRepository,
    UserRepository,
)
from booking_system.services.accounts import AccountService
from booking_system.validation import ValidationError

from .conftest import NOW, STRONG, THURSDAY, code_from_email, latest_email

STUDENT = {"role": "student", "institutional_id": "0045678", "email": "nia@uni.ac.uk",
           "password": STRONG, "confirm_password": STRONG, "privacy": "1"}
STAFF = {"role": "staff", "institutional_id": "S100200", "email": "omar@uni.ac.uk",
         "password": STRONG, "confirm_password": STRONG, "privacy": "1"}


@pytest.fixture
def directory(conn):
    d = DirectoryRepository(conn)
    d.add("student", "0045678", "nia@uni.ac.uk", "Nia Okafor", "MSc Applied AI")
    d.add("student", "0099999", "zed@uni.ac.uk", "Zed Quinn", "BSc History")
    d.add("staff", "S100200", "omar@uni.ac.uk", "Dr Omar Haddad", "WMG")
    return d


def register(client, conn, form, verify=True):
    res = client.post("/register", data=form)
    if verify:
        code = code_from_email(conn, form["email"])
        if code:
            res = client.post("/register/verify", data={"code": code})
    return res


def guest_book(client, conn, identity, resource_id, start="10:00", verify=True):
    form = {"date": THURSDAY.isoformat(), "start": start, "duration": "60", "attendees": "1",
            "resource_id": resource_id, "reason": "Individual study", "privacy": "1",
            "guest_role": identity["role"], "guest_id": identity["institutional_id"],
            "email": identity["email"]}
    res = client.post("/book", data=form)
    if verify and res.headers.get("Location", "").endswith("/book/verify"):
        res = client.post("/book/verify", data={"code": code_from_email(conn, form["email"])})
    return res


# ------------------------------------------------------------ registration
def test_valid_student_registration(client, conn, data, directory):
    res = register(client, conn, STUDENT)
    assert res.status_code == 302
    user = UserRepository(conn).get_by_email("nia@uni.ac.uk")
    assert user["role"] == "student" and user["student_number"] == "0045678"
    assert user["full_name"] == "Nia Okafor"            # from the directory, not the form
    assert user["course"] == "MSc Applied AI" and user["identity_verified_at"]
    assert user["password_hash"].startswith("$argon2id$")
    assert not user["is_guest"]


def test_valid_staff_registration(client, conn, data, directory):
    register(client, conn, STAFF)
    user = UserRepository(conn).get_by_email("omar@uni.ac.uk")
    assert user["role"] == "staff" and user["staff_id"] == "S100200"
    assert user["department"] == "WMG" and user["student_number"] is None


@pytest.mark.parametrize("change", [
    {"institutional_id": "0000001"},                  # no such student
    {"email": "someone.else@uni.ac.uk"},              # real ID, wrong email
    {"role": "staff"},                                # a student number used as staff
    {"institutional_id": "0099999"},                  # another student's ID with my email
])
def test_mismatched_identities_get_no_code_and_no_account(client, conn, data, directory,
                                                          change):
    res = register(client, conn, {**STUDENT, **change}, verify=False)
    assert res.status_code == 302 and res.headers["Location"].endswith("/register/verify")
    assert code_from_email(conn, STUDENT["email"]) is None
    assert code_from_email(conn, change.get("email", STUDENT["email"])) is None
    assert UserRepository(conn).get_by_identity("student", "0045678") is None


def test_responses_do_not_reveal_who_is_in_the_directory(app, conn, data, directory):
    real, fake = app.test_client(), app.test_client()
    a = real.post("/register", data=STUDENT, follow_redirects=True)
    b = fake.post("/register", data={**STUDENT, "institutional_id": "0000001"},
                  follow_redirects=True)
    def page(res):          # per-session tokens differ; everything else must not
        return re.sub(r'value="[^"]*"', "", res.get_data(as_text=True))
    assert a.status_code == b.status_code
    assert page(a) == page(b)


def test_role_cannot_be_chosen_as_admin(client, conn, data, directory):
    res = register(client, conn, {**STUDENT, "role": "admin"}, verify=False)
    assert res.status_code == 400
    assert UserRepository(conn).count_admins(admin_emails()) == 1       # still only Ada
    assert conn.execute("SELECT COUNT(*) FROM users WHERE role NOT IN ('student', 'staff')"
                        ).fetchone()[0] == 0


def test_posted_name_and_role_fields_are_ignored(client, conn, data, directory):
    register(client, conn, {**STUDENT, "full_name": "Mallory", "user_role": "admin"})
    user = UserRepository(conn).get_by_email("nia@uni.ac.uk")
    assert user["full_name"] == "Nia Okafor" and user["role"] == "student"


def test_duplicate_registration_gets_a_notice_not_a_code(client, app, conn, data, directory):
    register(client, conn, STUDENT)
    again = app.test_client()
    again.post("/register", data=STUDENT)
    assert code_from_email(conn, "nia@uni.ac.uk") is None
    assert "already have an account" in latest_email(conn, "nia@uni.ac.uk")["body"]


def test_codes_expire_and_work_once(app, conn, data, directory, clock):
    client = app.test_client()
    client.post("/register", data=STUDENT)
    code = code_from_email(conn, "nia@uni.ac.uk")
    clock.advance(minutes=16)
    assert client.post("/register/verify", data={"code": code}).status_code == 400
    clock.advance(minutes=-16)
    client.post("/register", data=STUDENT)                        # a fresh code
    code = code_from_email(conn, "nia@uni.ac.uk")
    assert client.post("/register/verify", data={"code": code}).status_code == 302
    other = app.test_client()
    with other.session_transaction() as s:
        s["pending_registration"] = {"email": "nia@uni.ac.uk", "nonce": "x"}
    assert other.post("/register/verify", data={"code": code}).status_code == 400


def test_code_only_works_in_the_browser_that_asked(app, conn, data, directory):
    app.test_client().post("/register", data=STUDENT)
    code = code_from_email(conn, "nia@uni.ac.uk")
    attacker = app.test_client()
    with attacker.session_transaction() as s:
        s["pending_registration"] = {"email": "nia@uni.ac.uk", "nonce": "guessed"}
    assert attacker.post("/register/verify", data={"code": code}).status_code == 400
    assert UserRepository(conn).get_by_email("nia@uni.ac.uk") is None


def test_service_refuses_a_directory_mismatch_even_with_a_valid_code(conn, clock, data,
                                                                    directory):
    """Defence in depth: the pair is checked again when the account is created."""
    accounts = AccountService(conn, clock)
    accounts.start_registration("student", "0045678", "nia@uni.ac.uk", hash_password(STRONG),
                                "nonce-1234567890")
    DirectoryRepository(conn).conn.execute(
        "UPDATE institutional_students SET email = 'nia.new@uni.ac.uk'"
        " WHERE student_number = '0045678'")
    with pytest.raises(ValidationError) as err:
        accounts.complete_registration("nia@uni.ac.uk", code_from_email(conn, "nia@uni.ac.uk"),
                                       "nonce-1234567890")
    assert err.value.code == codes.IDENTITY_VERIFICATION_FAILED


def test_too_many_codes_from_one_client(conn, clock, data, directory):
    accounts = AccountService(conn, clock)
    sent = 0
    for i in range(30):
        DirectoryRepository(conn).add("student", f"07{i:05d}", f"p{i}@uni.ac.uk", f"P {i}", "")
        if accounts.start_registration("student", f"07{i:05d}", f"p{i}@uni.ac.uk", "h",
                                       "n" * 16, ip_address="10.0.0.9"):
            sent += 1
    assert sent == AccountService.MAX_CODES_PER_IP


# ------------------------------------------------------------- guest booking
def test_guest_booking_is_verified_against_the_directory(client, conn, data, directory):
    res = guest_book(client, conn, STUDENT, data["room"])
    assert res.status_code == 302 and "/booking/" in res.headers["Location"]
    booking = BookingRepository(conn).search()[0][0]
    assert booking["is_guest"] and booking["student_number"] == "0045678"
    assert (booking["booked_as_guest"], booking["full_name"], booking["email"]) == \
        (1, "Nia Okafor", "nia@uni.ac.uk")
    assert booking["booker_role"] == "student"
    assert booking["idempotency_key"]


def test_guest_with_a_mismatched_pair_gets_nothing(client, conn, data, directory):
    guest_book(client, conn, {**STUDENT, "email": "fake@uni.ac.uk"}, data["room"])
    guest_book(client, conn, {**STUDENT, "role": "staff"}, data["room"])
    assert BookingRepository(conn).search()[1] == 0
    assert code_from_email(conn, "fake@uni.ac.uk") is None


def test_registered_people_must_log_in_instead_of_booking_as_a_guest(app, client, conn, data,
                                                                     directory):
    register(app.test_client(), conn, STUDENT)
    guest_book(client, conn, STUDENT, data["room"])
    assert BookingRepository(conn).search()[1] == 0
    assert "log in" in latest_email(conn, "nia@uni.ac.uk")["body"].lower()


def test_restricted_identity_cannot_book_as_a_guest(client, conn, data, directory):
    directory.set_restricted("student", "0045678", True)
    res = guest_book(client, conn, STUDENT, data["room"])
    assert BookingRepository(conn).search()[1] == 0
    assert res.status_code == 302


def test_guest_booking_cannot_be_replayed(client, conn, data, directory):
    client.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00",
                               "duration": "60", "attendees": "1", "resource_id": data["room"],
                               "reason": "Individual study", "privacy": "1",
                               "guest_role": "student", "guest_id": "0045678",
                               "email": "nia@uni.ac.uk"})
    code = code_from_email(conn, "nia@uni.ac.uk")
    client.post("/book/verify", data={"code": code})
    with client.session_transaction() as s:
        s["pending_guest"] = {"email": "nia@uni.ac.uk", "nonce": "x"}
    client.post("/book/verify", data={"code": code})
    assert BookingRepository(conn).search()[1] == 1


# ------------------------------------------------------------------ linking
def test_registration_links_earlier_guest_bookings(app, conn, data, directory):
    guest = app.test_client()
    guest_book(guest, conn, STUDENT, data["room"], start="10:00")
    guest_book(app.test_client(), conn, STUDENT, data["room2"], start="12:00")
    guest_id = UserRepository(conn).get_by_identity("student", "0045678")["user_id"]
    client = app.test_client()
    register(client, conn, STUDENT)
    user = UserRepository(conn).get_by_identity("student", "0045678")
    assert user["user_id"] == guest_id and not user["is_guest"]
    mine = BookingRepository(conn).for_user(user["user_id"])
    assert len(mine) == 2
    assert all(b["booked_as_guest"] for b in mine)                     # history kept
    linked = [r for r in AuditRepository(conn).recent(20) if r["action"] == "registered"]
    assert '"linked_bookings": 2' in linked[0]["metadata"]
    assert "Study Room 1" in client.get("/account/").get_data(as_text=True)


def test_other_peoples_guest_bookings_are_not_linked(app, conn, data, directory):
    zed = {**STUDENT, "institutional_id": "0099999", "email": "zed@uni.ac.uk"}
    guest_book(app.test_client(), conn, zed, data["room"])
    register(app.test_client(), conn, STUDENT)
    nia = UserRepository(conn).get_by_identity("student", "0045678")
    assert BookingRepository(conn).for_user(nia["user_id"]) == []
    zed_row = UserRepository(conn).get_by_identity("student", "0099999")
    assert zed_row["is_guest"] and len(BookingRepository(conn).for_user(zed_row["user_id"])) == 1


def test_concurrent_registrations_link_once(db_path, conn, clock, data, directory):
    accounts = AccountService(conn, clock)
    accounts.start_registration("student", "0045678", "nia@uni.ac.uk", hash_password(STRONG),
                                "nonce-1234567890")
    code = code_from_email(conn, "nia@uni.ac.uk")
    results = []

    def complete():
        c = connect(db_path)
        try:
            AccountService(c, clock).complete_registration("nia@uni.ac.uk", code,
                                                           "nonce-1234567890")
            results.append("ok")
        except ValidationError:
            results.append("refused")
        finally:
            c.close()
    threads = [threading.Thread(target=complete) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("ok") == 1
    assert conn.execute("SELECT COUNT(*) FROM users WHERE student_number = '0045678'"
                        ).fetchone()[0] == 1


def test_legacy_accounts_are_linked_only_on_an_exact_match(conn, clock, data):
    directory = DirectoryRepository(conn)
    directory.add("student", "1111111", "alice@uni.ac.uk", "Alice Student", "MSc AI")
    directory.add("student", "2222222", "not.bob@uni.ac.uk", "Bob", "BSc CS")
    linked = AccountService(conn, clock).link_legacy_accounts()
    assert linked == 1
    users = UserRepository(conn)
    assert users.get(data["alice"])["student_number"] == "1111111"
    assert users.get(data["bob"])["student_number"] is None


# ----------------------------------------------------------------- passwords
def test_argon2_hashes_are_salted_and_verify():
    a, b = hash_password(STRONG), hash_password(STRONG)
    assert a != b and a.startswith("$argon2id$")
    assert verify_password(a, STRONG) == (True, False)
    assert verify_password(a, STRONG + "x")[0] is False
    assert verify_password("", STRONG) == (False, False)
    assert verify_password("not-a-hash", STRONG) == (False, False)


def test_long_passphrases_are_not_truncated():
    phrase = "correct horse battery staple " * 8        # 232 characters
    stored = hash_password(phrase)
    assert verify_password(stored, phrase)[0]
    assert not verify_password(stored, phrase[:72])[0]   # bcrypt would accept this


def test_old_hashes_still_work_and_are_upgraded_on_login(client, conn, data):
    users = UserRepository(conn)
    users.rehash_password(data["alice"], generate_password_hash(STRONG, "pbkdf2:sha256:1000"))
    res = client.post("/login", data={"email": "alice@uni.ac.uk", "password": STRONG})
    assert res.status_code == 302
    assert users.get(data["alice"])["password_hash"].startswith("$argon2id$")


def test_clock_uses_the_institution_time_zone_not_the_server():
    from datetime import datetime

    from booking_system.timeutil import make_clock
    summer = make_clock("Europe/London", lambda: datetime(2026, 7, 1, 9, 0, tzinfo=UTC))
    winter = make_clock("Europe/London", lambda: datetime(2026, 1, 5, 9, 0, tzinfo=UTC))
    assert summer() == datetime(2026, 7, 1, 10, 0) and summer().tzinfo is None
    assert winter() == datetime(2026, 1, 5, 9, 0)
    assert NOW.tzinfo is None


# ------------------------------------------- identities stay what the record says
def _linked_student(client, conn):
    register(client, conn, STUDENT)
    return UserRepository(conn).get_by_email("nia@uni.ac.uk")


def test_admin_cannot_change_the_role_of_a_linked_account(app, login, conn, data, directory):
    nia = _linked_student(app.test_client(), conn)
    client = app.test_client()
    client.post("/login", data={"email": "admin@uni.ac.uk", "password": "password123"})
    for role in ("admin", "staff"):
        client.post(f"/admin/users/{nia['user_id']}/role", data={"role": role})
        assert UserRepository(conn).get(nia["user_id"])["role"] == "student"


def test_admin_cannot_rewrite_a_linked_identity(app, conn, data, directory):
    nia = _linked_student(app.test_client(), conn)
    client = app.test_client()
    client.post("/login", data={"email": "admin@uni.ac.uk", "password": "password123"})
    client.post(f"/admin/users/{nia['user_id']}/details",
                data={"full_name": "Someone Else", "email": "else@uni.ac.uk",
                      "university_id": "1234567", "department_id": "", "course": ""})
    after = UserRepository(conn).get(nia["user_id"])
    assert (after["full_name"], after["email"], after["university_id"]) == \
        ("Nia Okafor", "nia@uni.ac.uk", "0045678")


def test_people_cannot_rename_a_linked_identity(app, conn, data, directory):
    client = app.test_client()
    nia = _linked_student(client, conn)
    client.post("/account/details", data={"full_name": "Renamed", "course": "Other"})
    assert UserRepository(conn).get(nia["user_id"])["full_name"] == "Nia Okafor"


def test_legacy_accounts_can_still_edit_their_details(client, login, conn, data):
    login("alice@uni.ac.uk")
    client.post("/account/details", data={"full_name": "Alice S", "course": "MSc AI"})
    assert UserRepository(conn).get(data["alice"])["full_name"] == "Alice S"
