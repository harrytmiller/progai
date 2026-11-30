"""Campus Learning Resource Booking System - Flask application factory."""

import logging
import os
import secrets
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, abort, g, request, session

from .db import connect, init_db
from .services.housekeeping import Housekeeping
from .services.mail import deliver_pending
from .errors import configure_logging, new_request_id, register_error_handlers
from .repositories import NotificationRepository, SettingsRepository, UserRepository

BASE_DIR = Path(__file__).resolve().parent.parent
log = logging.getLogger("booking")

CONTENT_SECURITY_POLICY = ("default-src 'self'; script-src 'self'; style-src 'self'; "
                           "img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; "
                           "base-uri 'self'; object-src 'none'")


def debug_enabled():
    """Debug mode only when FLASK_DEBUG=1 is set explicitly."""
    return os.environ.get("FLASK_DEBUG", "").strip().lower() in ("1", "true", "yes")


def _secret_key(path):
    """SECRET_KEY from the environment, or a random key generated once and kept
    in instance/secret_key, so restarting the server doesn't log everyone out."""
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    path = Path(path)
    if path.exists():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(32)
    path.write_text(key)
    return key


def _maybe_housekeep(app):
    """Run housekeeping from a normal request at most every few minutes, so the
    prototype needs no scheduler. Failures are logged, never shown to users."""
    job = Housekeeping(g.db, app.config["CLOCK"], app.config["BASE_URL"])
    try:
        if job.due(app.config["HOUSEKEEPING_INTERVAL_MINUTES"]):
            job.run()
    except Exception:
        log.exception("Housekeeping failed")


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(
        DATABASE=os.environ.get("BOOKING_DB", str(BASE_DIR / "bookings.db")),
        SECRET_KEY_FILE=str(BASE_DIR / "instance" / "secret_key"),
        CSRF_ENABLED=True,
        CLOCK=datetime.now,  # tests swap this for a fixed time
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        LOG_FILE=os.environ.get("BOOKING_LOG", str(BASE_DIR / "logs" / "app.log")),
        BASE_URL=os.environ.get("BASE_URL", "http://127.0.0.1:5000"),  # used in email links
        MAIL_BACKEND=os.environ.get("MAIL_BACKEND", "console"),   # console | smtp
        MAIL_SENDER=os.environ.get("MAIL_SENDER", "bookings@uni.example"),
        SMTP_HOST=os.environ.get("SMTP_HOST", "localhost"),
        SMTP_PORT=int(os.environ.get("SMTP_PORT", "25")),
        SMTP_USER=os.environ.get("SMTP_USER"),
        SMTP_PASSWORD=os.environ.get("SMTP_PASSWORD"),
        SMTP_STARTTLS=os.environ.get("SMTP_STARTTLS") == "1",
        DELIVER_EMAIL_AFTER_REQUEST=True,
        HOUSEKEEPING_ON_REQUEST=True,       # run housekeeping at most every few minutes
        HOUSEKEEPING_INTERVAL_MINUTES=5,
    )
    if config:
        app.config.update(config)
    if not app.config.get("SECRET_KEY"):
        app.config["SECRET_KEY"] = _secret_key(app.config["SECRET_KEY_FILE"])

    configure_logging(app)
    conn = connect(app.config["DATABASE"])
    try:
        init_db(conn)
    finally:
        conn.close()

    @app.before_request
    def load_request_state():
        g.request_id = new_request_id()
        if request.endpoint == "static":
            return None
        g.db = connect(app.config["DATABASE"])
        g.user = None
        if "user_id" in session:
            user = UserRepository(g.db).get(session["user_id"])
            # A changed password, role or MFA setting bumps session_version,
            # which ends every other session for that person.
            if (user is None or user["anonymised_at"]
                    or session.get("session_version") != user["session_version"]):
                session.clear()
            else:
                g.user = user
        if request.method == "POST" and app.config["CSRF_ENABLED"]:
            sent = request.form.get("csrf_token", "")
            if not sent or not secrets.compare_digest(sent, session.get("csrf_token", "")):
                abort(400, "Your form expired. Go back, refresh the page and try again.")
        if app.config["HOUSEKEEPING_ON_REQUEST"]:
            _maybe_housekeep(app)
        return None

    @app.after_request
    def deliver_email(response):
        """Send emails queued by this request (after its transaction committed)."""
        db = g.get("db")
        if db is not None and app.config["DELIVER_EMAIL_AFTER_REQUEST"]:
            try:
                deliver_pending(db, app.config)
            except Exception:  # never let email break the page
                log.exception("Email delivery failed")
        return response

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if g.get("user"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.teardown_request
    def close_db(exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @app.context_processor
    def template_helpers():
        def csrf_token():
            if "csrf_token" not in session:
                session["csrf_token"] = secrets.token_hex(16)
            return session["csrf_token"]

        def form_token():
            """A fresh one-time token per form render (stops duplicate submits)."""
            return secrets.token_urlsafe(16)

        def registration_open():
            return SettingsRepository(g.db).get_bool("registration_enabled")

        def unread_notifications():
            user = g.get("user")
            return NotificationRepository(g.db).unread_count(user["user_id"]) if user else 0

        return {"csrf_token": csrf_token, "form_token": form_token,
                "current_user": g.get("user"), "registration_open": registration_open,
                "unread_notifications": unread_notifications}

    @app.template_filter("nice_date")
    def nice_date(value):
        try:
            return datetime.strptime(value, "%Y-%m-%d").strftime("%a %d %b %Y")
        except (TypeError, ValueError):
            return value

    @app.template_filter("pct")
    def pct(value):
        return f"{value * 100:.0f}%"

    @app.context_processor
    def permission_helpers():
        from .permissions import can
        return {"can": lambda permission: can(g.get("user"), permission)}

    @app.cli.command("housekeeping")
    def housekeeping_command():
        """Mark no-shows, send reminders, expire the waiting list, apply data retention."""
        db = connect(app.config["DATABASE"])
        try:
            summary = Housekeeping(db, app.config["CLOCK"], app.config["BASE_URL"]).run()
            sent = deliver_pending(db, app.config)
        finally:
            db.close()
        print(f"Housekeeping: {summary}, emails sent: {sent}")

    from .web import account, admin, auth, public, staff
    app.register_blueprint(public.bp)
    app.register_blueprint(auth.bp)
    app.register_blueprint(admin.bp)
    app.register_blueprint(account.bp)
    app.register_blueprint(staff.bp)
    register_error_handlers(app)
    return app
