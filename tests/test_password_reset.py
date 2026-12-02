"""Password recovery request, asynchronous delivery and one-time redemption."""

import re

import fakeredis
import pytest

from booking_system.repositories import EmailRepository, PasswordResetRepository, UserRepository
from booking_system.security import epoch_ms, outbox_cipher, secret_digest, totp
from booking_system.services.mail import deliver_pending
from booking_system.services.password_reset import STREAM, ensure_group, process_requests

from .conftest import PASSWORD
from .test_auth import enable_mfa
from .test_features import FakeSMTP

EMAIL = "alice@uni.ac.uk"
NEW = "Brand-new-pass-2026"


@pytest.fixture
def queue(app):
    client = fakeredis.FakeRedis(decode_responses=True)
    ensure_group(client)
    app.extensions["password_reset_redis"] = client
    return client


def _ask(client, email=EMAIL, ip=None):
    return client.post("/login/forgot", data={"email": email},
                       environ_overrides={"REMOTE_ADDR": ip} if ip else None)


def _reset(client, token, password=NEW, confirm=None):
    return client.post("/login/reset", data={
        "token": token, "password": password, "confirm_password": confirm or password})


def _token(app, queue, conn):
    assert process_requests(queue, conn, app.secret_key, "test") == 1
    row = conn.execute("SELECT body, encrypted FROM notification_logs"
                       " WHERE notification_type = 'password_reset' ORDER BY log_id DESC"
                       " LIMIT 1").fetchone()
    assert row["encrypted"]
    body = outbox_cipher(app.secret_key).decrypt(row["body"].encode()).decode()
    token = re.search(r"Reset token: ([A-Za-z0-9_-]{43})\b", body).group(1)
    assert token not in row["body"]
    return token


def test_the_login_page_links_to_a_reset(client, data):
    assert "/login/forgot" in client.get("/login").get_data(as_text=True)


def test_request_has_a_uniform_response_and_never_opens_sqlite(client, queue, monkeypatch):
    def forbidden(*args):
        raise AssertionError("A reset request tried to open SQLite")

    with monkeypatch.context() as patch:
        patch.setattr("booking_system.connect", forbidden)
        known = _ask(client)
        unknown = _ask(client, "nobody@uni.ac.uk")
        resend = client.post("/login/reset", data={"resend": "1"})
    assert {r.status_code for r in (known, unknown, resend)} == {302}
    assert {r.location for r in (known, unknown, resend)} == {"/login/reset"}
    assert queue.xlen(STREAM) == 3
    assert "If <strong>nobody@uni.ac.uk</strong> belongs to an account" in (
        client.get("/login/reset").get_data(as_text=True))


def test_only_eligible_accounts_receive_email(app, client, queue, conn, data):
    UserRepository(conn).create("7654321", "Gina Guest", "gina@uni.ac.uk", "", is_guest=True,
                                student_number="7654321", verified_at="x")
    _ask(client, "gina@uni.ac.uk")
    _ask(client, "nobody@uni.ac.uk")
    assert process_requests(queue, conn, app.secret_key, "test") == 2
    assert conn.execute("SELECT COUNT(*) FROM password_reset_tokens").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM notification_logs"
                        " WHERE notification_type = 'password_reset'").fetchone()[0] == 0


def test_reset_ends_other_sessions_and_revokes_all_tokens(app, client, queue, conn):
    other = app.test_client()
    other.post("/login", data={"email": EMAIL, "password": PASSWORD})
    assert other.get("/account/").status_code == 200
    _ask(other)
    other_token = _token(app, queue, conn)
    _ask(client)
    token = _token(app, queue, conn)
    assert conn.execute("SELECT COUNT(*) FROM password_reset_tokens").fetchone()[0] == 2
    assert _reset(client, token).location == "/login"
    assert conn.execute("SELECT COUNT(*) FROM password_reset_tokens").fetchone()[0] == 0
    assert other.get("/account/").status_code == 302
    assert _reset(other, other_token).status_code in (302, 400)
    assert client.post("/login", data={"email": EMAIL, "password": PASSWORD}).status_code == 401
    assert client.post("/login", data={"email": EMAIL, "password": NEW}).status_code == 302
    assert conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action = 'password_reset'"
                        ).fetchone()[0] == 1


def test_token_storage_and_browser_binding(app, client, queue, conn):
    _ask(client)
    token = _token(app, queue, conn)
    stored = conn.execute("SELECT token_hash FROM password_reset_tokens").fetchone()[0]
    assert stored == secret_digest(app.secret_key, "reset-token", token)
    other = app.test_client()
    _ask(other)
    assert _reset(other, token).status_code == 400
    assert _reset(client, "0" * 43).status_code == 400
    assert _reset(client, token, password="short").status_code == 400
    assert _reset(client, token, confirm="Something-else-2026").status_code == 400
    assert _reset(client, token).status_code == 302
    assert _reset(client, token).status_code == 302
    assert process_requests(queue, conn, app.secret_key, "test") == 1
    assert conn.execute("SELECT COUNT(*) FROM password_reset_tokens").fetchone()[0] == 0


def test_email_and_ip_are_independently_rate_limited(client, queue):
    for _ in range(12):
        _ask(client)
    assert queue.xlen(STREAM) == 3
    assert _ask(client, "nobody@uni.ac.uk").status_code == 302
    assert queue.xlen(STREAM) == 3
    for i in range(11):
        _ask(client, f"another{i}@uni.ac.uk", ip="192.0.2.1")
    assert queue.xlen(STREAM) == 13
    assert all(0 < queue.pttl(key) <= 3_600_000 for key in queue.scan_iter("campus:reset:*"))


def test_a_reset_clears_a_lockout(client, app, queue, conn):
    for _ in range(6):
        client.post("/login", data={"email": EMAIL, "password": "wrong"})
    assert client.post("/login", data={"email": EMAIL, "password": PASSWORD}).status_code == 429
    _ask(client)
    _reset(client, _token(app, queue, conn))
    assert client.post("/login", data={"email": EMAIL, "password": NEW}).status_code == 302


def test_mfa_challenge_is_invalidated_after_password_reset(app, client, queue, conn, data, clock):
    login = app.test_client()
    login.post("/login", data={"email": EMAIL, "password": PASSWORD})
    secret = enable_mfa(login, conn, data["alice"], clock)
    pending = app.test_client()
    assert pending.post("/login", data={"email": EMAIL, "password": PASSWORD}).location.endswith(
        "/login/mfa")
    _ask(client)
    _reset(client, _token(app, queue, conn))
    code = totp(secret, for_time=clock().timestamp())
    assert pending.post("/login/mfa", data={"code": code}).location == "/login"
    assert pending.get("/account/").status_code == 302
    assert UserRepository(conn).get(data["alice"])["mfa_enabled"]


def test_reset_mail_retries_and_scrubs_the_delivered_token(app, client, queue, conn, monkeypatch):
    _ask(client)
    token = _token(app, queue, conn)
    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    FakeSMTP.sent, FakeSMTP.fail = [], True
    config = {**app.config, "MAIL_BACKEND": "smtp", "SMTP_SECURE": "starttls"}
    assert deliver_pending(conn, config) == 0
    assert conn.execute("SELECT status FROM notification_logs").fetchone()[0] == "retry_pending"
    FakeSMTP.fail = False
    conn.execute("UPDATE notification_logs SET attempted_at = '2000-01-01T00:00:00Z'")
    assert deliver_pending(conn, config) == 1
    assert token in FakeSMTP.sent[0].get_body().get_content()
    assert conn.execute("SELECT body FROM notification_logs").fetchone()[0] == ""


def test_expired_tokens_are_deleted_and_queued_mail_is_scrubbed(app, client, queue, conn):
    _ask(client)
    token = _token(app, queue, conn)
    conn.execute("UPDATE password_reset_tokens SET expires_ms = 0")
    assert _reset(client, token).status_code == 400
    assert PasswordResetRepository(conn).delete_expired(epoch_ms()) == 1
    assert tuple(conn.execute("SELECT status, body FROM notification_logs").fetchone()) == (
        "failed", "")


def test_admin_outbox_shows_delivery_metadata_without_email_contents(client, login, conn):
    EmailRepository(conn).queue(EMAIL, "Test verification email", "Unlisted body", "register_code")
    login("admin@uni.ac.uk")
    html = client.get("/admin/outbox").get_data(as_text=True)
    assert "Test verification email" in html
    assert "Unlisted body" not in html
