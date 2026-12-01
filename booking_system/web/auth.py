"""Login (with lockout and optional two-step sign-in), logout and registration
(confirmed with an emailed code)."""

import logging
import secrets

from flask import (
    Blueprint,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from ..passwords import dummy_hash, hash_password, verify_password
from ..permissions import is_admin
from ..repositories import SettingsRepository, UserRepository
from ..security import verify_totp
from ..validation import (
    ValidationError,
    parse_role,
    validate_email,
    validate_institutional_id,
    validate_password,
)
from . import account_service, now, safe_redirect_target, start_user_session

bp = Blueprint("auth", __name__)
log = logging.getLogger("booking.auth")

GENERIC_FAILURE = "Email or password is incorrect."


def _safe_next(target):
    """Only allow redirects to paths on this site (prevents open redirects)."""
    return safe_redirect_target(target)


def _after_login(user):
    default = (url_for("admin.bookings") if is_admin(user)
               else url_for("staff.index") if user["role"] == "staff" else url_for("public.book"))
    return redirect(_safe_next(request.args.get("next")) or default)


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
        if needs_rehash:     # an older hash: upgrade it to Argon2id now we know the password
            UserRepository(g.db).rehash_password(user["user_id"], hash_password(password))
        if user["mfa_enabled"]:
            # Not a successful login yet: the attempt stays counted as a failure
            # until the two-step code is right, so the code step is rate-limited too.
            session.clear()
            session["mfa_user_id"] = user["user_id"]
            session["mfa_next"] = _safe_next(request.args.get("next"))
            return redirect(url_for("auth.login_mfa"))
        accounts.login_succeeded(attempt_id, user["user_id"])
        start_user_session(user)
        log.info("User %s logged in", user["user_id"])
        return _after_login(user)
    return render_template("login.html", email="")


@bp.route("/login/mfa", methods=["GET", "POST"])
def login_mfa():
    user_id = session.get("mfa_user_id")
    user = UserRepository(g.db).get(user_id) if user_id else None
    if user is None:
        return redirect(url_for("auth.login"))
    if request.method == "POST":
        accounts = account_service()
        locked, attempt_id = accounts.begin_login_attempt(user["email"], request.remote_addr,
                                                          SettingsRepository(g.db))
        if locked:
            return _too_many(locked, user["email"])
        if not verify_totp(user["mfa_secret"], request.form.get("code"),
                           for_time=now().timestamp()):
            flash("That code didn't work. Use the current code from your authenticator app.",
                  "error")
            return render_template("login_mfa.html"), 401
        accounts.login_succeeded(attempt_id, user["user_id"])
        target = session.get("mfa_next")
        start_user_session(user)
        log.info("User %s logged in with two-step sign-in", user["user_id"])
        return redirect(target or url_for("public.book"))
    return render_template("login_mfa.html")


@bp.route("/login/forgot", methods=["GET", "POST"])
def forgot_password():
    """Ask for a code to reset a forgotten password (the same answer whether or
    not the address has an account)."""
    if request.method == "POST":
        try:
            email = validate_email(request.form.get("email"))
        except ValidationError as err:
            flash(str(err), "error")
            return render_template("forgot_password.html"), 400
        nonce = secrets.token_urlsafe(16)          # ties the emailed code to this browser
        session["pending_reset"] = {"email": email, "nonce": nonce}
        account_service().start_password_reset(email, nonce, request.remote_addr or "")
        return redirect(url_for("auth.reset_password"))
    return render_template("forgot_password.html")


@bp.route("/login/reset", methods=["GET", "POST"])
def reset_password():
    pending = session.get("pending_reset")
    if not pending:
        return redirect(url_for("auth.forgot_password"))
    if request.method == "POST":
        if request.form.get("resend"):
            account_service().start_password_reset(pending["email"], pending["nonce"],
                                                   request.remote_addr or "")
            flash("If a new code can be sent, it's on its way (at most 3 every 15 minutes).",
                  "success")
            return redirect(url_for("auth.reset_password"))
        try:
            if request.form.get("password") != request.form.get("confirm_password"):
                raise ValidationError("Passwords do not match.")
            account_service().complete_password_reset(
                pending["email"], request.form.get("code"), pending["nonce"],
                request.form.get("password"))
        except ValidationError as err:
            flash(str(err), "error")
            return render_template("reset_password.html", email=pending["email"]), 400
        session.pop("pending_reset", None)
        flash("Your password was changed. Log in with the new one.", "success")
        return redirect(url_for("auth.login"))
    return render_template("reset_password.html", email=pending["email"])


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
