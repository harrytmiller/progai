"""Regression tests for the findings of the independent security and correctness
reviews (run after the main build). Each test failed before its fix."""

import threading
import time
from datetime import date

import pytest

from booking_system.db import SCHEMA_VERSION, Status, connect, init_db
from booking_system.repositories import (
    AvailabilityRepository,
    BookingRepository,
    UserRepository,
    VerificationCodeRepository,
    WaitlistRepository,
)
from booking_system.services import BookingError
from booking_system.services.accounts import AccountService
from booking_system.services.analytics import AnalyticsService
from booking_system.services.housekeeping import Housekeeping
from booking_system.timeutil import utc_stamp
from booking_system.validation import ValidationError

from .conftest import (
    NOW,
    PASSWORD,
    STRONG,
    THURSDAY,
    TODAY,
    code_from_email,
    latest_email,
)

NEW = {"role": "student", "institutional_id": "3456789", "email": "new@uni.ac.uk",
       "password": STRONG, "confirm_password": STRONG, "privacy": "1"}
GUEST = {"guest_role": "student", "guest_id": "7654321", "email": "gina@uni.ac.uk",
         "privacy": "1"}


def guest_post(client, resource_id, start="10:00", **extra):
    return client.post("/book", data={"date": THURSDAY.isoformat(), "start": start,
                                      "duration": "60", "attendees": "1",
                                      "resource_id": resource_id, "reason": "Individual study",
                                      **GUEST, **extra})


# ------------------------------------------------------------- correctness
def test_migration_keeps_rows_in_every_table(db_path, conn, data, service, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))       # + event, notification
    conn.execute("INSERT INTO login_attempts (email, success, created_at) VALUES ('x', 0, 'y')")
    conn.execute("PRAGMA user_version = 1")
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("audit_logs", "notifications", "notification_logs", "login_attempts")}
    conn.close()
    c = connect(db_path)
    init_db(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    for table, count in counts.items():
        assert c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == count, table
    assert BookingRepository(c).get(bid) is not None
    c.close()


def booking_at(conn, data, start, end, day=TODAY, user="alice", resource="room",
               status=Status.CONFIRMED):
    return BookingRepository(conn).create(data[user], data[resource], day.isoformat(), start,
                                          end, "Individual study", status_id=status)


def test_started_or_finished_bookings_cannot_be_moved(service, conn, data, make_request):
    started = booking_at(conn, data, "08:30", "10:00")
    missed = booking_at(conn, data, "10:00", "11:00", day=date(2026, 11, 16),
                        status=Status.NO_SHOW)
    for bid in (started, missed):
        with pytest.raises(BookingError):
            service.reschedule(bid, make_request(data["room"], start="14:00", end="15:00"),
                               actor_id=data["alice"])
    assert BookingRepository(conn).get(missed)["booking_date"] == "2026-11-16"


def test_erasure_does_not_rebook_the_person_from_their_own_waitlist(conn, data, service,
                                                                    make_request, clock):
    mine = service.create(data["alice"], make_request(data["room"], start="10:00", end="11:00"))
    # a waiting-list entry for 10:30-11:30, which her own booking makes "taken" (joining
    # now refuses a time the person already has a booking at, so it is added directly)
    WaitlistRepository(conn).add(data["alice"], data["room"], "2026-11-19", "10:30", "11:30",
                                 "Individual study", 1)
    AccountService(conn, clock).anonymise(data["alice"])
    rows, _ = BookingRepository(conn).search(user_id=data["alice"], status_id=Status.CONFIRMED)
    assert rows == [] and BookingRepository(conn).get(mine)["status_id"] == Status.CANCELLED


def test_finished_cancelled_booking_cannot_be_reinstated(service, conn, data):
    bid = booking_at(conn, data, "10:00", "11:00", day=date(2026, 11, 16),
                     status=Status.CANCELLED)
    with pytest.raises(BookingError, match="can't become"):     # cancellations are final
        service.set_status(bid, Status.CONFIRMED)


def test_erasure_removes_their_emails(conn, data, service, make_request, clock):
    service.create(data["alice"], make_request(data["room"]))           # queues an email
    assert latest_email(conn, "alice@uni.ac.uk") is not None
    AccountService(conn, clock).anonymise(data["alice"])
    assert latest_email(conn, "alice@uni.ac.uk") is None


def test_overlapping_part_day_closures_are_counted_once(conn, data):
    avail = AvailabilityRepository(conn)
    avail.add_closure("2026-11-02", "a", None, "10:00", "12:00")
    avail.add_closure("2026-11-02", "b", data["room"], "11:00", "13:00")
    util = {u["resource_id"]: u for u in
            AnalyticsService(conn).report(date(2026, 11, 2), date(2026, 11, 2))["utilisation"]}
    assert util[data["room"]]["open_minutes"] == 13 * 60 - 3 * 60


def test_analytics_queries_do_not_grow_with_the_number_of_days(conn, data):
    queries = []
    conn.set_trace_callback(queries.append)
    AnalyticsService(conn).report(date(2026, 9, 1), date(2026, 11, 30))
    conn.set_trace_callback(None)
    assert len(queries) < 60


def test_checking_in_at_the_last_allowed_minute_is_not_a_no_show(conn, data, clock):
    bid = booking_at(conn, data, "08:45", "09:45")            # grace ends exactly at 09:00
    Housekeeping(conn, clock).run()
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CONFIRMED


def test_a_code_is_only_used_up_when_the_action_succeeds(conn, data, clock):
    accounts = AccountService(conn, clock)
    accounts.send_code("x@uni.ac.uk", "guest", "hi")
    code = code_from_email(conn, "x@uni.ac.uk")
    accounts.verify_code("x@uni.ac.uk", "guest", code)          # checked, not consumed
    row = accounts.verify_code("x@uni.ac.uk", "guest", code)
    accounts.consume_code(row["code_id"])
    with pytest.raises(ValidationError):
        accounts.verify_code("x@uni.ac.uk", "guest", code)


# ---------------------------------------------------------------- security
def test_codes_are_rate_limited_per_email(client, conn, data):
    for _ in range(5):
        client.post("/register", data=NEW)
    sent = conn.execute("SELECT COUNT(*) FROM notification_logs WHERE recipient_email = 'new@uni.ac.uk'"
                        ).fetchone()[0]
    assert sent == 3


def test_resend_limit_looks_the_same_for_registered_emails(client, conn, data):
    for _ in range(5):
        client.post("/register", data={**NEW, "email": "alice@uni.ac.uk"})
    sent = conn.execute("SELECT COUNT(*) FROM notification_logs WHERE recipient_email = 'alice@uni.ac.uk'"
                        ).fetchone()[0]
    assert sent == 3


def test_every_guess_counts_including_the_right_one(conn, data, clock):
    accounts = AccountService(conn, clock)
    accounts.send_code("x@uni.ac.uk", "guest", "hi")
    code = code_from_email(conn, "x@uni.ac.uk")
    for _ in range(5):
        with pytest.raises(ValidationError):
            accounts.verify_code("x@uni.ac.uk", "guest", "000000")
    with pytest.raises(ValidationError, match="Too many"):
        accounts.verify_code("x@uni.ac.uk", "guest", code)


def test_attempt_reservation_is_atomic(conn, data, clock):
    AccountService(conn, clock).send_code("x@uni.ac.uk", "guest", "hi")
    codes = VerificationCodeRepository(conn)
    row = codes.active("x@uni.ac.uk", "guest", utc_stamp(NOW))     # stored in UTC (v12)
    assert all(codes.reserve_attempt(row["code_id"]) for _ in range(5))
    assert codes.reserve_attempt(row["code_id"]) is False


def test_every_guest_booking_needs_an_emailed_code(client, conn, data):
    res = guest_post(client, data["room"])
    assert res.headers["Location"].endswith("/book/verify")      # same as a returning guest
    assert UserRepository(conn).get_by_email("gina@uni.ac.uk") is None
    res = client.post("/book/verify", data={"code": code_from_email(conn, "gina@uni.ac.uk")})
    assert "/booking/" in res.headers["Location"]
    assert UserRepository(conn).get_by_email("gina@uni.ac.uk")["is_guest"] == 1


def test_guest_booking_that_breaks_a_rule_is_refused_before_any_code(client, conn, data,
                                                                     service, make_request):
    service.create(data["bob"], make_request(data["room"]))
    res = guest_post(client, data["room"])
    assert "already booked" in client.get(res.headers["Location"]).get_data(as_text=True)
    assert latest_email(conn, "gina@uni.ac.uk") is None


def test_nobody_can_squat_someone_elses_university_id(app, conn, data):
    """Before Phase 1 a guest could take someone's ID with their own email and the
    real owner had to win it back. Now the ID and email must be one directory
    record, so the squatter gets no code, no record and no booking."""
    squatter = app.test_client()
    guest_post(squatter, data["room"], email="squatter@uni.ac.uk")     # victim's ID, own email
    assert code_from_email(conn, "squatter@uni.ac.uk") is None
    assert UserRepository(conn).get_by_email("squatter@uni.ac.uk") is None
    owner = app.test_client()
    owner.post("/register", data={**NEW, "institutional_id": GUEST["guest_id"],
                                  "email": GUEST["email"]})
    owner.post("/register/verify", data={"code": code_from_email(conn, GUEST["email"])})
    assert UserRepository(conn).get_by_identity("student", GUEST["guest_id"])["email"] == \
        GUEST["email"]


def test_lockout_holds_under_parallel_requests(app, data, monkeypatch):
    from booking_system.web import auth

    real = auth.verify_password

    def slow_check(*a, **kw):
        time.sleep(0.15)
        return real(*a, **kw)

    monkeypatch.setattr(auth, "verify_password", slow_check)
    codes = []

    def attempt():
        codes.append(app.test_client().post(
            "/login", data={"email": "alice@uni.ac.uk", "password": "wrong-password-1"}
        ).status_code)

    threads = [threading.Thread(target=attempt) for _ in range(10)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert codes.count(401) <= 5 and codes.count(429) >= 5


def test_email_links_use_the_configured_address_not_the_host_header(app):
    from booking_system.web import base_url
    app.config["BASE_URL"] = "https://bookings.uni.example"
    with app.test_request_context("/", headers={"Host": "evil.example"}):
        assert base_url() == "https://bookings.uni.example"


def test_unknown_email_still_runs_a_password_check(client, data, monkeypatch):
    from booking_system.web import auth
    calls = []
    real = auth.verify_password
    monkeypatch.setattr(auth, "verify_password",
                        lambda *a, **kw: calls.append(1) or real(*a, **kw))
    client.post("/login", data={"email": "nobody@uni.ac.uk", "password": "whatever-123"})
    assert calls


def test_logging_out_ends_every_session(app, data):
    laptop, phone = app.test_client(), app.test_client()
    for c in (laptop, phone):
        c.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD})
    phone.post("/logout")
    assert laptop.get("/account/").status_code == 302


def test_setting_up_mfa_needs_the_password(client, login, conn, data):
    login("alice@uni.ac.uk")
    client.post("/account/mfa/start", data={"password": "wrong"})
    assert UserRepository(conn).get(data["alice"])["mfa_secret"] is None
    client.post("/account/mfa/start", data={"password": PASSWORD})
    assert UserRepository(conn).get(data["alice"])["mfa_secret"]


def test_pending_registration_keeps_the_password_hash_out_of_the_cookie(client, data):
    client.post("/register", data=NEW)
    with client.session_transaction() as session:
        assert "password_hash" not in str(dict(session))


# ------------------------------------------------- advisor follow-up findings
def test_a_code_only_completes_the_registration_started_in_the_same_browser(app, conn, data):
    victim, attacker = app.test_client(), app.test_client()
    victim.post("/register", data=NEW)
    attacker.post("/register", data={**NEW, "password": "Attacker-pass-2027",
                                     "confirm_password": "Attacker-pass-2027"})
    # The newest code belongs to the attacker's request; it must not finish the
    # victim's registration with the attacker's details, or vice versa.
    victim.post("/register/verify", data={"code": code_from_email(conn, "new@uni.ac.uk")})
    user = UserRepository(conn).get_by_email("new@uni.ac.uk")
    from booking_system.passwords import verify_password
    assert user is None or not verify_password(user["password_hash"], "Attacker-pass-2027")[0]


def test_a_guest_code_only_confirms_the_booking_made_in_the_same_browser(app, conn, data):
    first, second = app.test_client(), app.test_client()
    guest_post(first, data["room"], start="10:00")
    guest_post(second, data["room"], start="14:00")
    first.post("/book/verify", data={"code": code_from_email(conn, GUEST["email"])})
    rows, _ = BookingRepository(conn).search()
    assert all(r["start_time"] != "14:00" for r in rows)


def test_the_two_step_code_is_rate_limited_too(app, conn, data, clock):
    from booking_system.security import new_totp_secret
    UserRepository(conn).set_mfa(data["alice"], new_totp_secret(), True)
    c = app.test_client()
    c.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD})
    for _ in range(4):
        c.post("/login/mfa", data={"code": "000000"})
    res = c.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD})
    res = c.post("/login/mfa", data={"code": "000000"}) if res.status_code == 302 else res
    assert res.status_code == 429
