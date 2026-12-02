import pytest

from booking_system.repositories import DirectoryRepository, UserRepository, VerificationCodeRepository
from booking_system.services.mail import deliver_pending

from .conftest import STRONG, code_from_email, latest_email
from .test_admin_access import admin_client


ACTIVATE = "/register/invitation"


def record(conn, role):
    key, email = "INV0001", "invitee@uni.ac.uk"
    DirectoryRepository(conn).add(role, key, email, "Invited Person")
    return key, email, f"/admin/records/{role}/{key}"


def form(email, code):
    return {"email": email, "code": code, "password": STRONG,
            "confirm_password": STRONG, "privacy": "1"}


@pytest.mark.parametrize("role", ["student", "staff"])
def test_invite_and_activate(app, conn, role):
    key, email, detail = record(conn, role)
    admin = admin_client(app)
    recipient = app.test_client()
    assert b"Send invitation" in admin.get(detail).data
    assert recipient.post(detail + "/invite").status_code == 302
    assert latest_email(conn, email) is None
    assert admin.post(detail + "/invite").location == detail
    message = latest_email(conn, email)
    assert message["subject"] == "Your Campus Resource Booking invitation"
    assert app.config["BASE_URL"].rstrip("/") + ACTIVATE in message["body"]
    assert b"Accept your invitation" in recipient.get(ACTIVATE).data
    payload = form(email, code_from_email(conn, email))
    assert recipient.post(ACTIVATE, data=payload).location == "/login"
    account = UserRepository(conn).get_by_identity(role, key)
    assert account["role"] == role and not account["is_guest"]
    assert b"Invited Person" in admin.get("/admin/users").data
    assert b"Send invitation" not in admin.get(detail).data
    assert VerificationCodeRepository(conn).active(email, "invite", "") is None
    assert recipient.post(ACTIVATE, data=payload).status_code == 400


def test_resend_expiry_and_disabled_invites(app, conn, clock, monkeypatch, capsys):
    _, email, detail = record(conn, "student")
    admin = admin_client(app)
    recipient = app.test_client()
    monkeypatch.setattr("booking_system.services.accounts.new_code", lambda: "513821")
    admin.post(detail + "/invite")
    monkeypatch.setattr("booking_system.services.accounts.new_code", lambda: "926371")
    admin.post(detail + "/invite")
    assert recipient.post(ACTIVATE, data=form(email, "513821")).status_code == 400
    latest = form(email, "926371")

    app.config["ADMIN_USER_INVITES_ENABLED"] = False
    assert b"Send invitation" not in admin.get(detail).data
    assert admin.post(detail + "/invite").status_code == 404
    assert recipient.post(ACTIVATE, data=latest).status_code == 404
    app.config["ADMIN_USER_INVITES_ENABLED"] = True

    clock.advance(hours=23, minutes=59)
    deliver_pending(conn, {**app.config, "MAIL_BACKEND": "console"})
    assert "Your Campus Resource Booking invitation" in capsys.readouterr().out
    clock.advance(minutes=1)
    assert recipient.post(ACTIVATE, data=latest).status_code == 400
    assert UserRepository(conn).get_by_email(email) is None
