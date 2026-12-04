"""Shared pytest fixtures.

Each test gets its own fresh SQLite file and a fixed clock
(Wednesday 18 November 2026, 09:00), so results never depend on today's date.
"""

import os
import re

# Fast, still-valid Argon2 settings for tests (set before the app is imported).
os.environ.setdefault("ARGON2_TIME_COST", "1")
os.environ.setdefault("ARGON2_MEMORY_KIB", "1024")
os.environ.setdefault("ARGON2_PARALLELISM", "1")
import secrets
from contextlib import closing
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

import pytest
from flask.testing import FlaskClient
from werkzeug.security import generate_password_hash

from booking_system import create_app
from booking_system.db import connect, init_db, transaction
from booking_system.permissions import configure_admins, is_admin
from booking_system.repositories import (
    AvailabilityRepository,
    DepartmentRepository,
    DirectoryRepository,
    ResourceRepository,
    UserRepository,
)
from booking_system.security import TOTP_STEP, outbox_cipher, totp
from booking_system.services import BookingRequest, BookingService
from booking_system.timeutil import local_to_utc

os.environ["BOOKING_LOG"] = ""          # tests log to the console only, not logs/app.log

NOW = datetime(2026, 11, 18, 9, 0)       # a Wednesday
TODAY = NOW.date()

# A new database has no availability (version 10): an admin sets it. The tests'
# database gets what an admin might set: the campus hours older versions came
# with (for specialist equipment such as "gpu"), half-hour slots for the
# fixture's rooms, inside 08:00-20:00 (none on Sundays), and every day as the
# collection days of each device a test creates (devices_have_collection_days).
TEST_HOURS = [(0, "08:00", "21:00", 0), (1, "08:00", "21:00", 0), (2, "08:00", "21:00", 0),
              (3, "08:00", "21:00", 0), (4, "08:00", "19:00", 0), (5, "10:00", "17:00", 0),
              (6, "10:00", "17:00", 1)]
TEST_ROOM_SLOTS = {**{dow: ("08:00", "20:00") for dow in range(4)}, 4: ("08:00", "19:00"),
                   5: ("10:00", "17:00")}


def open_hours(conn):
    hours = AvailabilityRepository(conn)
    with transaction(conn):
        for dow, opens, closes, closed in TEST_HOURS:
            hours.set_hours(dow, opens, closes, closed)


def give_slots(conn, *resource_ids, minutes=30):
    """Slots for rooms, as an admin would set them (TEST_ROOM_SLOTS)."""
    hours = AvailabilityRepository(conn)
    with transaction(conn):                    # one commit, not one per slot
        for rid in resource_ids:
            for dow, (first, last) in TEST_ROOM_SLOTS.items():
                h, m = map(int, first.split(":"))
                at, end = h * 60 + m, int(last[:2]) * 60 + int(last[3:])
                while at + minutes <= end:
                    hours.add_slot(rid, dow, f"{at // 60:02d}:{at % 60:02d}",
                                   f"{(at + minutes) // 60:02d}:{(at + minutes) % 60:02d}")
                    at += minutes
THURSDAY = date(2026, 11, 19)
SUNDAY = date(2026, 11, 22)
PASSWORD = "password123"                 # fixture accounts only (not checked by the policy)
STRONG = "Campus-Booking-2026"           # passes the password policy
# Hashing is deliberately slow; compute once with a fast method for tests.
PW_HASH = generate_password_hash(PASSWORD, method="pbkdf2:sha256:1000")


class Clock:
    """A clock tests can move: ``clock.now = ...`` or ``clock.advance(minutes=30)``."""

    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += timedelta(**delta)


@pytest.fixture
def clock():
    return Clock(NOW)


ADMIN_EMAIL = "admin@uni.ac.uk"


@pytest.fixture(autouse=True)
def admin_emails(monkeypatch):
    """Ada Admin (a member of staff) is the admin: ADMIN_EMAILS lists her, as the
    .env file would. Every app a test creates reads it from the environment."""
    monkeypatch.setenv("ADMIN_EMAILS", ADMIN_EMAIL)
    configure_admins({ADMIN_EMAIL})
    yield
    configure_admins(set())


@pytest.fixture(autouse=True)
def devices_have_collection_days(request, monkeypatch):
    """A device a test creates can be collected and returned on any day, as an
    admin could set (most tests were written when devices needed no days). Tests
    of the "no days until an admin sets them" rule opt out with
    @pytest.mark.no_device_days."""
    if request.node.get_closest_marker("no_device_days"):
        return
    original = ResourceRepository.create

    def create(self, *args, **kwargs):
        rid = original(self, *args, **kwargs)
        if self.get(rid)["category"] == "physical_device":
            AvailabilityRepository(self.conn).set_device_days(rid, range(7))
        return rid
    monkeypatch.setattr(ResourceRepository, "create", create)


def set_active(service, resource_id, active, actor_id, confirm=False):
    """Switch a resource on or off as the admin form does (nothing else changes)."""
    r = service.resources.get(resource_id)
    fields = {k: r[k] for k in ("name", "type_id", "location", "capacity", "accessible",
                                "department_id")}
    return service.update_resource(resource_id, {**fields, "active": bool(active)}, actor_id,
                                   confirm)


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "test.db")


@pytest.fixture
def conn(db_path):
    c = connect(db_path)
    init_db(c)
    open_hours(c)
    yield c
    c.close()


@pytest.fixture
def data(conn):
    """A small, known dataset: 2 departments, 5 users, 3 resources."""
    depts = DepartmentRepository(conn)
    wmg = depts.get_or_create("WMG")
    cs = depts.get_or_create("Computer Science")
    users = UserRepository(conn)
    resources = ResourceRepository(conn)
    # The university's records. The fixture accounts below were created before
    # identities came from the directory (legacy accounts, not linked); "New
    # Person" and "Gina Guest" have records but no account yet.
    directory = DirectoryRepository(conn)
    directory.add("student", "1111111", "alice@uni.ac.uk", "Alice Student", "MSc AI")
    directory.add("student", "3456789", "new@uni.ac.uk", "New Person", "MSc AI")
    directory.add("student", "7654321", "gina@uni.ac.uk", "Gina Guest", "MSc AI")
    # Admins are staff: Ada's account is linked to her staff record, and
    # ADMIN_EMAILS (the admin_emails fixture) lists her address.
    directory.add("staff", "9999999", ADMIN_EMAIL, "Ada Admin", "")
    types = {t["name"]: t["type_id"] for t in resources.types()}
    fixture = {
        "wmg": wmg, "cs": cs,
        "alice": users.create("1111111", "Alice Student", "alice@uni.ac.uk", PW_HASH,
                              department_id=wmg, course="MSc AI"),
        "bob": users.create("2222222", "Bob Student", "bob@uni.ac.uk", PW_HASH,
                            department_id=cs, course="BSc CS"),
        "admin": users.create("9999999", "Ada Admin", ADMIN_EMAIL, PW_HASH, role="staff",
                              staff_id="9999999", verified_at="2026-09-01T09:00:00"),
        "carol": users.create("3330000", "Carol Student", "carol@uni.ac.uk", PW_HASH,
                              department_id=wmg, course="MSc AI"),
        "staff": users.create("8888888", "Sam Staff", "staff@uni.ac.uk", PW_HASH,
                              role="staff", department_id=wmg),
        "room": resources.create("Study Room 1", types["Study room"], "Library", capacity=4),
        "room2": resources.create("Study Room 2", types["Study room"], "Library", capacity=4),
        "lab": resources.create("Lab 1", types["Computer lab"], "CS", capacity=30),
        "gpu": resources.create("GPU 1", types["Specialist equipment"], "IMC", capacity=1),
        "types": types,
    }
    give_slots(conn, fixture["room"], fixture["room2"], fixture["lab"])
    return fixture


@pytest.fixture
def service(conn, clock):
    return BookingService(conn, clock=clock)


@pytest.fixture
def make_request():
    def _make(resource_id, day=THURSDAY, start="10:00", end="11:00",
              reason="Individual study", attendees=1):
        return BookingRequest(resource_id, day, start, end, reason, attendees)
    return _make


class BrowserLikeClient(FlaskClient):
    """Submit form tokens and follow sign-in challenges for feature tests."""

    def __init__(self, *args, complete_mfa=True, enroll_admin=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.complete_mfa = complete_mfa
        self.enroll_admin = enroll_admin

    def open(self, *args, follow_redirects=False, **kwargs):
        data = kwargs.get("data")
        post = kwargs.get("method", "GET").upper() == "POST"
        if post and isinstance(data, dict) and "form_token" not in data:
            kwargs["data"] = {**data, "form_token": secrets.token_urlsafe(16)}
        if (not self.complete_mfa or not post or not args or not isinstance(args[0], str)
                or urlsplit(args[0]).path != "/login" or not isinstance(data, dict)):
            return super().open(*args, follow_redirects=follow_redirects, **kwargs)
        response = super().open(*args, **kwargs)
        if response.location == "/login/mfa":
            response = self._finish_login(response, data["password"])
        if follow_redirects and response.location:
            return self.get(response.location, follow_redirects=True)
        return response

    def _finish_login(self, response, password):
        with self.session_transaction() as session:
            challenge = session["pending_mfa"]
        with closing(connect(self.application.config["DATABASE"])) as conn:
            user = UserRepository(conn).get(challenge["user_id"])
            if challenge["authenticator"]:
                if not is_admin(user):
                    return response  # authenticator-specific tests supply the code themselves
                moment = max(self._authenticator_time(), (user["mfa_last_step"] + 1) * TOTP_STEP)
                code = totp(user["mfa_secret"], for_time=moment)
            else:
                code = login_code(conn, user["email"], self.application.secret_key)
                if code is None:
                    return response
        response = self._post_auth_form("/login/mfa", {"code": code}, "/login/mfa")
        if self.enroll_admin and response.location == "/account/mfa":
            response = self.set_up_authenticator(user["user_id"], password)
        return response

    def _authenticator_time(self):
        config = self.application.config
        return local_to_utc(config["CLOCK"](), config["INSTITUTION_TZ"]).timestamp()

    def _post_auth_form(self, path, data, form_page):
        if self.application.config["CSRF_ENABLED"]:
            page = self.get(form_page).get_data(as_text=True)
            data["csrf_token"] = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        return self.post(path, data=data)

    def set_up_authenticator(self, user_id, password):
        self._post_auth_form("/account/mfa/start", {"password": password}, "/account/mfa")
        with closing(connect(self.application.config["DATABASE"])) as conn:
            secret = UserRepository(conn).get(user_id)["mfa_secret"]
        code = totp(secret, for_time=self._authenticator_time() - TOTP_STEP)
        return self._post_auth_form("/account/mfa/confirm", {"code": code}, "/account/mfa")


@pytest.fixture
def app(db_path, conn, data, clock):
    application = create_app({"DATABASE": db_path, "TESTING": True, "CSRF_ENABLED": False,
                              "CLOCK": clock, "SECRET_KEY": "test",
                              "DELIVER_EMAIL_AFTER_REQUEST": False,
                              "RATE_LIMIT_REQUESTS": 0,
                              "HOUSEKEEPING_ON_REQUEST": False, "TEST_CONN": conn})
    application.test_client_class = BrowserLikeClient
    return application


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def login(client):
    def _login(email):
        return client.post("/login", data={"email": email, "password": PASSWORD})
    return _login


def latest_email(conn, to_address):
    return conn.execute("SELECT * FROM notification_logs WHERE recipient_email = ? ORDER BY log_id DESC"
                        " LIMIT 1", (to_address,)).fetchone()


def login_code(conn, email, secret_key):
    row = conn.execute("SELECT body FROM notification_logs WHERE recipient_email = ?"
                       " AND notification_type = 'login_code' ORDER BY log_id DESC",
                       (email,)).fetchone()
    if row:
        body = outbox_cipher(secret_key).decrypt(row["body"].encode())
        return re.search(rb"Your code is: ([0-9]{6})", body).group(1).decode()


def code_from_email(conn, to_address):
    """The 6-digit code in the most recent email to that address (or None)."""
    email = latest_email(conn, to_address)
    match = re.search(r"\b(\d{6})\b", email["body"]) if email else None
    return match.group(1) if match else None
