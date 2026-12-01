"""End-to-end tests through the Flask test client."""

from booking_system import create_app
from booking_system.db import Status
from booking_system.repositories import BookingRepository, SettingsRepository

from .conftest import NOW, PASSWORD, STRONG, THURSDAY, code_from_email


def test_home_page_links_to_login_and_register(client):
    html = client.get("/").get_data(as_text=True)
    assert "learning spaces" in html and "in one place" in html
    assert 'href="/login"' in html             # a clear way to log in (review finding)
    assert 'href="/register"' in html          # register is linked while it's open


def test_booking_page_changes_with_login(client, login):
    first = client.get(f"/book?date={THURSDAY}&start=10:00&duration=60").get_data(as_text=True)
    assert "No account needed" in first
    assert "are you booking as a student or a member of staff" in first   # asked first
    assert 'name="guest_id"' not in first
    guest_page = client.get(f"/book?date={THURSDAY}&start=10:00&duration=60&as=student"
                            ).get_data(as_text=True)
    assert 'name="guest_id"' in guest_page               # guests give their university ID
    assert "Student number" in guest_page and "Staff ID" not in guest_page
    staff_page = client.get(f"/book?date={THURSDAY}&start=10:00&duration=60&as=staff"
                            ).get_data(as_text=True)
    assert "Staff ID" in staff_page and "Lab 1" in staff_page
    assert "Study Room 1" not in staff_page              # staff don't book study rooms
    assert "Study Room 1" in guest_page and "Lab 1" not in guest_page
    assert "Your upcoming bookings" not in guest_page
    login("alice@uni.ac.uk")
    user_page = client.get(f"/book?date={THURSDAY}&start=10:00&duration=60").get_data(as_text=True)
    assert "Booking as <strong>Alice Student" in user_page
    assert 'name="guest_id"' not in user_page
    assert "Your upcoming bookings" in user_page


def test_login_failure(client):
    res = client.post("/login", data={"email": "alice@uni.ac.uk", "password": "wrong"})
    assert res.status_code == 401
    assert "incorrect" in res.get_data(as_text=True)


def test_login_does_not_redirect_offsite(client):
    res = client.post("/login?next=//evil.example", data={"email": "alice@uni.ac.uk",
                                                          "password": PASSWORD})
    assert res.headers["Location"] == "/book"


def test_register_creates_student(client, conn):
    res = client.post("/register", data={
        "role": "student", "institutional_id": "3456789", "email": "new@uni.ac.uk",
        "password": STRONG, "confirm_password": STRONG, "privacy": "1"})
    assert res.status_code == 302
    client.post("/register/verify", data={"code": code_from_email(conn, "new@uni.ac.uk")})
    row = conn.execute("SELECT role FROM users WHERE email = 'new@uni.ac.uk'").fetchone()
    assert row["role"] == "student"


def test_register_validation_error(client):
    res = client.post("/register", data={"role": "student", "institutional_id": "12",
                                         "email": "x@uni.ac.uk", "password": STRONG,
                                         "confirm_password": STRONG, "privacy": "1"})
    assert res.status_code == 400
    assert "4-20 letters or digits" in res.get_data(as_text=True)


def test_registration_can_be_switched_off(client, login, conn):
    login("admin@uni.ac.uk")
    client.post("/admin/settings", data={"max_advance_days": 14, "max_active_bookings": 5,
                                         "max_duration_minutes": 180})  # checkbox unticked
    assert SettingsRepository(conn).get_bool("registration_enabled") is False
    client.post("/logout")

    assert client.get("/register").status_code == 403
    assert 'href="/register"' not in client.get("/").get_data(as_text=True)
    res = client.post("/register", data={
        "full_name": "Blocked", "university_id": "4567890", "email": "blocked@uni.ac.uk",
        "department_id": "1", "course": "c", "password": "abcdefg1",
        "confirm_password": "abcdefg1", "privacy": "1"})
    assert res.status_code == 403
    assert conn.execute("SELECT COUNT(*) FROM users WHERE email='blocked@uni.ac.uk'"
                        ).fetchone()[0] == 0


def test_students_cannot_open_admin(client, login):
    login("alice@uni.ac.uk")
    assert client.get("/admin/").status_code == 403
    assert client.get("/admin/bookings").status_code == 403


def test_student_books_and_cancels(client, login, data, conn):
    login("alice@uni.ac.uk")
    search = client.get(f"/book?date={THURSDAY}&start=10:00&duration=60&attendees=1")
    assert "Study Room 1" in search.get_data(as_text=True)

    res = client.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00",
                                     "duration": "60", "attendees": "1",
                                     "resource_id": data["room"], "reason": "Individual study"})
    assert res.status_code == 302
    rows, total = BookingRepository(conn).search()
    assert total == 1 and rows[0]["end_time"] == "11:00"

    page = client.get("/book").get_data(as_text=True)
    assert "Your upcoming bookings" in page and "Study Room 1" in page

    client.post(f"/book/{rows[0]['booking_id']}/cancel")
    assert BookingRepository(conn).get(rows[0]["booking_id"])["status_id"] == Status.CANCELLED


def test_clash_shows_error_and_suggests_other_times(client, login, data, conn):
    BookingRepository(conn).create(data["bob"], data["gpu"], THURSDAY.isoformat(),
                                   "10:00", "11:00", "Other")
    login("alice@uni.ac.uk")
    res = client.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00",
                                     "duration": "60", "resource_id": data["gpu"],
                                     "reason": "Other"}, follow_redirects=True)
    assert "already booked" in res.get_data(as_text=True)
    page = client.get(f"/book?date={THURSDAY}&start=10:00&duration=60&type_id="
                      f"{data['types']['Specialist equipment']}").get_data(as_text=True)
    assert "Nothing matching is free" in page and "11:00" in page


def test_admin_home_is_an_overview(client, login):
    login("admin@uni.ac.uk")
    html = client.get("/admin/").get_data(as_text=True)
    assert "Overview" in html and "Computer requests waiting" in html


def test_admin_booking_crud(client, login, data, conn):
    login("admin@uni.ac.uk")
    client.post("/admin/bookings/new", data={
        "university_id": "1111111", "resource_id": data["room"], "booking_date": "2026-11-19",
        "start_time": "09:00", "end_time": "13:00", "reason": "Practical / lab work",
        "attendees": 2})
    rows, total = BookingRepository(conn).search()
    assert total == 1  # 4 hours is allowed for admins
    bid = rows[0]["booking_id"]

    assert "Alice Student" in client.get("/admin/bookings?q=alice").get_data(as_text=True)

    client.post(f"/admin/bookings/{bid}", data={    # reschedule
        "resource_id": data["room"], "booking_date": "2026-11-20", "start_time": "14:00",
        "end_time": "15:00", "reason": "Practical / lab work", "attendees": 2,
        "status_id": Status.CONFIRMED})
    assert BookingRepository(conn).get(bid)["booking_date"] == "2026-11-20"

    client.post(f"/admin/bookings/{bid}/cancel")
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CANCELLED

    csv_text = client.get("/admin/bookings/export.csv").get_data(as_text=True)
    assert csv_text.startswith("booking_id,") and "Study Room 1" in csv_text

    client.post(f"/admin/bookings/{bid}/delete")
    assert BookingRepository(conn).get(bid) is None


def test_admin_availability_closure_blocks_booking(client, login, data):
    login("admin@uni.ac.uk")
    client.post("/admin/availability/closures", data={"closure_date": THURSDAY.isoformat(),
                                                      "reason": "Bank holiday"})
    client.post("/logout")
    login("alice@uni.ac.uk")
    page = client.get(f"/book?date={THURSDAY}").get_data(as_text=True)
    assert "Closed this day" in page


def test_admin_resource_with_history_cannot_be_deleted(client, login, data, conn):
    BookingRepository(conn).create(data["alice"], data["room"], "2026-11-16",
                                   "10:00", "11:00", "Other")
    login("admin@uni.ac.uk")
    client.post(f"/admin/resources/{data['room']}/delete")
    assert conn.execute("SELECT COUNT(*) FROM resources WHERE resource_id = ?",
                        (data["room"],)).fetchone()[0] == 1


def test_admin_access_cannot_be_given_or_taken_from_the_website(client, login, data, conn):
    login("admin@uni.ac.uk")
    client.post(f"/admin/users/{data['admin']}/role", data={"role": "student"})
    assert client.post(f"/admin/users/{data['staff']}/role",
                       data={"role": "admin"}).status_code == 400
    assert dict(conn.execute("SELECT user_id, role FROM users WHERE user_id IN (?, ?)",
                             (data["admin"], data["staff"]))) == {data["admin"]: "staff",
                                                                  data["staff"]: "staff"}


def test_csrf_protection(db_path, data):
    app = create_app({"DATABASE": db_path, "CLOCK": lambda: NOW, "SECRET_KEY": "t"})
    res = app.test_client().post("/login", data={"email": "alice@uni.ac.uk",
                                                 "password": PASSWORD})
    assert res.status_code == 400


# ---------------------------------------------------------------- account page
def test_account_requires_login(client):
    assert client.get("/account/").status_code == 302


def test_account_shows_upcoming_and_history(client, login, data, conn):
    repo = BookingRepository(conn)
    repo.create(data["alice"], data["room"], THURSDAY.isoformat(), "10:00", "11:00", "Other")
    repo.create(data["alice"], data["lab"], "2026-11-02", "10:00", "11:00", "Other",
                status_id=Status.COMPLETED)
    repo.create(data["bob"], data["gpu"], THURSDAY.isoformat(), "10:00", "11:00", "Other")
    login("alice@uni.ac.uk")
    html = client.get("/account/").get_data(as_text=True)
    assert "Study Room 1" in html and "Lab 1" in html and "Completed" in html
    assert "GPU 1" not in html                 # never shows other people's bookings


def test_cancel_from_account_returns_to_account(client, login, data, conn):
    bid = BookingRepository(conn).create(data["alice"], data["room"], THURSDAY.isoformat(),
                                         "10:00", "11:00", "Other")
    login("alice@uni.ac.uk")
    res = client.post(f"/book/{bid}/cancel", data={"next": "account"})
    assert res.headers["Location"].endswith("/account/")
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CANCELLED


def test_update_details(client, login, data, conn):
    login("alice@uni.ac.uk")
    client.post("/account/details", data={"full_name": "Alice Renamed",
                                          "department_id": data["cs"], "course": "MSc DA"})
    row = conn.execute("SELECT full_name, department_id, course FROM users WHERE user_id = ?",
                       (data["alice"],)).fetchone()
    assert tuple(row) == ("Alice Renamed", data["cs"], "MSc DA")


def test_change_password(client, login, data):
    login("alice@uni.ac.uk")
    res = client.post("/account/password", data={"current": "wrong", "new": STRONG,
                                                 "confirm": STRONG}, follow_redirects=True)
    assert "incorrect" in res.get_data(as_text=True)
    client.post("/account/password", data={"current": PASSWORD, "new": STRONG,
                                           "confirm": STRONG})
    client.post("/logout")
    assert client.post("/login", data={"email": "alice@uni.ac.uk",
                                       "password": STRONG}).status_code == 302


def test_delete_account_needs_password(client, login, data, conn):
    login("alice@uni.ac.uk")
    client.post("/account/delete", data={"password": "wrong"})
    assert conn.execute("SELECT COUNT(*) FROM users WHERE user_id = ?",
                        (data["alice"],)).fetchone()[0] == 1
    client.post("/account/delete", data={"password": PASSWORD})
    assert conn.execute("SELECT COUNT(*) FROM users WHERE user_id = ?",
                        (data["alice"],)).fetchone()[0] == 0
    assert client.get("/account/").status_code == 302   # logged out


# ------------------------------------------------------------- guest bookings
GUEST = {"guest_role": "student", "guest_id": "7654321", "email": "gina@uni.ac.uk",
         "privacy": "1"}


def guest_book(client, resource_id, start="10:00", duration="60", **extra):
    """Book as a guest, including entering the code emailed to the guest."""
    form = {"date": THURSDAY.isoformat(), "start": start, "duration": duration,
            "attendees": "1", "resource_id": resource_id, "reason": "Individual study",
            **GUEST, **extra}
    res = client.post("/book", data=form)
    if res.headers.get("Location", "").endswith("/book/verify"):
        conn = client.application.config["TEST_CONN"]
        res = client.post("/book/verify", data={"code": code_from_email(conn, form["email"])})
    return res


def test_guest_can_book_without_account(client, data, conn):
    res = guest_book(client, data["room"])
    assert res.status_code == 302 and "/booking/" in res.headers["Location"]
    user = conn.execute("SELECT * FROM users WHERE email = 'gina@uni.ac.uk'").fetchone()
    assert user["is_guest"] == 1 and user["password_hash"] == ""
    page = client.get(res.headers["Location"]).get_data(as_text=True)
    assert "You're booked" in page and "Study Room 1" in page


def test_guest_details_are_validated(client, data, conn):
    res = guest_book(client, data["room"], guest_id="12")
    assert res.status_code == 302 and "/booking/" not in res.headers["Location"]
    assert conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 0


def test_rejected_guest_booking_stores_no_personal_data(client, data, conn):
    BookingRepository(conn).create(data["bob"], data["room"], THURSDAY.isoformat(),
                                   "10:00", "11:00", "Other")
    guest_book(client, data["room"])                      # clashes
    assert conn.execute("SELECT COUNT(*) FROM users WHERE email = 'gina@uni.ac.uk'"
                        ).fetchone()[0] == 0


def test_guest_cannot_use_a_registered_persons_details(client, data, conn):
    guest_book(client, data["room"], email="alice@uni.ac.uk")
    assert BookingRepository(conn).search()[1] == 0


def test_returning_guest_reuses_record_and_fair_use_applies(client, data, conn):
    SettingsRepository(conn).set("max_active_bookings", 1)
    guest_book(client, data["room"], start="10:00")
    res = guest_book(client, data["room"], start="12:00")   # returning guest: code, then limit
    assert "/booking/" not in res.headers["Location"]     # limit of 1 reached
    assert conn.execute("SELECT COUNT(*) FROM users WHERE is_guest = 1").fetchone()[0] == 1
    assert BookingRepository(conn).search()[1] == 1


def test_guest_cannot_log_in(client, data):
    guest_book(client, data["room"])
    res = client.post("/login", data={"email": "gina@uni.ac.uk", "password": ""})
    assert res.status_code == 401


def test_guest_manage_link_reschedules_and_cancels(client, data, conn):
    link = guest_book(client, data["room"]).headers["Location"].split("?")[0]
    page = client.get(f"{link}?date={THURSDAY}&duration=60").get_data(as_text=True)
    assert "14:00" in page
    client.post(link, data={"date": THURSDAY.isoformat(), "start": "14:00", "duration": "60"})
    rows, _ = BookingRepository(conn).search()
    assert (rows[0]["start_time"], rows[0]["end_time"]) == ("14:00", "15:00")
    client.post(f"{link}/cancel")
    assert BookingRepository(conn).search()[0][0]["status_id"] == Status.CANCELLED


def test_bad_manage_link_is_404(client):
    assert client.get("/booking/not-a-real-token").status_code == 404


def test_registered_users_bookings_have_no_guest_link(client, data, conn):
    bid = BookingRepository(conn).create(data["alice"], data["room"], THURSDAY.isoformat(),
                                         "10:00", "11:00", "Other")
    token = BookingRepository(conn).get(bid)["manage_token"]
    assert client.get(f"/booking/{token}").status_code == 404


def test_guest_can_register_and_keep_bookings(client, data, conn):
    guest_book(client, data["room"])
    client.post("/register", data={"role": "student", "institutional_id": "7654321",
                                   "email": "gina@uni.ac.uk", "privacy": "1",
                                   "password": STRONG, "confirm_password": STRONG})
    client.post("/register/verify", data={"code": code_from_email(conn, "gina@uni.ac.uk")})
    user = conn.execute("SELECT * FROM users WHERE email = 'gina@uni.ac.uk'").fetchone()
    assert user["is_guest"] == 0
    assert "Study Room 1" in client.get("/account/").get_data(as_text=True)


# --------------------------------------------------- reschedule from account
def test_user_reschedules_from_account(client, login, data, conn):
    bid = BookingRepository(conn).create(data["alice"], data["room"], THURSDAY.isoformat(),
                                         "10:00", "11:00", "Other")
    BookingRepository(conn).create(data["bob"], data["room"], THURSDAY.isoformat(),
                                   "15:00", "16:00", "Other")
    login("alice@uni.ac.uk")
    assert "Reschedule" in client.get("/account/").get_data(as_text=True)
    page = client.get(f"/account/bookings/{bid}/change").get_data(as_text=True)
    assert 'value="14:00"' in page and 'value="15:00"' not in page   # taken slot hidden
    res = client.post(f"/account/bookings/{bid}/change",
                      data={"date": THURSDAY.isoformat(), "start": "12:00", "duration": "120"})
    assert res.headers["Location"].endswith("/account/")
    b = BookingRepository(conn).get(bid)
    assert (b["start_time"], b["end_time"]) == ("12:00", "14:00")


def test_reschedule_into_clash_is_refused(client, login, data, conn):
    bid = BookingRepository(conn).create(data["alice"], data["room"], THURSDAY.isoformat(),
                                         "10:00", "11:00", "Other")
    BookingRepository(conn).create(data["bob"], data["room"], THURSDAY.isoformat(),
                                   "15:00", "16:00", "Other")
    login("alice@uni.ac.uk")
    res = client.post(f"/account/bookings/{bid}/change", follow_redirects=True,
                      data={"date": THURSDAY.isoformat(), "start": "15:00", "duration": "60"})
    assert "already booked" in res.get_data(as_text=True)
    assert BookingRepository(conn).get(bid)["start_time"] == "10:00"


def test_cannot_reschedule_someone_elses_booking(client, login, data, conn):
    bid = BookingRepository(conn).create(data["bob"], data["room"], THURSDAY.isoformat(),
                                         "10:00", "11:00", "Other")
    login("alice@uni.ac.uk")
    assert client.get(f"/account/bookings/{bid}/change").status_code == 404
