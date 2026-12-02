"""The public availability instrument feeds the normal role-aware booking flow."""

from html import unescape
from urllib.parse import parse_qs, urlsplit

from .conftest import THURSDAY


def explore(client, category, **overrides):
    fields = {"explore": "1", "category": category, "date": THURSDAY.isoformat(),
              "start": "10:00", "until": "12:00", **overrides}
    return client.get("/book", query_string=fields)


def test_home_interval_opens_real_room_results(client, data):
    response = explore(client, "study_room")
    location = urlsplit(response.location)
    query = parse_qs(location.query)
    assert (location.path, location.fragment) == ("/book", "results-h")
    assert (query["as"], query["duration"]) == (["student"], ["120"])
    html = client.get(response.location).get_data(as_text=True)
    assert "Study Room 1" in html and 'data-booking-form' in html
    assert "10:00–12:00" in html


def test_guest_device_keeps_interval_through_role_choice(client, data):
    location = explore(client, "physical_device").location
    html = unescape(client.get(location).get_data(as_text=True))
    assert 'return_time=12:00' in html and 'choose_device=1' in html
    assert 'as=student' in html and 'as=staff' in html
    device = client.get(location + "&as=staff").get_data(as_text=True)
    assert "Choose a device type" not in device
    assert 'value="12:00"' in device and 'Find free units' in device


def test_invalid_interval_and_role_mismatch_do_not_search_other_categories(client, login):
    location = explore(client, "study_room", until="09:00").location
    html = client.get(location).get_data(as_text=True)
    assert 'Choose an end time after the start time.' in html
    assert 'id="results-h"' not in html
    login("alice@uni.ac.uk")
    html = client.get(explore(client, "lab_classroom").location).get_data(as_text=True)
    assert 'outside your booking permissions' in html
    assert 'id="results-h"' not in html
