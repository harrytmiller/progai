"""Authentication: login link, lockout, sessions, email verification, guests and MFA."""

import base64

import pytest

from booking_system.repositories import (
    BookingRepository,
    SettingsRepository,
    UserRepository,
)
from booking_system.security import matching_totp_step, totp
from booking_system.timeutil import local_to_utc

from .conftest import (
    PASSWORD,
    STRONG,
    THURSDAY,
    code_from_email,
    latest_email,
    login_code,
)


def verify_totp(secret, code, for_time=None):
    return matching_totp_step(secret, code, for_time) is not None

NEW = {"role": "student", "institutional_id": "3456789", "email": "new@uni.ac.uk",
       "password": STRONG, "confirm_password": STRONG, "privacy": "1"}


def bad_login(client, email="alice@uni.ac.uk"):
    return client.post("/login", data={"email": email, "password": "wrong-password-1"})


# ------------------------------------------------------------- login link
def test_logged_out_menu_has_a_login_link(client):
    html = client.get("/").get_data(as_text=True)
    assert 'href="/login"' in html and "Log in" in html


def test_login_link_stays_when_registration_is_closed(client, conn):
    SettingsRepository(conn).set("registration_enabled", False)
    html = client.get("/book").get_data(as_text=True)
    assert 'href="/login"' in html and 'href="/register"' not in html


# ---------------------------------------------------------------- lockout
def test_account_locks_after_repeated_failures(client, data, clock):
    for _ in range(5):
        assert bad_login(client).status_code == 401
    res = client.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD})
    assert res.status_code == 429
    assert "Too many attempts" in res.get_data(as_text=True)
    clock.advance(minutes=16)
    assert client.post("/login", data={"email": "alice@uni.ac.uk",
                                       "password": PASSWORD}).status_code == 302


def test_lockout_message_is_the_same_for_unknown_emails(client, data):
    for _ in range(5):
        bad_login(client, "nobody@uni.ac.uk")
    res = bad_login(client, "nobody@uni.ac.uk")
    assert res.status_code == 429 and "Too many attempts" in res.get_data(as_text=True)


def test_success_resets_the_failure_count(client, data):
    for _ in range(4):
        bad_login(client)
    client.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD})
    client.post("/logout")
    for _ in range(4):
        bad_login(client)
    assert client.post("/login", data={"email": "alice@uni.ac.uk",
                                       "password": PASSWORD}).status_code == 302


def test_many_failures_from_one_address_are_throttled(client, data):
    for i in range(20):
        bad_login(client, f"user{i}@uni.ac.uk")
    assert bad_login(client, "someone-else@uni.ac.uk").status_code == 429


# --------------------------------------------------------------- sessions
def test_changing_password_logs_out_other_sessions(app, data):
    first, second = app.test_client(), app.test_client()
    for c in (first, second):
        c.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD})
    first.post("/account/password", data={"current": PASSWORD, "new": STRONG, "confirm": STRONG})
    assert first.get("/account/").status_code == 200        # the one that changed it stays in
    assert second.get("/account/").status_code == 302       # everyone else is logged out


def test_weak_new_password_is_refused(client, login, data):
    login("alice@uni.ac.uk")
    res = client.post("/account/password", data={"current": PASSWORD, "new": "password1234",
                                                 "confirm": "password1234"},
                      follow_redirects=True)
    assert "too common" in res.get_data(as_text=True)


# ------------------------------------------------- registration via email code
def test_registration_needs_the_emailed_code(client, conn, data):
    res = client.post("/register", data=NEW)
    assert res.status_code == 302 and res.headers["Location"].endswith("/register/verify")
    assert UserRepository(conn).get_by_email("new@uni.ac.uk") is None   # not yet
    code = code_from_email(conn, "new@uni.ac.uk")
    res = client.post("/register/verify", data={"code": code})
    assert res.status_code == 302 and res.headers["Location"].endswith("/book")
    user = UserRepository(conn).get_by_email("new@uni.ac.uk")
    assert user["role"] == "student" and not user["is_guest"]
    assert client.get("/account/").status_code == 200


def test_wrong_codes_are_limited(client, conn, data):
    client.post("/register", data=NEW)
    for _ in range(5):
        client.post("/register/verify", data={"code": "000000"})
    code = code_from_email(conn, "new@uni.ac.uk")
    res = client.post("/register/verify", data={"code": code}, follow_redirects=True)
    assert "Request a new code" in res.get_data(as_text=True)
    assert UserRepository(conn).get_by_email("new@uni.ac.uk") is None


def test_registering_an_existing_email_reveals_nothing(client, conn, data):
    res = client.post("/register", data={**NEW, "email": "alice@uni.ac.uk",
                                         "institutional_id": "1111111"})
    assert res.headers["Location"].endswith("/register/verify")        # same as a new email
    assert "already have an account" in latest_email(conn, "alice@uni.ac.uk")["body"]
    assert code_from_email(conn, "alice@uni.ac.uk") is None
    client.post("/register/verify", data={"code": "123456"})
    assert UserRepository(conn).get_by_email("alice@uni.ac.uk")["full_name"] == "Alice Student"


GUEST = {"guest_role": "student", "guest_id": "7654321", "email": "gina@uni.ac.uk",
         "privacy": "1"}


def guest_book(client, resource_id, start="10:00", verify=True, **extra):
    """Book as a guest; with verify=True also enter the emailed code."""
    form = {"date": THURSDAY.isoformat(), "start": start, "duration": "60", "attendees": "1",
            "resource_id": resource_id, "reason": "Individual study", **GUEST, **extra}
    res = client.post("/book", data=form)
    if verify and res.headers.get("Location", "").endswith("/book/verify"):
        conn = client.application.config["TEST_CONN"]
        res = client.post("/book/verify", data={"code": code_from_email(conn, form["email"])})
    return res


def test_guest_upgrade_needs_the_code_so_nobody_can_steal_a_guests_bookings(app, conn, data):
    guest_book(app.test_client(), data["room"])
    attacker = app.test_client()
    attacker.post("/register", data={**NEW, "email": GUEST["email"],
                                     "institutional_id": GUEST["guest_id"],
                                     "full_name": "Attacker"})
    attacker.post("/register/verify", data={"code": "999999"})
    guest = UserRepository(conn).get_by_email("gina@uni.ac.uk")
    assert guest["is_guest"] == 1 and guest["full_name"] == "Gina Guest"


def test_guest_who_registers_with_the_code_keeps_their_bookings(client, conn, data):
    guest_book(client, data["room"])
    client.post("/register", data={**NEW, "email": GUEST["email"],
                                   "institutional_id": GUEST["guest_id"]})
    client.post("/register/verify", data={"code": code_from_email(conn, "gina@uni.ac.uk")})
    user = UserRepository(conn).get_by_email("gina@uni.ac.uk")
    assert user["is_guest"] == 0
    assert "Study Room 1" in client.get("/account/").get_data(as_text=True)


# --------------------------------------------------------- returning guests
def test_first_guest_booking_emails_the_link_after_the_code(client, conn, data):
    res = guest_book(client, data["room"])
    assert "/booking/" in res.headers["Location"]
    email = latest_email(conn, "gina@uni.ac.uk")
    assert "/booking/" in email["body"] and "Study Room 1" in email["body"]


def test_returning_guest_must_confirm_their_email(app, conn, data):
    guest_book(app.test_client(), data["room"])
    later = app.test_client()
    res = guest_book(later, data["room"], start="14:00", verify=False, full_name="Gina Renamed")
    assert res.headers["Location"].endswith("/book/verify")
    assert BookingRepository(conn).search()[1] == 1                     # nothing booked yet
    assert UserRepository(conn).get_by_email("gina@uni.ac.uk")["full_name"] == "Gina Guest"
    res = later.post("/book/verify", data={"code": code_from_email(conn, "gina@uni.ac.uk")})
    assert "/booking/" in res.headers["Location"]
    assert BookingRepository(conn).search()[1] == 2
    # the name always comes from the university record, never from the form
    assert UserRepository(conn).get_by_email("gina@uni.ac.uk")["full_name"] == "Gina Guest"


def test_impersonating_a_guest_without_their_inbox_changes_nothing(app, conn, data):
    guest_book(app.test_client(), data["room"])
    attacker = app.test_client()
    guest_book(attacker, data["room"], start="14:00", verify=False, full_name="Attacker")
    attacker.post("/book/verify", data={"code": "000000"})
    assert BookingRepository(conn).search()[1] == 1
    assert UserRepository(conn).get_by_email("gina@uni.ac.uk")["full_name"] == "Gina Guest"


def test_guest_using_a_registered_email_gets_the_same_response(client, conn, data):
    res = guest_book(client, data["room"], verify=False, email="alice@uni.ac.uk",
                     guest_id="1111111")
    assert res.headers["Location"].endswith("/book/verify")
    page = client.get("/book/verify").get_data(as_text=True)
    assert "An account already uses" not in page
    assert "log in" in latest_email(conn, "alice@uni.ac.uk")["body"].lower()
    client.post("/book/verify", data={"code": "123456"})
    assert BookingRepository(conn).search()[1] == 0


# --------------------------------------------------------------------- MFA
RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()


@pytest.mark.parametrize("moment,expected", [(59, "287082"), (1111111109, "081804"),
                                             (1234567890, "005924")])
def test_totp_matches_rfc6238(moment, expected):
    assert totp(RFC_SECRET, for_time=moment) == expected


def test_totp_accepts_one_step_of_clock_drift():
    assert verify_totp(RFC_SECRET, totp(RFC_SECRET, for_time=1000), for_time=1029)
    assert verify_totp(RFC_SECRET, totp(RFC_SECRET, for_time=1000), for_time=965)   # step before
    assert not verify_totp(RFC_SECRET, totp(RFC_SECRET, for_time=1000), for_time=1100)  # 3 steps
    assert not verify_totp(RFC_SECRET, "abc", for_time=1000)


def enable_mfa(client, conn, user_id, clock):
    client.post("/account/mfa/start", data={"password": PASSWORD})
    secret = UserRepository(conn).get(user_id)["mfa_secret"]
    code = totp(secret, for_time=local_to_utc(clock()).timestamp())
    client.post("/account/mfa/confirm", data={"code": code})
    return secret


def test_mfa_setup_and_login(app, conn, data, clock):
    c = app.test_client()
    c.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD})
    secret = enable_mfa(c, conn, data["alice"], clock)
    assert UserRepository(conn).get(data["alice"])["mfa_enabled"] == 1
    clock.advance(seconds=30)

    fresh = app.test_client()
    res = fresh.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD})
    assert res.headers["Location"].endswith("/login/mfa")
    assert fresh.get("/account/").status_code == 302                 # not logged in yet
    fresh.post("/login/mfa", data={"code": "000000"})
    assert fresh.get("/account/").status_code == 302
    fresh.post("/login/mfa", data={"code": totp(secret, for_time=local_to_utc(clock()).timestamp())})
    assert fresh.get("/account/").status_code == 200


def test_an_authenticator_code_is_accepted_only_once(app, conn, data, clock):
    setup = app.test_client()
    form = {"email": "alice@uni.ac.uk", "password": PASSWORD}
    setup.post("/login", data=form)
    secret = enable_mfa(setup, conn, data["alice"], clock)
    clock.advance(seconds=30)
    first, second = app.test_client(), app.test_client()
    for client in (first, second):
        assert client.post("/login", data=form).location == "/login/mfa"
    code = totp(secret, for_time=local_to_utc(clock()).timestamp())
    assert first.post("/login/mfa", data={"code": code}).status_code == 302
    assert second.post("/login/mfa", data={"code": code}).status_code == 401


def test_admins_must_enrol_an_authenticator(client):
    client.enroll_admin = False
    client.post("/login", data={"email": "admin@uni.ac.uk", "password": PASSWORD})
    res = client.get("/admin/bookings")
    assert res.status_code == 302 and "/account/mfa" in res.headers["Location"]
    assert client.get("/book").status_code == 200        # normal pages still work


@pytest.mark.parametrize("email,landing", [
    ("alice@uni.ac.uk", "/book"), ("staff@uni.ac.uk", "/staff/"),
    ("admin@uni.ac.uk", "/account/mfa"),
])
def test_password_requires_email_otp_before_any_role_gets_a_session(app, conn, email, landing):
    browser = app.test_client(complete_mfa=False)
    assert browser.post("/login", data={"email": email, "password": PASSWORD}).location == "/login/mfa"
    assert browser.get("/account/").location.startswith("/login?")
    assert browser.get("/login/mfa").headers["Cache-Control"] == "no-store"
    code = login_code(conn, email, app.secret_key)
    assert latest_email(conn, email)["encrypted"] == 1
    assert browser.post("/login/mfa", data={"code": "invalid"}).status_code == 401
    cookie = browser.get_cookie(app.config["SESSION_COOKIE_NAME"])
    assert browser.post("/login/mfa", data={"code": code}).location == landing
    assert browser.get("/account/").status_code == 200
    if email == "admin@uni.ac.uk":
        assert browser.get("/admin/bookings").location == "/account/mfa"
    browser.set_cookie(cookie.key, cookie.value)
    assert browser.post("/login/mfa", data={"code": code}).status_code == 401


def test_password_stage_does_not_reset_failed_mfa_attempts(app):
    browser = app.test_client(complete_mfa=False)
    credentials = {"email": "alice@uni.ac.uk", "password": PASSWORD}
    assert browser.post("/login", data=credentials).location == "/login/mfa"
    for _ in range(4):
        assert browser.post("/login/mfa", data={"code": "invalid"}).status_code == 401
    assert browser.post("/login", data=credentials).location == "/login/mfa"
    assert browser.post("/login/mfa", data={"code": "invalid"}).status_code == 401
    assert browser.post("/login/mfa", data={"code": "invalid"}).status_code == 429


def test_enrolled_admin_uses_totp_on_later_logins(app, conn, data, clock):
    setup = app.test_client()
    credentials = {"email": "admin@uni.ac.uk", "password": PASSWORD}
    assert setup.post("/login", data=credentials).location == "/admin/bookings"
    assert setup.post("/account/mfa/disable", data={"password": PASSWORD}).status_code == 403
    previous_mail = latest_email(conn, credentials["email"])["log_id"]
    clock.advance(seconds=30)
    browser = app.test_client(complete_mfa=False)
    assert browser.post("/login", data=credentials).location == "/login/mfa"
    assert browser.get("/admin/bookings").location.startswith("/login?")
    assert latest_email(conn, credentials["email"])["log_id"] == previous_mail
    secret = UserRepository(conn).get(data["admin"])["mfa_secret"]
    code = totp(secret, for_time=local_to_utc(clock()).timestamp())
    assert browser.post("/login/mfa", data={"code": code}).location == "/admin/bookings"
    assert browser.get("/admin/bookings").status_code == 200
