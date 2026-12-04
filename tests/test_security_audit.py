"""Security audit tests that walk EVERY route the application has, so a new
route can't be added without CSRF protection or the right access check.

* every POST route refuses a request without the CSRF token (400), for
  visitors, students, staff and admins alike;
* every admin route refuses students and staff (403) and sends visitors to
  log in; every staff route refuses students; every account route needs a login;
* a refused request changes nothing in the database.
"""

import re

import pytest

from booking_system import create_app
from booking_system.db import Status
from booking_system.permissions import admin_emails
from booking_system.repositories import UserRepository
from booking_system.services import BookingRequest

from .conftest import PASSWORD, THURSDAY, BrowserLikeClient

# Values for the URL parameters, so every rule can be turned into a real URL
PARAMS = {"booking_id": 1, "resource_id": 1, "user_id": 1, "appeal_id": 1, "closure_id": 1,
          "series_id": 1, "slot_id": 1, "extension_id": 1, "attendee_id": 1,
          "kind": "student", "key": "1111111", "dataset": "utilisation",
          "token": "x" * 22}
PUBLIC_POST = {"auth.login", "auth.login_mfa", "auth.register", "auth.register_verify",
               "public.confirm_booking", "public.guest_verify", "public.manage_booking",
               "public.cancel_guest_booking", "public.guest_check_in"}


def _url(rule):
    url = rule.rule
    for name in rule.arguments:
        url = re.sub(rf"<(?:\w+:)?{name}>", str(PARAMS[name]), url)
    return url


def _rules(app, method):
    return [r for r in app.url_map.iter_rules()
            if method in r.methods and r.endpoint != "static"]


@pytest.fixture
def secure_app(db_path, conn, data, clock):
    """The application as deployed: CSRF on (the shared fixture switches it off)."""
    app = create_app({"DATABASE": db_path, "TESTING": True, "CSRF_ENABLED": True,
                      "RATE_LIMIT_REQUESTS": 0,
                      "CLOCK": clock, "SECRET_KEY": "test", "HOUSEKEEPING_ON_REQUEST": False,
                      "DELIVER_EMAIL_AFTER_REQUEST": False,
                      "TEST_CONN": conn})
    app.test_client_class = BrowserLikeClient
    return app


def _logged_in(app, email):
    client = app.test_client()
    page = client.get("/login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    res = client.post("/login", data={"email": email, "password": PASSWORD,
                                      "csrf_token": token})
    assert res.status_code == 302, email
    return client


def _snapshot(conn):
    return {t: conn.execute(f"SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM {t}").fetchone()[:]
            for t in ("bookings", "users", "resources", "audit_logs", "closures",
                      "resource_slots", "loan_extensions", "no_show_appeals", "settings")}


@pytest.mark.parametrize("who", [None, "alice@uni.ac.uk", "staff@uni.ac.uk", "admin@uni.ac.uk"])
def test_every_post_route_needs_the_csrf_token(secure_app, conn, who):
    client = _logged_in(secure_app, who) if who else secure_app.test_client()
    before = _snapshot(conn)
    checked = 0
    for rule in _rules(secure_app, "POST"):
        res = client.post(_url(rule), data={"form_token": "f" * 22})
        assert res.status_code == 400, (who, rule.rule, res.status_code)
        checked += 1
    assert checked >= 50
    assert _snapshot(conn) == before


def _probe(client, rule):
    return client.get(_url(rule)).status_code


def test_visitors_are_sent_to_log_in_for_private_pages(client):
    app = client.application
    for rule in _rules(app, "GET"):
        if rule.rule.startswith(("/admin", "/staff", "/account")):
            res = client.get(_url(rule))
            assert res.status_code == 302 and "/login" in res.headers["Location"], rule.rule


@pytest.mark.parametrize("email,prefixes", [
    ("alice@uni.ac.uk", ("/admin", "/staff")),
    ("staff@uni.ac.uk", ("/admin",)),
])
def test_students_and_staff_cannot_open_pages_above_their_role(client, login, email,
                                                                prefixes):
    login(email)
    app = client.application
    for method in ("GET", "POST"):
        for rule in _rules(app, method):
            if rule.rule.startswith(prefixes):
                res = client.open(_url(rule), method=method)
                assert res.status_code == 403, (email, method, rule.rule, res.status_code)


def test_refused_admin_posts_change_nothing(client, login, conn, service, data):
    bid = service.create(data["bob"], BookingRequest(data["room"], THURSDAY, "10:00",
                                                     "11:00", "Individual study"))
    before = _snapshot(conn)
    login("alice@uni.ac.uk")
    for rule in _rules(client.application, "POST"):
        if rule.rule.startswith("/admin"):
            client.post(_url(rule).replace("/1/", f"/{bid}/"),
                        data={"decision": "approve", "role": "admin", "until": "2027-01-01",
                              "reason": "x" * 20, "active": "1", "name": "Hacked"})
    assert _snapshot(conn) == before
    assert service.bookings.get(bid)["status_id"] == Status.CONFIRMED


def test_public_pages_never_error(client, data):
    for rule in _rules(client.application, "GET"):
        if not rule.rule.startswith(("/admin", "/staff", "/account")):
            assert _probe(client, rule) in (200, 302, 404), rule.rule


@pytest.mark.parametrize("target", [
    "//evil.example/", "/\\evil.example", "https://evil.example", "/\t/evil.example",
    "/\n/evil.example", "/ /evil.example", "javascript:alert(1)", "/%09/evil.example",
])
def test_login_never_redirects_off_site(client, data, target):
    res = client.post(f"/login?next={target}", data={"email": "alice@uni.ac.uk",
                                                      "password": PASSWORD})
    location = res.headers.get("Location", "")
    assert res.status_code == 302
    assert location.startswith("/") and not location.startswith("//"), location
    assert "evil" not in location, location            # the default page instead


@pytest.mark.parametrize("back", ["//evil.example/admin/", "https://evil.example/admin/",
                                  "/admin/\t/evil", "/admin//evil.example", "/admin/\\evil",
                                  "/account/", "/admin/requests\n"])
def test_admin_actions_never_redirect_off_site(client, login, data, back):
    login("admin@uni.ac.uk")
    res = client.post("/admin/appeals/999/decide", data={"decision": "reject",
                                                          "notes": "n", "back": back})
    assert res.headers["Location"].startswith("/admin/appeals"), res.headers["Location"]


def test_a_spoofed_host_header_never_reaches_links_or_redirects(client, login, service,
                                                               data):
    """Links people copy and redirects use the site's own address (APP_BASE_URL)
    or a path on it - never the Host header a client sends."""
    evil = "http://evil.example"
    assert "evil.example" not in client.get("/", base_url=evil).get_data(as_text=True)
    bid = service.create(data["alice"], BookingRequest(data["room"], THURSDAY, "10:00",
                                                       "11:00", "Individual study"))
    login("alice@uni.ac.uk")
    res = client.post(f"/account/bookings/{bid}/change", base_url=evil,
                      data={"date": "not-a-date", "start": "10:00", "duration": "60"})
    assert res.status_code == 302 and "evil.example" not in res.headers["Location"]
    login("admin@uni.ac.uk")
    for referrer in ("https://evil.example/admin/users", "http://localhost/admin//evil"):
        res = client.post(f"/admin/bookings/{bid}/cancel", data={"reason": "test"},
                          headers={"Referer": referrer})
        assert res.headers["Location"].startswith("/admin/bookings"), referrer


# ------------------------------------------------- injection: text people type
XSS = '<script>alert("x")</script><img src=x onerror=alert(1)>'


def test_text_people_type_is_never_rendered_as_markup(client, login, service, conn, clock,
                                                      data):
    """Names, event titles, request notes, extension reasons and appeal text go
    through every page and email that shows them, escaped."""

    from booking_system.repositories import (
        DirectoryRepository,
        ResourceRepository,
        UserRepository,
    )
    from booking_system.services.appeals import AppealService
    conn.execute("UPDATE resources SET name = ? WHERE resource_id = ?",
                 (f"Room {XSS}", data["room"]))
    cam = ResourceRepository(conn).create(f"Cam {XSS}", data["types"]["Camera"], device_number=1)
    DirectoryRepository(conn).add("student", "0000777", "x@uni.ac.uk", f"Eve {XSS}", XSS)
    eve = UserRepository(conn).create("0000777", f"Eve {XSS}", "x@uni.ac.uk", "",
                                      student_number="0000777", verified_at="x")
    service.create(eve, BookingRequest(data["room"], THURSDAY, "10:00", "12:00",
                                       "Individual study"))
    service.create(eve, BookingRequest(data["room2"], THURSDAY, "13:00", "14:00",
                                       "Individual study"), request_note=f"Need it {XSS}")
    loan = service.create(eve, BookingRequest(cam, THURSDAY, "10:00", "12:00", "Other"))
    service.request_extension(loan, eve, "open_ended", f"Because {XSS}",
                              end_condition=f"when {XSS}")
    event = service.create(data["staff"], BookingRequest(
        data["lab"], THURSDAY, "14:00", "15:00", "Teaching or workshop",
        booking_type="staff_event", event_capacity=5, event_title=f"Talk {XSS}",
        event_description=XSS), role="staff")
    DirectoryRepository(conn).set_restricted("student", "0000777", True, by="admin")
    AppealService(conn, clock).submit(eve, f"Please {XSS} review")
    login("admin@uni.ac.uk")
    pages = ["/admin/requests", "/admin/bookings", "/admin/appeals", "/admin/loans",
             "/admin/records", "/admin/records/student/0000777", "/admin/resources",
             f"/admin/bookings/{loan}", f"/admin/users/{eve}", "/admin/analytics",
             "/admin/outbox", "/admin/activity", "/events", f"/book?date={THURSDAY}"]
    for url in pages:
        html = client.get(url).get_data(as_text=True)
        assert "<script>alert" not in html and "<img src=x" not in html, url
    for (html_body,) in conn.execute("SELECT html_body FROM notification_logs"):
        assert "<script>alert" not in (html_body or ""), "email html"
    client.post("/logout")
    ics = client.get(f"/events/{event}/calendar.ics")
    assert ics.status_code in (200, 302, 404)


@pytest.mark.parametrize("value", ["=1+1", "+cmd|' /C calc'!A0", "-2+3", "@SUM(1)",
                                   "\t=1", "\r=1"])
def test_exports_cannot_carry_spreadsheet_formulas(client, login, service, conn, data, value):
    conn.execute("UPDATE users SET full_name = ? WHERE user_id = ?", (value, data["alice"]))
    service.create(data["alice"], BookingRequest(data["room"], THURSDAY, "10:00", "11:00",
                                                 "Individual study"))
    login("admin@uni.ac.uk")
    import csv
    import io
    body = client.get("/admin/bookings/export.csv").get_data(as_text=True)
    rows = list(csv.reader(io.StringIO(body, newline="")))
    assert len(rows) == 2
    for cell in rows[1]:
        assert not cell.startswith(("=", "+", "-", "@", "\t", "\r")), cell


HOSTILE = ["' OR 1=1--", '"><svg onload=alert(1)>', "../../etc/passwd", "%00", "-1",
           "99999999999999999999", "2026-02-30", "１２", "x" * 3000, "NaN", "[]", "{}"]
LIST_ARGS = ("q", "status", "category", "type_id", "resource_id", "department_id", "role",
             "mode", "from", "to", "date", "start", "duration", "attendees", "page", "sort",
             "kind", "extra", "registered", "restricted", "as", "return_date", "return_time",
             "request_extra", "accessible", "status_id")


@pytest.mark.parametrize("who", [None, "alice@uni.ac.uk", "staff@uni.ac.uk", "admin@uni.ac.uk"])
def test_hostile_input_never_causes_a_server_error(client, login, data, who):
    if who:
        login(who)
    app = client.application
    for rule in _rules(app, "GET"):
        url = _url(rule)
        for value in HOSTILE:
            query = "&".join(f"{k}={value}" for k in LIST_ARGS)
            res = client.get(f"{url}?{query}")
            assert res.status_code < 500, (who, url, value, res.status_code)
        if rule.arguments:          # hostile values in the path itself
            for value in ("0", "-1", "abc", "' OR 1=1--", "99999999999"):
                path = url
                for name in rule.arguments:
                    path = path.replace(f"/{PARAMS[name]}", f"/{value}", 1)
                assert client.get(path).status_code < 500, (who, path)
    for rule in _rules(app, "POST"):
        for value in HOSTILE[:6]:
            form = {k: value for k in ("date", "start", "duration", "resource_id", "reason",
                                       "attendees", "email", "guest_id", "guest_role", "code",
                                       "until_date", "until_time", "kind", "event_capacity",
                                       "days", "end", "length", "mode", "decision", "notes")}
            res = client.post(_url(rule), data=form)
            assert res.status_code < 500, (who, rule.rule, value, res.status_code)


# ------------------------------------------------------- hardening regressions
def test_the_last_admin_can_never_be_removed(conn, clock, data):
    from booking_system.services.accounts import AccountService
    from booking_system.services.booking import BookingError
    with pytest.raises(BookingError, match="only admin"):
        AccountService(conn, clock).delete_or_anonymise(data["admin"], data["admin"])
    with pytest.raises(BookingError, match="only admin"):
        AccountService(conn, clock).anonymise(data["admin"], data["admin"])
    assert UserRepository(conn).count_admins(admin_emails()) == 1


def test_a_line_break_in_a_title_never_reaches_an_email_header(conn, data, service):
    from booking_system.services.notifications import Notifier
    Notifier(conn).notify(data["alice"], "Talk\r\nBcc: someone@evil.example", "Body",
                          kind="general")
    subject = conn.execute("SELECT subject FROM notification_logs ORDER BY log_id DESC"
                           " LIMIT 1").fetchone()[0]
    assert "\n" not in subject and "\r" not in subject and subject.startswith("Talk Bcc")


def test_numbers_beyond_the_database_range_are_refused():
    from booking_system.validation import ValidationError, parse_int
    for value in ("9223372036854775808", "-9223372036854775809", "1" * 40):
        with pytest.raises(ValidationError):
            parse_int(value, "Number")
    assert parse_int("9223372036854775807", "Number") == 2 ** 63 - 1


def test_a_generated_secret_key_is_private(tmp_path, monkeypatch):
    import os
    import stat

    from booking_system import _secret_key
    monkeypatch.delenv("SECRET_KEY", raising=False)
    path = tmp_path / "instance" / "secret_key"
    key = _secret_key(path)
    assert len(key) == 64 and _secret_key(path) == key          # kept across restarts
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        return
    import win32security
    descriptor = win32security.GetNamedSecurityInfo(
        str(path), win32security.SE_FILE_OBJECT,
        win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION)
    acl = descriptor.GetSecurityDescriptorDacl()
    assert descriptor.GetSecurityDescriptorControl()[0] & win32security.SE_DACL_PROTECTED
    assert acl.GetAceCount() == 1
    assert acl.GetAce(0)[2] == descriptor.GetSecurityDescriptorOwner()
