"""Shared pytest fixtures.

Each test gets its own fresh SQLite file and a fixed clock
(Wednesday 18 November 2026, 09:00), so results never depend on today's date.
"""

import os
import re
from datetime import date, datetime, timedelta

import pytest
from werkzeug.security import generate_password_hash

from booking_system import create_app
from booking_system.db import connect, init_db
from booking_system.repositories import (DepartmentRepository, ResourceRepository,
                                         UserRepository)
from booking_system.services import BookingRequest, BookingService

os.environ["BOOKING_LOG"] = ""          # tests log to the console only, not logs/app.log

NOW = datetime(2026, 11, 18, 9, 0)       # a Wednesday
TODAY = NOW.date()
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


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "test.db")


@pytest.fixture
def conn(db_path):
    c = connect(db_path)
    init_db(c)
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
    types = {t["name"]: t["type_id"] for t in resources.types()}
    return {
        "wmg": wmg, "cs": cs,
        "alice": users.create("1111111", "Alice Student", "alice@uni.ac.uk", PW_HASH,
                              department_id=wmg, course="MSc AI"),
        "bob": users.create("2222222", "Bob Student", "bob@uni.ac.uk", PW_HASH,
                            department_id=cs, course="BSc CS"),
        "admin": users.create("9999999", "Ada Admin", "admin@uni.ac.uk", PW_HASH, role="admin"),
        "carol": users.create("3330000", "Carol Student", "carol@uni.ac.uk", PW_HASH,
                              department_id=wmg, course="MSc AI"),
        "staff": users.create("8888888", "Sam Staff", "staff@uni.ac.uk", PW_HASH,
                              role="staff", department_id=wmg),
        "room": resources.create("Study Room 1", types["Study room"], "Library", capacity=4),
        "lab": resources.create("Lab 1", types["Computer lab"], "CS", capacity=30),
        "gpu": resources.create("GPU 1", types["Specialist equipment"], "IMC", capacity=1),
        "types": types,
    }


@pytest.fixture
def service(conn, clock):
    return BookingService(conn, clock=clock)


@pytest.fixture
def make_request():
    def _make(resource_id, day=THURSDAY, start="10:00", end="11:00",
              reason="Individual study", attendees=1):
        return BookingRequest(resource_id, day, start, end, reason, attendees)
    return _make


@pytest.fixture
def app(db_path, conn, data, clock):
    return create_app({"DATABASE": db_path, "TESTING": True, "CSRF_ENABLED": False,
                       "CLOCK": clock, "SECRET_KEY": "test",
                       "HOUSEKEEPING_ON_REQUEST": False, "TEST_CONN": conn})


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def login(client):
    def _login(email):
        return client.post("/login", data={"email": email, "password": PASSWORD})
    return _login


def latest_email(conn, to_address):
    return conn.execute("SELECT * FROM emails WHERE to_address = ? ORDER BY email_id DESC"
                        " LIMIT 1", (to_address,)).fetchone()


def code_from_email(conn, to_address):
    """The 6-digit code in the most recent email to that address (or None)."""
    email = latest_email(conn, to_address)
    match = re.search(r"\b(\d{6})\b", email["body"]) if email else None
    return match.group(1) if match else None
