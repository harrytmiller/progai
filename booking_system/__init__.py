"""Campus Learning Resource Booking System - Flask application factory."""

import os
import secrets
from datetime import datetime
from pathlib import Path

from flask import Flask, abort, g, request, session

from .db import connect, init_db
from .repositories import SettingsRepository, UserRepository

BASE_DIR = Path(__file__).resolve().parent.parent


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        DATABASE=os.environ.get("BOOKING_DB", str(BASE_DIR / "bookings.db")),
        CSRF_ENABLED=True,
        CLOCK=datetime.now,  # tests swap this for a fixed time
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )
    if config:
        app.config.update(config)

    with app.app_context():
        conn = connect(app.config["DATABASE"])
        init_db(conn)
        conn.close()

    @app.before_request
    def load_request_state():
        g.db = connect(app.config["DATABASE"])
        g.user = None
        if "user_id" in session:
            g.user = UserRepository(g.db).get(session["user_id"])
            if g.user is None:
                session.clear()
        if request.method == "POST" and app.config["CSRF_ENABLED"]:
            sent = request.form.get("csrf_token", "")
            if not sent or not secrets.compare_digest(sent, session.get("csrf_token", "")):
                abort(400, "Your form expired. Go back, refresh the page and try again.")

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

        def registration_open():
            return SettingsRepository(g.db).get_bool("registration_enabled")

        return {"csrf_token": csrf_token, "current_user": g.get("user"),
                "registration_open": registration_open}

    @app.template_filter("nice_date")
    def nice_date(value):
        try:
            return datetime.strptime(value, "%Y-%m-%d").strftime("%a %d %b %Y")
        except (TypeError, ValueError):
            return value

    @app.template_filter("pct")
    def pct(value):
        return f"{value * 100:.0f}%"

    from .web import account, admin, auth, public
    app.register_blueprint(public.bp)
    app.register_blueprint(auth.bp)
    app.register_blueprint(admin.bp)
    app.register_blueprint(account.bp)

    from flask import render_template

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    def error_page(err):
        return render_template("error.html", error=err), err.code

    return app
