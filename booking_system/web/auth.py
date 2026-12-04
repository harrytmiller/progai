"""Login with lockout and two-step sign-in, logout and registration
(confirmed with an emailed code)."""

import logging
import secrets
import sqlite3

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from ..db import transaction
from ..passwords import dummy_hash, hash_password, verify_password
from ..permissions import is_admin
from ..repositories import SettingsRepository, UserRepository
from ..security import epoch_ms, matching_totp_step
from ..services.password_reset import complete_reset, enqueue_reset
from ..validation import (
    ValidationError,
    parse_role,
    validate_email,
    validate_institutional_id,
    validate_password,
)
from . import (
    account_service,
    authenticator_time,
    safe_redirect_target,
    start_user_session,
)

bp = Blueprint("auth", __name__)
log = logging.getLogger("booking.auth")

GENERIC_FAILURE = "Email or password is incorrect."
MFA_CHALLENGE_MS = 5 * 60_000


def _safe_next(target):
    """Only allow redirects to paths on this site (prevents open redirects)."""
    return safe_redirect_target(target)


def _after_login(user, target):
    if is_admin(user) and not user["mfa_enabled"]:
        return redirect(url_for("account.mfa"))
    default = (url_for("admin.bookings") if is_admin(user)
               else url_for("staff.index") if user["role"] == "staff" else url_for("public.book"))
    return redirect(target or default)


def _send_login_code(accounts, challenge):
    return accounts.send_code(
        challenge["email"], "login",
        "Enter this code in the browser where you signed in.",
        {"nonce": challenge["nonce"]}, request.remote_addr or "",
        signing_key=current_app.secret_key)


def _valid_challenge(user, challenge):
    return (user and not user["anonymised_at"] and not user["is_guest"]
            and user["session_version"] == challenge.get("version")
            and user["email"] == challenge.get("email")
            and bool(user["mfa_enabled"]) == challenge.get("authenticator")
            and challenge["expires_ms"] > epoch_ms())


def _too_many(minutes, email):
    log.warning("Login blocked for %s from %s (too many attempts)", email, request.remote_addr)
    flash(f"Too many attempts. Try again in {minutes} minute{'s' if minutes != 1 else ''}.",
          "error")
    return render_template("login.html", email=email), 429


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()[:254]
        password = request.form.get("password") or ""
        accounts = account_service()
        # Lockout check + provisional failure are recorded atomically, so a burst
        # of parallel guesses is counted one by one.
        locked, attempt_id = accounts.begin_login_attempt(email, request.remote_addr,
                                                          SettingsRepository(g.db))
        if locked:
            return _too_many(locked, email)
        user = UserRepository(g.db).get_by_email(email)
        usable = (user is not None and not user["is_guest"] and not user["anonymised_at"]
                  and user["password_hash"])
        # An unknown email is checked against a dummy hash, so every failed login
        # takes about the same time (response time can't reveal who has an account).
        password_ok, needs_rehash = verify_password(
            user["password_hash"] if usable else dummy_hash(), password)
        # Same message for unknown email and wrong password, so the form
        # cannot be used to discover who has an account.
        if not (usable and password_ok):
            log.warning("Failed login for %s from %s", email, request.remote_addr)
            flash(GENERIC_FAILURE, "error")
            return render_template("login.html", email=email), 401
        if needs_rehash and not UserRepository(g.db).rehash_password(
                user["user_id"], hash_password(password), expected_hash=user["password_hash"]):
            flash(GENERIC_FAILURE, "error")
            return render_template("login.html", email=email), 401
        # A valid password doesn't reset failures. Only a completed sign-in does.
        accounts.attempts.discard(attempt_id)
        challenge = {"user_id": user["user_id"], "version": user["session_version"],
                     "email": user["email"], "authenticator": bool(user["mfa_enabled"]),
                     "nonce": secrets.token_urlsafe(16),
                     "expires_ms": epoch_ms() + MFA_CHALLENGE_MS,
                     "next": _safe_next(request.args.get("next"))}
        session.clear()
        session["pending_mfa"] = challenge
        if not challenge["authenticator"] and not _send_login_code(accounts, challenge):
            flash("The email limit has been reached. Wait before requesting another code.", "error")
        return redirect(url_for("auth.login_mfa"))
    return render_template("login.html", email="")


@bp.route("/login/mfa", methods=["GET", "POST"])
def login_mfa():
    challenge = session.get("pending_mfa")
    users = UserRepository(g.db)
    user = users.get(challenge["user_id"]) if challenge else None
    if not challenge or not _valid_challenge(user, challenge):
        session.pop("pending_mfa", None)
        return redirect(url_for("auth.login"))
    authenticator = challenge["authenticator"]
    if request.method == "POST":
        accounts = account_service()
        if request.form.get("resend") and not authenticator:
            if _send_login_code(accounts, challenge):
                flash("A new sign-in code is on its way.", "success")
            else:
                flash("The email limit has been reached. Wait before requesting another code.",
                      "error")
            return redirect(url_for("auth.login_mfa"))
        locked, attempt_id = accounts.begin_login_attempt(user["email"], request.remote_addr,
                                                          SettingsRepository(g.db))
        if locked:
            return _too_many(locked, user["email"])
        code = request.form.get("code")
        try:
            if not authenticator:
                row = accounts.verify_code(user["email"], "login", code,
                                           signing_key=current_app.secret_key,
                                           nonce=challenge["nonce"])
            with transaction(g.db):
                user = users.get(challenge["user_id"])
                if not _valid_challenge(user, challenge):
                    raise ValidationError("This sign-in has expired. Log in again.")
                if authenticator:
                    step = matching_totp_step(user["mfa_secret"], code,
                                              for_time=authenticator_time())
                    if step is None or not users.consume_mfa_step(
                            user["user_id"], challenge["version"], step):
                        raise ValidationError("Use the current code from your authenticator app.")
                else:
                    accounts.consume_code(row["code_id"])
                accounts.login_succeeded(attempt_id, user["user_id"])
        except ValidationError as err:
            flash(str(err), "error")
            return render_template("login_mfa.html", authenticator=authenticator), 401
        start_user_session(user)
        log.info("User %s logged in with two-step sign-in", user["user_id"])
        return _after_login(user, challenge["next"])
    return render_template("login_mfa.html", authenticator=authenticator)


@bp.route("/login/forgot", methods=["GET", "POST"])
def forgot_password():
    """Queue every valid address without looking up any account."""
    if request.method == "POST":
        try:
            email = validate_email(request.form.get("email"))
        except ValidationError as err:
            flash(str(err), "error")
            return redirect(url_for("auth.forgot_password"))
        nonce = secrets.token_urlsafe(16)          # ties the emailed code to this browser
        session["pending_reset"] = {"email": email, "nonce": nonce}
        _queue_reset(email, nonce)
        return redirect(url_for("auth.reset_password"))
    return render_template("forgot_password.html", recovery_available=_recovery_available())


def _recovery_available():
    """Is the reset queue configured on this server? Said the same way to
    everyone, so it reveals nothing about any account."""
    return current_app.extensions.get("password_reset_redis") is not None


def _queue_reset(email, nonce):
    enqueue_reset(current_app.extensions.get("password_reset_redis"), current_app.secret_key,
                  email, nonce, request.remote_addr or "")


@bp.route("/login/reset", methods=["GET", "POST"])
def reset_password():
    pending = session.get("pending_reset")
    if not pending:
        return redirect(url_for("auth.forgot_password"))
    if request.method == "POST":
        if request.form.get("resend"):
            _queue_reset(pending["email"], pending["nonce"])
            return redirect(url_for("auth.reset_password"))
        try:
            if request.form.get("password") != request.form.get("confirm_password"):
                raise ValidationError("Passwords do not match.")
            complete_reset(g.db, current_app.secret_key, current_app.config["BASE_URL"],
                           pending["email"], pending["nonce"], request.form.get("token"),
                           request.form.get("password"))
        except ValidationError as err:
            flash(str(err), "error")
            return render_template("reset_password.html", email=pending["email"],
                                   recovery_available=_recovery_available()), 400
        session.clear()
        flash("Your password was changed. Log in with the new one.", "success")
        return redirect(url_for("auth.login"))
    return render_template("reset_password.html", email=pending["email"],
                           recovery_available=_recovery_available())


@bp.route("/logout", methods=["POST"])
def logout():
    # Session cookies live in the browser, so a copied cookie would keep working
    # after logout. Bumping session_version makes every copy invalid.
    if g.user:
        UserRepository(g.db).bump_session_version(g.user["user_id"])
    session.clear()
    return redirect(url_for("public.home"))


@bp.route("/register", methods=["GET", "POST"])
def register():
    """Register with a university identity: role + student number / staff ID +
    university email, which must be one directory record. The name, course and
    department come from that record; the role is decided here, never sent by
    the browser as anything but 'student' or 'staff'."""
    if not SettingsRepository(g.db).get_bool("registration_enabled"):
        return render_template("register_closed.html"), 403
    form = request.form if request.method == "POST" else \
        ({"role": request.args["as"]} if request.args.get("as") in ("student", "staff") else {})
    if request.method == "POST":
        try:
            role = parse_role(form.get("role"))
            institutional_id = validate_institutional_id(form.get("institutional_id"))
            email = validate_email(form.get("email"))
            password = validate_password(form.get("password"), email)
            if password != form.get("confirm_password"):
                raise ValidationError("Passwords do not match.")
            if not form.get("privacy"):
                raise ValidationError("Please confirm you have read how your data is used.")
        except ValidationError as err:
            flash(str(err), "error")
            return render_template("register.html", form=form), 400
        # The details (including the password hash) wait in the database with the
        # emailed code; the browser's cookie only holds the email address.
        nonce = secrets.token_urlsafe(16)      # ties the emailed code to this browser
        session["pending_registration"] = {"email": email, "nonce": nonce}
        account_service().start_registration(role, institutional_id, email,
                                             hash_password(password), nonce,
                                             request.remote_addr or "")
        return redirect(url_for("auth.register_verify"))
    return render_template("register.html", form=form)


@bp.route("/register/invitation", methods=["GET", "POST"])
def accept_invitation():
    if not current_app.config["ADMIN_USER_INVITES_ENABLED"]:
        abort(404)
    form = request.form
    if request.method == "POST":
        try:
            email = validate_email(form.get("email"))
            password = validate_password(form.get("password"), email)
            if password != form.get("confirm_password"):
                raise ValidationError("Passwords do not match.")
            if not form.get("privacy"):
                raise ValidationError("Please confirm you have read how your data is used.")
            account_service().accept_invitation(email, form.get("code"), current_app.secret_key,
                                                hash_password(password))
        except ValidationError as err:
            flash(str(err), "error")
        except sqlite3.IntegrityError:
            flash("These details conflict with an existing account. Contact the Learning Resources team.",
                  "error")
        else:
            flash("Account created. Log in to continue.", "success")
            return redirect(url_for("auth.login"))
        return render_template("invitation.html", form=form), 400
    return render_template("invitation.html", form=form)


@bp.route("/register/verify", methods=["GET", "POST"])
def register_verify():
    pending = session.get("pending_registration")
    if not pending:
        return redirect(url_for("auth.register"))
    page = {"email": pending["email"], "action": url_for("auth.register_verify"),
            "purpose": "finish creating your account", "identity_check": True}
    if request.method == "POST":
        if request.form.get("resend"):
            account_service().resend_registration(pending["email"], request.remote_addr or "")
            flash("If a new code can be sent, it's on its way (at most 3 every 15 minutes).",
                  "success")
            return redirect(url_for("auth.register_verify"))
        try:
            user_id = account_service().complete_registration(
                pending["email"], request.form.get("code"), pending.get("nonce"))
        except ValidationError as err:
            flash(str(err), "error")
            return render_template("verify_code.html", **page), 400
        session.pop("pending_registration", None)
        start_user_session(UserRepository(g.db).get(user_id))
        flash("Account created. Any bookings you made as a guest are in My account.", "success")
        return redirect(url_for("public.book"))
    return render_template("verify_code.html", **page)
