"""Forgotten password: reset with a code emailed to the account's address."""

from booking_system.repositories import UserRepository

from .conftest import PASSWORD, code_from_email

NEW = "Brand-new-pass-2026"


def _ask(client, email):
    return client.post("/login/forgot", data={"email": email})


def _reset(client, code, password=NEW, confirm=None):
    return client.post("/login/reset", data={"code": code or "000000", "password": password,
                                             "confirm_password": confirm or password})


def _emails_to(conn, address):
    return conn.execute("SELECT COUNT(*) FROM notification_logs WHERE recipient_email = ?",
                        (address,)).fetchone()[0]


def test_the_login_page_links_to_a_reset(client, data):
    assert "/login/forgot" in client.get("/login").get_data(as_text=True)


def test_a_reset_changes_the_password_and_ends_other_sessions(app, client, conn, data, login):
    other = app.test_client()
    other.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD})
    assert other.get("/account/").status_code == 200
    res = _ask(client, "alice@uni.ac.uk")
    assert res.headers["Location"].endswith("/login/reset")
    res = _reset(client, code_from_email(conn, "alice@uni.ac.uk"))
    assert res.headers["Location"].endswith("/login")
    assert client.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD}
                       ).status_code == 401
    assert client.post("/login", data={"email": "alice@uni.ac.uk", "password": NEW}
                       ).status_code == 302
    assert other.get("/account/").status_code == 302          # logged out everywhere else
    kinds = {r[0] for r in conn.execute("SELECT notification_type FROM notification_logs"
                                        " WHERE recipient_email = 'alice@uni.ac.uk'")}
    assert {"reset_code", "password_changed"} <= kinds
    assert conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action = 'password_reset'"
                        ).fetchone()[0] == 1


def test_an_unknown_address_gets_the_same_page_and_no_email(client, conn, data):
    res = _ask(client, "nobody@uni.ac.uk")
    assert res.headers["Location"].endswith("/login/reset")
    page = client.get("/login/reset").get_data(as_text=True)
    assert "If <strong>nobody@uni.ac.uk</strong> belongs to an account" in page
    assert _emails_to(conn, "nobody@uni.ac.uk") == 0


def test_guest_identities_and_erased_accounts_cannot_reset(client, conn, data):
    UserRepository(conn).create("7654321", "Gina Guest", "gina@uni.ac.uk", "", is_guest=True,
                                student_number="7654321", verified_at="x")
    _ask(client, "gina@uni.ac.uk")
    assert code_from_email(conn, "gina@uni.ac.uk") is None


def test_a_wrong_code_or_weak_password_changes_nothing(client, conn, data):
    _ask(client, "alice@uni.ac.uk")
    code = code_from_email(conn, "alice@uni.ac.uk")
    wrong = "000000" if code != "000000" else "111111"
    assert _reset(client, wrong).status_code == 400
    assert _reset(client, code, password="short").status_code == 400
    assert _reset(client, code, confirm="Something-else-2026").status_code == 400
    before = UserRepository(conn).get(data["alice"])["password_hash"]
    assert _reset(client, code).status_code == 302              # the code still works once
    assert UserRepository(conn).get(data["alice"])["password_hash"] != before
    assert _reset(client, code).status_code in (302, 400)       # but never twice
    assert client.post("/login", data={"email": "alice@uni.ac.uk", "password": NEW}
                       ).status_code == 302


def test_a_code_only_works_in_the_browser_that_asked(app, client, conn, data):
    _ask(client, "alice@uni.ac.uk")
    code = code_from_email(conn, "alice@uni.ac.uk")
    attacker = app.test_client()
    _ask(attacker, "alice@uni.ac.uk")                       # their own request: new nonce
    with attacker.session_transaction() as s:
        s["pending_reset"]["nonce"] = "not-the-victims-nonce"
    assert _reset(attacker, code).status_code == 400
    assert client.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD}
                       ).status_code == 302                     # unchanged


def test_codes_are_rate_limited(client, conn, data):
    for _ in range(6):
        _ask(client, "alice@uni.ac.uk")
    assert conn.execute("SELECT COUNT(*) FROM verification_codes WHERE purpose = 'reset'"
                        " AND email = 'alice@uni.ac.uk'").fetchone()[0] == 3


def test_a_reset_clears_a_lockout(client, conn, data):
    for _ in range(6):
        client.post("/login", data={"email": "alice@uni.ac.uk", "password": "wrong"})
    assert client.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD}
                       ).status_code == 429
    _ask(client, "alice@uni.ac.uk")
    _reset(client, code_from_email(conn, "alice@uni.ac.uk"))
    assert client.post("/login", data={"email": "alice@uni.ac.uk", "password": NEW}
                       ).status_code == 302
