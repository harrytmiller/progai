"""The waiting list is gone (schema version 15) and the home-page diagram
pins link to the booking pages."""

import re
import shutil
from pathlib import Path

from booking_system.db import SCHEMA_VERSION, connect, init_db

FIXTURES = Path(__file__).with_name("fixtures")


def _pin_links(html):
    out = {}
    for tag in re.findall(r"<a [^>]*atlas-pin[^>]*>", html):
        out[re.search(r"data-place=\"(\w+)\"", tag).group(1)] = re.search(r'href="([^"]+)"', tag).group(1)
    return out


def test_old_database_loses_the_waitlist_table_and_setting(tmp_path):
    path = tmp_path / "old.db"
    shutil.copy(FIXTURES / "seeded_v3.db", path)
    c = connect(str(path))
    init_db(c)
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert SCHEMA_VERSION >= 15
    assert "waitlist" not in tables and "_old_waitlist" not in tables
    assert c.execute("SELECT 1 FROM settings WHERE key='waitlist_enabled'").fetchone() is None
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    c.close()


def test_waitlist_pages_and_text_are_gone(client, login, data):
    login("alice@uni.ac.uk")
    assert client.post("/waitlist", data={}).status_code in (404, 405)
    assert client.post("/waitlist/1/leave").status_code in (404, 405)
    html = client.get("/account").get_data(as_text=True).lower()
    assert "waiting list" not in html


def test_home_pins_link_to_booking_for_guests_and_students(client, login, data):
    links = _pin_links(client.get("/").get_data(as_text=True))
    assert links["study_room"] == "/book?category=study_room"
    assert links["physical_device"] == "/book?category=physical_device"
    assert links["lab_classroom"] == "/events"          # Teaching studio: staff only to book
    login("alice@uni.ac.uk")
    assert _pin_links(client.get("/").get_data(as_text=True))["lab_classroom"] == "/events"


def test_home_pins_send_staff_to_book_the_teaching_studio(client, login, data):
    login("staff@uni.ac.uk")
    links = _pin_links(client.get("/").get_data(as_text=True))
    assert links["lab_classroom"] == "/book?category=lab_classroom"


def test_pin_targets_load(client, login, data):
    for url in ("/book?category=study_room", "/book?category=physical_device", "/events"):
        assert client.get(url).status_code == 200
    login("staff@uni.ac.uk")
    assert client.get("/book?category=lab_classroom").status_code == 200
