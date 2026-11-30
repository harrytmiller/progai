"""Centralised validation, error handling, logging, configuration and web security."""

import logging
import re
from datetime import date

import pytest

from booking_system import create_app
from booking_system.repositories import UserRepository
from booking_system.services import BookingRequest
from booking_system.validation import (ValidationError, end_time_from, parse_bool,
                                       parse_choice, parse_optional_date, parse_optional_int,
                                       safe_csv_cell)

from .conftest import NOW, PW_HASH, THURSDAY


# ------------------------------------------------------- booking request
@pytest.mark.parametrize("start,end", [("10:00", "120:00"), ("10:00", "10:00"),
                                       ("11:00", "10:00"), ("9:00", "10:00"),
                                       ("23:00", "24:30")])
def test_booking_request_rejects_impossible_times(start, end):
    with pytest.raises(ValidationError):
        BookingRequest(1, THURSDAY, start, end, "Individual study")


def test_booking_request_accepts_a_booking_ending_at_midnight():
    assert BookingRequest(1, THURSDAY, "23:00", "24:00", "Individual study").duration_minutes == 60


def test_booking_request_rejects_unknown_reason_and_zero_people():
    with pytest.raises(ValidationError):
        BookingRequest(1, THURSDAY, "10:00", "11:00", "Party")
    with pytest.raises(ValidationError):
        BookingRequest(1, THURSDAY, "10:00", "11:00", "Individual study", attendees=0)


def test_end_time_from_refuses_to_run_past_midnight():
    assert end_time_from("23:00", 60) == "24:00"
    with pytest.raises(ValidationError):
        end_time_from("23:00", 90)
    with pytest.raises(ValidationError):
        end_time_from("10:00", 6600)


def test_optional_parsers():
    assert parse_optional_int("", "Type") is None
    assert parse_optional_int("4", "Type") == 4
    with pytest.raises(ValidationError):
        parse_optional_int("abc", "Type")
    assert parse_optional_date("", "From") is None
    assert parse_optional_date("2026-11-19", "From") == date(2026, 11, 19)
    with pytest.raises(ValidationError):
        parse_optional_date("notadate", "From")
    assert parse_choice("staff", {"student", "staff"}, "Role") == "staff"
    with pytest.raises(ValidationError):
        parse_choice("superuser", {"student", "staff"}, "Role")
    assert parse_bool("1") and parse_bool("on") and not parse_bool("") and not parse_bool(None)


@pytest.mark.parametrize("value,expected", [
    ("=HYPERLINK(\"x\")", "'=HYPERLINK(\"x\")"), ("+1", "'+1"), ("-1+2", "'-1+2"),
    ("@SUM(A1)", "'@SUM(A1)"), ("\tx", "'\tx"), ("Alice", "Alice"), (12, 12), (None, None)])
def test_csv_cells_are_neutralised(value, expected):
    assert safe_csv_cell(value) == expected


# ---------------------------------------------------- routes stay friendly
def test_staff_huge_duration_is_refused_not_a_crash(client, login, data, conn):
    UserRepository(conn).set_role(data["alice"], "staff")
    login("alice@uni.ac.uk")
    for duration in ("6600", "5400"):
        res = client.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00",
                                         "duration": duration, "resource_id": data["room"],
                                         "reason": "Individual study", "attendees": 1},
                          follow_redirects=True)
        assert res.status_code == 200
        assert "past midnight" in res.get_data(as_text=True)
    assert conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 0


def test_admin_filters_with_bad_dates_show_a_message(client, login, data):
    login("admin@uni.ac.uk")
    res = client.get("/admin/bookings?from=notadate&type_id=abc")
    assert res.status_code == 200
    assert "valid date" in res.get_data(as_text=True)


def test_closure_for_unknown_resource_is_a_message_not_a_crash(client, login, data):
    login("admin@uni.ac.uk")
    res = client.post("/admin/availability/closures",
                      data={"closure_date": "2026-12-01", "resource_id": "99999"},
                      follow_redirects=True)
    assert res.status_code == 200
    assert "Choose a resource" in res.get_data(as_text=True)


def test_unexpected_error_shows_friendly_500_and_is_logged(app, caplog):
    app.config["PROPAGATE_EXCEPTIONS"] = False

    @app.route("/boom")
    def boom():
        raise RuntimeError("kaboom")

    with caplog.at_level(logging.ERROR, logger="booking"):
        res = app.test_client().get("/boom")
    assert res.status_code == 500
    html = res.get_data(as_text=True)
    assert "Something went wrong" in html and "Traceback" not in html
    ref = re.search(r"Reference: ([0-9a-f]{8})", html).group(1)
    assert any(ref in r.getMessage() for r in caplog.records)


def test_database_integrity_error_becomes_409(app):
    app.config["PROPAGATE_EXCEPTIONS"] = False

    @app.route("/dup")
    def dup():
        from flask import g
        UserRepository(g.db).create("1111111", "Dup", "alice@uni.ac.uk", PW_HASH)

    res = app.test_client().get("/dup")
    assert res.status_code == 409
    assert "conflicts with existing data" in res.get_data(as_text=True)


def test_method_not_allowed_page(client):
    res = client.get("/logout")
    assert res.status_code == 405
    assert "<h1>405" in res.get_data(as_text=True)


def test_failed_login_is_logged(client, data, caplog):
    with caplog.at_level(logging.INFO, logger="booking"):
        client.post("/login", data={"email": "alice@uni.ac.uk", "password": "nope"})
    assert any("Failed login" in r.getMessage() for r in caplog.records)


def test_booking_is_logged(client, login, data, caplog):
    login("alice@uni.ac.uk")
    with caplog.at_level(logging.INFO, logger="booking"):
        client.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00",
                                   "duration": "60", "resource_id": data["room"],
                                   "reason": "Individual study"})
    assert any("Booking" in r.getMessage() and "created" in r.getMessage()
               for r in caplog.records)


# ---------------------------------------------------------- web security
def test_security_headers(client):
    res = client.get("/")
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    assert res.headers["X-Frame-Options"] == "DENY"
    assert res.headers["Referrer-Policy"] == "same-origin"
    csp = res.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]


PAGES_AS_ADMIN = ["/", "/book", f"/book?date={THURSDAY}&start=10:00&duration=60", "/account/",
                  "/admin/bookings", "/admin/resources", "/admin/availability", "/admin/users",
                  "/admin/settings", "/admin/bookings/new"]


def test_no_inline_javascript_anywhere(client, login, data, service, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    login("admin@uni.ac.uk")
    for path in PAGES_AS_ADMIN + [f"/admin/bookings/{bid}", f"/admin/resources/{data['room']}"]:
        html = client.get(path).get_data(as_text=True)
        assert not re.search(r"\son[a-z]+=", html), path
        assert not re.search(r"<script(?![^>]*\bsrc=)", html), path


def test_names_with_quotes_cannot_break_out_into_javascript(client, login, conn, data):
    UserRepository(conn).create("3333333", "x');alert(document.cookie);('", "evil@uni.ac.uk",
                                PW_HASH)
    login("admin@uni.ac.uk")
    html = client.get("/admin/users").get_data(as_text=True)
    assert "confirm('" not in html
    assert 'data-confirm="Delete x&#39;);alert(document.cookie);(&#39;' in html


def test_csv_export_neutralises_formulas(client, login, conn, data, service, make_request):
    uid = UserRepository(conn).create("4444444", '=HYPERLINK("http://evil.example")',
                                      "f@uni.ac.uk", PW_HASH)
    service.create(uid, make_request(data["room"]))
    login("admin@uni.ac.uk")
    csv_text = client.get("/admin/bookings/export.csv").get_data(as_text=True)
    assert "'=HYPERLINK" in csv_text and ',"=HYPERLINK' not in csv_text


# ------------------------------------------------------------- configuration
def test_secret_key_is_kept_between_restarts(db_path, tmp_path, monkeypatch, data):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    key_file = tmp_path / "secret_key"
    cfg = {"DATABASE": db_path, "SECRET_KEY_FILE": str(key_file), "CLOCK": lambda: NOW}
    first = create_app(cfg).config["SECRET_KEY"]
    second = create_app(cfg).config["SECRET_KEY"]
    assert first == second and len(first) >= 32 and key_file.exists()


def test_secret_key_from_environment_wins(db_path, monkeypatch, data, tmp_path):
    monkeypatch.setenv("SECRET_KEY", "from-env-" + "x" * 30)
    app = create_app({"DATABASE": db_path, "SECRET_KEY_FILE": str(tmp_path / "k")})
    assert app.config["SECRET_KEY"].startswith("from-env-")


def test_debug_is_off_unless_asked_for(monkeypatch):
    from booking_system import debug_enabled
    monkeypatch.delenv("FLASK_DEBUG", raising=False)
    assert debug_enabled() is False
    monkeypatch.setenv("FLASK_DEBUG", "1")
    assert debug_enabled() is True


def test_sessions_expire(app):
    assert app.config["PERMANENT_SESSION_LIFETIME"].total_seconds() <= 12 * 3600
    assert app.config["SESSION_COOKIE_HTTPONLY"] and app.config["SESSION_COOKIE_SAMESITE"] == "Lax"
