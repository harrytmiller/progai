"""Reviewer probes: each test PASSES when the weakness it describes is present.

Historical: all 16 passed against the original prototype and all 16 fail against the
improved version (every bug fixed). Don't add this file to the project's test suite.
"""

import threading
from datetime import date

from booking_system.db import Status, connect
from booking_system.repositories import BookingRepository, UserRepository
from booking_system.services import BookingRequest, BookingService

from .conftest import NOW, PW_HASH, THURSDAY


def login(client, email, password="password123"):
    return client.post("/login", data={"email": email, "password": password})


# 1. Concurrency: check-then-insert is not atomic -> double booking
def test_race_allows_double_booking(db_path, conn, data):
    barrier = threading.Barrier(2)
    real_create = BookingRepository.create

    def slow_create(self, *a, **kw):
        barrier.wait(timeout=5)          # both threads have passed check()
        return real_create(self, *a, **kw)

    BookingRepository.create = slow_create
    errors = []
    try:
        def worker(uid):
            c = connect(db_path)
            try:
                BookingService(c, clock=lambda: NOW).create(
                    uid, BookingRequest(data["gpu"], THURSDAY, "10:00", "11:00",
                                        "Individual study"))
            except Exception as e:  # noqa
                errors.append(e)
            finally:
                c.close()
        ts = [threading.Thread(target=worker, args=(u,)) for u in (data["alice"], data["bob"])]
        [t.start() for t in ts]
        [t.join() for t in ts]
    finally:
        BookingRepository.create = real_create
    rows = conn.execute("SELECT COUNT(*) FROM bookings WHERE resource_id=? AND status_id=1",
                        (data["gpu"],)).fetchone()[0]
    assert rows == 2, errors   # GPU (capacity 1) booked twice for the same hour


# 2. Stored XSS: names are put inside a JS string in onsubmit="confirm('...')"
def test_name_breaks_out_of_confirm_js(app, conn, data):
    UserRepository(conn).create("3333333", "x');alert(document.cookie);('", "evil@uni.ac.uk", PW_HASH)
    c = app.test_client()
    login(c, "admin@uni.ac.uk")
    html = c.get("/admin/users").get_data(as_text=True)
    # &#39; is decoded back to ' by the HTML parser before the JS runs
    assert "confirm('Delete x&#39;);alert(document.cookie);(&#39;" in html


# 3. CSV / formula injection in the admin export
def test_csv_export_formula_injection(app, conn, data, service, make_request):
    uid = UserRepository(conn).create("4444444", '=HYPERLINK("http://evil.example","Click")',
                                      "f@uni.ac.uk", PW_HASH)
    service.create(uid, make_request(data["room"]))
    c = app.test_client()
    login(c, "admin@uni.ac.uk")
    csv = c.get("/admin/bookings/export.csv").get_data(as_text=True)
    assert ',"=HYPERLINK(' in csv


# 4. Staff/admin: huge duration slips past opening hours (string time comparison)
def test_staff_can_book_past_midnight_text_times(app, conn, data):
    UserRepository(conn).set_role(data["alice"], "staff")
    c = app.test_client()
    login(c, "alice@uni.ac.uk")
    c.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00", "duration": "6600",
                          "resource_id": data["room"], "reason": "Individual study",
                          "attendees": 1})
    row = conn.execute("SELECT start_time, end_time FROM bookings").fetchone()
    assert row is not None and row["end_time"] == "120:00"   # "10:00-120:00" stored
    # and a later booking in the same room is NOT seen as a clash ("19:00" > "120:00" as text)
    c.post("/book", data={"date": THURSDAY.isoformat(), "start": "19:00", "duration": "60",
                          "resource_id": data["room"], "reason": "Individual study",
                          "attendees": 1})
    assert conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 2


# 4b. Unhandled database error -> HTTP 500 (debugger page when run.py debug=True)
def test_integrity_error_becomes_500(app, conn, data):
    UserRepository(conn).set_role(data["alice"], "staff")
    app.config["PROPAGATE_EXCEPTIONS"] = False
    c = app.test_client()
    login(c, "alice@uni.ac.uk")
    r = c.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00", "duration": "5400",
                              "resource_id": data["room"], "reason": "Individual study",
                              "attendees": 1})
    assert r.status_code == 500


# 5. Admin edit is not transactional: error shown, but booking half-changed
def test_admin_edit_partial_update(app, conn, data, service, make_request):
    a = service.create(data["alice"], make_request(data["room"], start="10:00", end="11:00"))
    service.cancel(a, is_admin=True)
    service.create(data["bob"], make_request(data["room"], start="12:00", end="13:00"))
    c = app.test_client()
    login(c, "admin@uni.ac.uk")
    r = c.post(f"/admin/bookings/{a}", data={
        "resource_id": data["room"], "booking_date": THURSDAY.isoformat(),
        "start_time": "12:00", "end_time": "13:00", "reason": "Individual study",
        "attendees": 1, "status_id": Status.CONFIRMED})
    assert "already booked" in r.get_data(as_text=True)          # admin sees an error...
    assert BookingRepository(conn).get(a)["status_id"] == Status.CONFIRMED  # ...but it changed


# 6. Re-activating a cancelled booking ignores the person's other bookings
def test_reactivation_ignores_person_overlap(service, data, make_request):
    a = service.create(data["alice"], make_request(data["room"]))
    service.cancel(a, is_admin=True)
    service.create(data["alice"], make_request(data["lab"]))     # same time, other room
    service.set_status(a, Status.CONFIRMED)                      # no error raised
    assert len(service.bookings.user_overlapping(data["alice"], THURSDAY.isoformat(),
                                                 "10:00", "11:00")) == 2


# 7. Future booking can be marked No-show / Completed (no status transition rules)
def test_future_booking_can_be_no_show(service, data, make_request):
    a = service.create(data["alice"], make_request(data["room"]))
    service.set_status(a, Status.NO_SHOW)
    assert service.bookings.get(a)["status_id"] == Status.NO_SHOW


# 8. No-shows have no consequence: a serial no-show can keep booking
def test_no_shows_do_not_restrict_booking(service, data, make_request):
    for i, d in enumerate([date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4),
                           date(2026, 11, 5), date(2026, 11, 6)]):
        b = service.create(data["alice"], make_request(data["room"], day=d), enforce_policy=False)
        service.set_status(b, Status.NO_SHOW)
    assert service.create(data["alice"], make_request(data["room"]))   # still allowed


# 9. Guest identity is unverified: anyone with someone's email + ID books as them
#    and overwrites their stored name/department, then can register and take the history
def test_guest_impersonation_and_takeover(app, conn, data):
    c = app.test_client()
    form = {"date": THURSDAY.isoformat(), "start": "10:00", "duration": 60,
            "resource_id": data["room"], "reason": "Individual study", "attendees": 1,
            "full_name": "Real Guest", "university_id": "5555555", "email": "g@uni.ac.uk",
            "department_id": data["wmg"], "course": "MSc AI", "privacy": 1}
    c.post("/book", data=form)
    c2 = app.test_client()
    c2.post("/book", data={**form, "start": "14:00", "full_name": "Attacker"})
    assert UserRepository(conn).get_by_email("g@uni.ac.uk")["full_name"] == "Attacker"
    r = c2.post("/register", data={"full_name": "Attacker", "university_id": "5555555",
                                   "email": "g@uni.ac.uk", "password": "hacked123",
                                   "confirm_password": "hacked123", "course": "x", "privacy": 1})
    assert r.status_code == 302
    assert "Real Guest" not in c2.get("/account/").get_data(as_text=True)
    assert len(BookingRepository(conn).for_user(UserRepository(conn).get_by_email("g@uni.ac.uk")["user_id"])) == 2


# 10. No brute-force protection on login
def test_no_login_lockout(app, data):
    c = app.test_client()
    for _ in range(30):
        login(c, "alice@uni.ac.uk", "wrong-password1")
    assert login(c, "alice@uni.ac.uk").status_code == 302


# 11. Account enumeration via guest booking / register messages
def test_account_enumeration(app, data):
    c = app.test_client()
    r = c.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00", "duration": 60,
                              "resource_id": data["room"], "reason": "Individual study",
                              "full_name": "X", "university_id": "1111111",
                              "email": "zz@uni.ac.uk", "department_id": data["wmg"],
                              "course": "c", "privacy": 1}, follow_redirects=True)
    assert "An account already uses that email or University ID" in r.get_data(as_text=True)


# 12. GET on the admin bookings page silently rewrites past bookings to Completed
def test_admin_get_marks_everything_completed(app, conn, data, service, make_request):
    b = service.create(data["alice"], make_request(data["room"], day=date(2026, 11, 10)),
                       enforce_policy=False)
    c = app.test_client()
    login(c, "admin@uni.ac.uk")
    c.get("/admin/bookings")
    assert BookingRepository(conn).get(b)["status_id"] == Status.COMPLETED


# 13. No login link anywhere for a logged-out visitor
def test_no_login_link_in_nav(app, data):
    html = app.test_client().get("/book").get_data(as_text=True)
    assert 'href="/login' not in html


# 14. No analytics/report route exists
def test_no_analytics_route(app, data):
    c = app.test_client()
    login(c, "admin@uni.ac.uk")
    assert all(c.get(p).status_code == 404 for p in
               ("/admin/analytics", "/admin/reports", "/admin/dashboard/stats"))


# 15. Deleting a user erases their bookings -> historic analytics change
def test_user_delete_rewrites_history(service, data, make_request, conn):
    service.create(data["alice"], make_request(data["room"]))
    UserRepository(conn).delete(data["alice"])
    assert conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 0
