"""Login (with lockout and optional two-step sign-in), logout and registration
(confirmed with an emailed code)."""

import logging
import secrets

from flask import (Blueprint, flash, g, redirect, render_template, request, session,
                   url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from ..repositories import DepartmentRepository, SettingsRepository, UserRepository
from ..security import verify_totp
from ..validation import (ValidationError, parse_id_in, validate_email, validate_name,
                          validate_password, validate_university_id)
from . import account_service, now, start_user_session

bp = Blueprint("auth", __name__)
log = logging.getLogger("booking.auth")

GENERIC_FAILURE = "Email or password is incorrect."
# Checked against when the email is unknown, so every failed login takes about
# the same time (otherwise response time would reveal who has an account).
DUMMY_HASH = generate_password_hash("not-a-real-password-for-timing-only")


def _safe_next(target):
    """Only allow redirects to paths on this site (prevents open redirects)."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return None


def _after_login(user):
    default = (url_for("admin.bookings") if user["role"] == "admin"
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
        password_ok = check_password_hash(user["password_hash"] if usable else DUMMY_HASH,
                                          password)
        # Same message for unknown email and wrong password, so the form
        # cannot be used to discover who has an account.
        if not (usable and password_ok):
            log.warning("Failed login for %s from %s", email, request.remote_addr)
            flash(GENERIC_FAILURE, "error")
            return render_template("login.html", email=email), 401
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
    if not SettingsRepository(g.db).get_bool("registration_enabled"):
        return render_template("register_closed.html"), 403

    departments = DepartmentRepository(g.db).list()
    form = request.form if request.method == "POST" else {}
    if request.method == "POST":
        try:
            full_name = validate_name(form.get("full_name"))
            university_id = validate_university_id(form.get("university_id"))
            email = validate_email(form.get("email"))
            password = validate_password(form.get("password"), email, full_name)
            if password != form.get("confirm_password"):
                raise ValidationError("Passwords do not match.")
            department_id = parse_id_in(form.get("department_id"),
                                        {d["department_id"] for d in departments}, "Department")
            course = validate_name(form.get("course"), "Course", 120)
            if not form.get("privacy"):
                raise ValidationError("Please confirm you have read how your data is used.")
        except ValidationError as err:
            flash(str(err), "error")
            return render_template("register.html", form=form, departments=departments), 400
        # The details (including the password hash) wait in the database with the
        # emailed code; the browser's cookie only holds the email address.
        nonce = secrets.token_urlsafe(16)      # ties the emailed code to this browser
        session["pending_registration"] = {"email": email, "nonce": nonce}
        account_service().start_registration({
            "full_name": full_name, "university_id": university_id, "email": email,
            "department_id": department_id, "course": course,
            "password_hash": generate_password_hash(password), "nonce": nonce})
        return redirect(url_for("auth.register_verify"))
    return render_template("register.html", form=form, departments=departments)


@bp.route("/register/verify", methods=["GET", "POST"])
def register_verify():
    pending = session.get("pending_registration")
    if not pending:
        return redirect(url_for("auth.register"))
    if request.method == "POST":
        if request.form.get("resend"):
            account_service().resend_registration(pending["email"])
            flash("If a new code can be sent, it's on its way (at most 3 every 15 minutes).",
                  "success")
            return redirect(url_for("auth.register_verify"))
        try:
            user_id = account_service().complete_registration(
                pending["email"], request.form.get("code"), pending.get("nonce"))
        except ValidationError as err:
            flash(str(err), "error")
            return render_template("verify_code.html", email=pending["email"],
                                   action=url_for("auth.register_verify"),
                                   purpose="finish creating your account"), 400
        session.pop("pending_registration", None)
        start_user_session(UserRepository(g.db).get(user_id))
        flash("Account created. You can now book a space.", "success")
        return redirect(url_for("public.book"))
    return render_template("verify_code.html", email=pending["email"],
                           action=url_for("auth.register_verify"),
                           purpose="finish creating your account")
