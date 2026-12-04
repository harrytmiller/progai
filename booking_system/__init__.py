"""Campus Learning Resource Booking System - Flask application factory."""

import ipaddress
import logging
import os
import secrets
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import click
from dotenv import load_dotenv
from flask import Flask, abort, g, request, session
from werkzeug.exceptions import TooManyRequests

from .calendar import google_calendar_url, has_calendar
from .context import request_id_var
from .db import CATEGORY_LABELS, SPECIALIST_DEVICE_TYPES, connect, init_db, transaction
from .errors import configure_logging, new_request_id, register_error_handlers
from .permissions import configure_admins, is_admin, parse_admin_emails
from .ratelimit import RateLimiter, client_key
from .repositories import (
    EmailRepository,
    NotificationRepository,
    SettingsRepository,
    UserRepository,
)
from .secret_file import private_key
from .services.common import DESK_HOURS, ROOM_HOURS
from .services.housekeeping import Housekeeping
from .services.mail import deliver_pending
from .services.password_reset import redis_client, run_worker
from .services.scheduler import run_scheduled_checks
from .timeutil import institution_tz_name, make_clock, utc_stamp, utc_text_to_local

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"
log = logging.getLogger("booking")

CONTENT_SECURITY_POLICY = ("default-src 'self'; script-src 'self'; style-src 'self'; "
                           "img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; "
                           "base-uri 'self'; object-src 'none'")


def load_env_file(path=None):
    """Read settings from the .env file next to the app (KEY=value lines, see
    .env.example). A variable already set in the real environment wins over
    the file. Only a real start-up reads it: create_app() with no test config."""
    path = Path(path or ENV_FILE)
    if path.is_file():       # utf-8-sig: a .env saved by Windows Notepad may start with a BOM
        load_dotenv(path, override=False, encoding="utf-8-sig")
        return True
    return False


def database_path():
    """BOOKING_DB, or bookings.db in the project folder. A relative BOOKING_DB is
    inside the project folder too, so the app and seed.py use the same file
    wherever they are started from."""
    path = Path(os.environ.get("BOOKING_DB") or "bookings.db")
    return path if path.is_absolute() else BASE_DIR / path


def _log_path():
    """BOOKING_LOG ("" = no log file), or logs/app.log in the project folder."""
    value = os.environ.get("BOOKING_LOG")
    if value == "":
        return ""
    path = Path(value or "logs/app.log")
    return str(path if path.is_absolute() else BASE_DIR / path)


def debug_enabled():
    """Debug mode only when FLASK_DEBUG=1 is set explicitly."""
    return os.environ.get("FLASK_DEBUG", "").strip().lower() in ("1", "true", "yes")


def _secret_key(path):
    """SECRET_KEY from the environment, or a random key generated once and kept
    in instance/secret_key, so restarting the server doesn't log everyone out."""
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    return private_key(Path(path))


def _maybe_housekeep(app):
    """Run housekeeping from a normal request at most every few minutes, so the
    prototype needs no scheduler. Failures are logged, never shown to users."""
    job = Housekeeping(g.db, app.config["CLOCK"], app.config["BASE_URL"])
    try:
        if job.due(app.config["HOUSEKEEPING_INTERVAL_MINUTES"]):
            run_scheduled_checks(g.db, app.config["CLOCK"], app.config["BASE_URL"],
                                 trigger="request")
    except Exception:
        log.exception("Housekeeping failed")


ENVIRONMENTS = ("development", "test", "production")


def _smtp_secure():
    """SMTP_SECURE: ssl (implicit TLS, port 465), starttls, or none. The older
    SMTP_STARTTLS=1 still means starttls."""
    value = (os.environ.get("SMTP_SECURE") or "").strip().lower()
    if value in ("ssl", "tls_implicit", "implicit"):
        return "ssl"
    if value in ("starttls", "1", "true", "yes") or os.environ.get("SMTP_STARTTLS") == "1":
        return "starttls"
    return "none"


def _check_production(app):
    """Refuse to start in production with settings that are only safe for a demo."""
    problems = []
    key = app.config.get("SECRET_KEY") or os.environ.get("SECRET_KEY") or ""
    if len(key) < 32 or len(set(key)) < 12:
        problems.append("SECRET_KEY must be a randomly generated value of at least 32 characters")
    if app.config["MAIL_BACKEND"] != "smtp":
        problems.append("MAIL_BACKEND must be 'smtp' (the console backend only logs emails)")
    if app.config["SMTP_SECURE"] not in {"ssl", "starttls"}:
        problems.append("SMTP_SECURE must be ssl or starttls")
    if not app.config["SESSION_COOKIE_SECURE"]:
        problems.append("SESSION_COOKIE_SECURE=1 is required (HTTPS only)")
    try:
        base = urlsplit(app.config["BASE_URL"])
        https = (base.scheme == "https" and base.hostname and base.username is None
                 and not base.query and not base.fragment and base.port != 0)
    except ValueError:
        https = False
    if not https:
        problems.append("APP_BASE_URL must be an HTTPS URL")
    if app.debug or debug_enabled():
        problems.append("FLASK_DEBUG must be off")
    if not app.config["CSRF_ENABLED"]:
        problems.append("CSRF protection must be enabled")
    if not app.config["RESET_REDIS_URL"]:
        problems.append("RESET_REDIS_URL must be set for password recovery")
    if problems:
        raise RuntimeError("Unsafe production configuration: " + "; ".join(problems))


def create_app(config=None):
    if config is None:          # a real start-up (tests pass their own config)
        load_env_file()
    app = Flask(__name__)
    app.config.update(
        APP_ENV=os.environ.get("APP_ENV", "development"),
        # Who can open the admin pages: members of staff whose email is listed
        # here (comma-separated), on an account linked to their staff record.
        ADMIN_EMAILS=os.environ.get("ADMIN_EMAILS", ""),
        ADMIN_USER_INVITES_ENABLED=os.environ.get("ADMIN_USER_INVITES_ENABLED", "1") == "1",
        DATABASE=str(database_path()),
        SECRET_KEY_FILE=str(BASE_DIR / "instance" / "secret_key"),
        CSRF_ENABLED=True,
        INSTITUTION_TZ=institution_tz_name(),
        CLOCK=None,          # the institution's local time; tests swap in a fixed clock
        # Behind a reverse proxy, how many proxies to trust for the client address
        # (rate limits are per client). 0 = never trust X-Forwarded-For.
        TRUST_PROXY_HOPS=int(os.environ.get("TRUST_PROXY_HOPS", "0")),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        LOG_FILE=_log_path(),
        # Links in emails and calendar files (APP_BASE_URL, or the older BASE_URL)
        BASE_URL=os.environ.get("APP_BASE_URL") or os.environ.get("BASE_URL",
                                                                  "http://127.0.0.1:5000"),
        MAIL_BACKEND=os.environ.get("MAIL_BACKEND", "console"),   # console | smtp
        MAIL_SENDER=os.environ.get("SMTP_FROM") or os.environ.get("MAIL_SENDER",
                                                                  "bookings@uni.example"),
        SMTP_HOST=os.environ.get("SMTP_HOST", "localhost"),
        SMTP_PORT=int(os.environ.get("SMTP_PORT", "25")),
        SMTP_USER=os.environ.get("SMTP_USER"),
        SMTP_PASSWORD=os.environ.get("SMTP_PASSWORD"),
        SMTP_SECURE=_smtp_secure(),
        RESET_REDIS_URL=os.environ.get("RESET_REDIS_URL", ""),
        # Shown on public pages only when set (never invented): see docs/DEPLOYMENT_GUIDE.md
        SUPPORT_CONTACT=os.environ.get("SUPPORT_CONTACT", "").strip(),
        DATA_CONTROLLER=os.environ.get("DATA_CONTROLLER", "").strip(),
        DPO_CONTACT=os.environ.get("DPO_CONTACT", "").strip(),
        DELIVER_EMAIL_AFTER_REQUEST=True,
        HOUSEKEEPING_ON_REQUEST=True,       # run housekeeping at most every few minutes
        HOUSEKEEPING_INTERVAL_MINUTES=5,
        # General limit per client address (ratelimit.py); 0 switches it off
        RATE_LIMIT_REQUESTS=int(os.environ.get("RATE_LIMIT_REQUESTS", "300")),
        RATE_LIMIT_WRITES=int(os.environ.get("RATE_LIMIT_WRITES", "60")),
        RATE_LIMIT_WINDOW=int(os.environ.get("RATE_LIMIT_WINDOW", "60")),
        # Who may read /healthz: these networks, or a request carrying
        # "Authorization: Bearer <HEALTH_TOKEN>". Everyone else gets a 404.
        HEALTH_ALLOWED_NETWORKS=os.environ.get("HEALTH_ALLOWED_NETWORKS",
                                               "127.0.0.1/32,::1/128"),
        HEALTH_TOKEN=os.environ.get("HEALTH_TOKEN", ""),
    )
    if config:
        app.config.update(config)
    if app.config["APP_ENV"] not in ENVIRONMENTS:
        raise RuntimeError(f"APP_ENV must be one of {', '.join(ENVIRONMENTS)}")
    try:
        app.config["ADMIN_EMAILS"] = parse_admin_emails(app.config["ADMIN_EMAILS"])
    except ValueError as err:
        raise RuntimeError(f"ADMIN_EMAILS: {err}") from None
    configure_admins(app.config["ADMIN_EMAILS"])
    try:
        app.config["HEALTH_NETWORKS"] = tuple(
            ipaddress.ip_network(item.strip(), strict=False)
            for item in str(app.config["HEALTH_ALLOWED_NETWORKS"]).replace(";", ",").split(",")
            if item.strip())
    except ValueError as err:
        raise RuntimeError(f"HEALTH_ALLOWED_NETWORKS: {err}") from None
    if app.config["HEALTH_TOKEN"] and len(app.config["HEALTH_TOKEN"]) < 32:
        raise RuntimeError("HEALTH_TOKEN must be a random value of at least 32 characters")
    app.extensions["rate_limiter"] = RateLimiter()
    if app.config["APP_ENV"] == "production":
        _check_production(app)
        app.config["DELIVER_EMAIL_AFTER_REQUEST"] = False
    if app.config["TRUST_PROXY_HOPS"]:
        from werkzeug.middleware.proxy_fix import ProxyFix
        hops = app.config["TRUST_PROXY_HOPS"]
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=hops)
    if app.config["CLOCK"] is None:
        app.config["CLOCK"] = make_clock(app.config["INSTITUTION_TZ"])
    if not app.config.get("SECRET_KEY"):
        app.config["SECRET_KEY"] = _secret_key(app.config["SECRET_KEY_FILE"])
    redis_url = app.config["RESET_REDIS_URL"]
    if redis_url:
        parsed = urlsplit(redis_url)
        if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname or parsed.query:
            raise RuntimeError("RESET_REDIS_URL must be a redis:// or rediss:// URL")
        app.extensions["password_reset_redis"] = redis_client(redis_url, 0.025)
    else:
        log.warning("RESET_REDIS_URL is not set, so password recovery can't send reset "
                    "tokens. Set it and run the password-reset-worker command "
                    "(docs/DEPLOYMENT_GUIDE.md).")

    configure_logging(app)
    if not app.config["ADMIN_EMAILS"]:
        log.warning("ADMIN_EMAILS is empty, so nobody can open the admin pages. List the "
                    "admins' staff email addresses in .env (see .env.example).")
    conn = connect(app.config["DATABASE"])
    try:
        init_db(conn)
    finally:
        conn.close()

    @app.before_request
    def load_request_state():
        g.request_id = new_request_id()
        request_id_var.set(g.request_id)          # recorded in the audit log
        if request.endpoint == "static":
            return
        throttle()
        g.user = None
        g.recovery_page = request.endpoint in {"auth.forgot_password", "auth.reset_password"}
        if g.recovery_page and request.method == "POST" and (
                request.endpoint == "auth.forgot_password" or request.form.get("resend")):
            check_csrf()
            return
        g.db = connect(app.config["DATABASE"])
        if "user_id" in session:
            user = UserRepository(g.db).get(session["user_id"])
            # A changed password, role or MFA setting bumps session_version,
            # which ends every other session for that person.
            if (user is None or user["anonymised_at"] or not session.get("mfa_verified")
                    or session.get("session_version") != user["session_version"]):
                session.clear()
            else:
                g.user = user
        check_csrf()
        if app.config["HOUSEKEEPING_ON_REQUEST"] and not g.recovery_page:
            _maybe_housekeep(app)
        return

    def throttle():
        """The general per-client limit (ratelimit.py). Monitors reading
        /healthz are exempt: that page has its own access rule."""
        if request.endpoint == "public.healthz" or not app.config["RATE_LIMIT_REQUESTS"]:
            return
        key, window = client_key(request.remote_addr), app.config["RATE_LIMIT_WINDOW"]
        limiter = app.extensions["rate_limiter"]
        wait = limiter.hit(("all", key), app.config["RATE_LIMIT_REQUESTS"], window)
        if not wait and request.method == "POST" and app.config["RATE_LIMIT_WRITES"]:
            wait = limiter.hit(("post", key), app.config["RATE_LIMIT_WRITES"], window)
        if wait:
            log.warning("Rate limit reached for %s", key)
            raise TooManyRequests("You've sent a lot of requests in a short time. Nothing was "
                                  f"changed - please wait {wait} seconds and try again.",
                                  retry_after=wait)

    def check_csrf():
        if request.method == "POST" and app.config["CSRF_ENABLED"]:
            sent = request.form.get("csrf_token", "")
            if (len(sent) != 32 or not sent.isascii()
                    or not secrets.compare_digest(sent, session.get("csrf_token", ""))):
                abort(400, "Your form expired. Go back, refresh the page and try again.")

    @app.after_request
    def deliver_email(response):
        """Send emails queued by this request (after its transaction committed)."""
        db = g.get("db")
        if db is not None and app.config["DELIVER_EMAIL_AFTER_REQUEST"] and not g.recovery_page:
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
        if app.config["SESSION_COOKIE_SECURE"]:     # served over HTTPS: browsers keep to HTTPS
            response.headers.setdefault("Strict-Transport-Security",
                                        "max-age=31536000; includeSubDomains")
        if g.get("user") or g.get("recovery_page") or request.endpoint == "auth.login_mfa":
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.teardown_request
    def close_db(_exc):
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
            return g.get("db") is not None and SettingsRepository(g.db).get_bool(
                "registration_enabled")

        def email_delayed():
            """Mail is backing up (shown where people wait for a code). Global, so
            it never reveals whether an email went to a particular address."""
            return EmailRepository(g.db).health()["delayed"]

        def unread_notifications():
            user = g.get("user")
            return NotificationRepository(g.db).unread_count(user["user_id"]) if user else 0

        def kind_label(row):
            """What a resource is, as people read it. Labs and classrooms always say
            which they are: "Labs and Classrooms · Lab"."""
            if row["category"] == "lab_classroom":
                return f"{CATEGORY_LABELS['lab_classroom']} · {row['sub_type']}"
            if row["resource_type"] in SPECIALIST_DEVICE_TYPES:
                return f"{CATEGORY_LABELS['specialist_equipment']} · {row['resource_type']}"
            return row["resource_type"]

        return {"csrf_token": csrf_token, "form_token": form_token, "kind_label": kind_label,
                "current_user": g.get("user"), "registration_open": registration_open,
                "unread_notifications": unread_notifications, "email_delayed": email_delayed,
                "support_contact": app.config["SUPPORT_CONTACT"],
                # the site's own address (APP_BASE_URL), never the request's Host header
                "site_url": app.config["BASE_URL"].rstrip("/"),
                "desk_hours": DESK_HOURS, "room_hours": ROOM_HOURS,
                # running locally without a mail server: emails go to the console
                "mail_to_console": app.config["MAIL_BACKEND"] != "smtp"
                and app.config["APP_ENV"] != "production",
                "category_labels": CATEGORY_LABELS}

    @app.template_filter("nice_date")
    def nice_date(value):
        if value == "9999-12-31":           # an open-ended device loan's end
            return "open-ended"
        try:
            return datetime.strptime(value, "%Y-%m-%d").strftime("%a %d %b %Y")
        except (TypeError, ValueError):
            return value

    @app.template_filter("local_time")
    def local_time(value):
        """A UTC timestamp from the database, shown in the institution's time."""
        return utc_text_to_local(value, app.config["INSTITUTION_TZ"])

    app.jinja_env.globals.update(
        has_calendar=has_calendar,
        google_calendar_url=lambda booking: google_calendar_url(
            booking, app.config["BASE_URL"], app.config["INSTITUTION_TZ"]))

    @app.context_processor
    def permission_helpers():
        from .permissions import can
        return {"can": lambda permission: can(g.get("user"), permission),
                "is_admin": is_admin}

    @app.cli.command("housekeeping")
    def housekeeping_command():
        """Mark no-shows, send reminders, apply data retention."""
        db = connect(app.config["DATABASE"])
        try:
            summary = run_scheduled_checks(db, app.config["CLOCK"], app.config["BASE_URL"],
                                           trigger="cli")
            sent = deliver_pending(db, app.config)
        finally:
            db.close()
        print(f"Housekeeping: {summary}, emails sent: {sent}")

    @app.cli.command("password-reset-worker")
    @click.option("--once", is_flag=True, help="Process one batch and deliver due mail.")
    def password_reset_worker(once):
        """Consume password reset requests and deliver queued mail."""
        if not redis_url:
            raise click.ClickException("Set RESET_REDIS_URL before starting the worker.")
        run_worker(redis_client(redis_url, 3), app.config, once=once)

    register_admin_commands(app)

    from .web import account, admin, auth, public, staff
    app.register_blueprint(public.bp)
    app.register_blueprint(auth.bp)
    app.register_blueprint(admin.bp)
    app.register_blueprint(account.bp)
    app.register_blueprint(staff.bp)
    register_error_handlers(app)
    return app


def register_admin_commands(app):
    """Command-line tools for the people who run the system (flask --app run ...)."""
    import csv

    import click

    from .passwords import hash_password
    from .repositories import AuditRepository, DirectoryRepository
    from .services.accounts import AccountService
    from .validation import (
        ValidationError,
        validate_email,
        validate_institutional_id,
        validate_name,
        validate_password,
    )

    @app.cli.command("import-directory")
    @click.argument("csv_path", type=click.Path(exists=True, dir_okay=False))
    @click.option("--role", type=click.Choice(["student", "staff"]), required=True)
    @click.option("--update", is_flag=True,
                  help="Also correct existing records (email, name, course/department).")
    def import_directory(csv_path, role, update):
        """Load institutional records from a CSV export (columns: institutional_id,
        email, full_name, course|department; students may also have department).
        Existing records are left alone unless --update; then a changed email or
        name is corrected (and the linked account follows), and a clash with
        another record is reported."""
        db = connect(app.config["DATABASE"])
        added = existing = refused = updated = conflicts = 0
        try:
            directory = DirectoryRepository(db)
            with open(csv_path, newline="", encoding="utf-8") as handle, transaction(db):
                for line, row in enumerate(csv.DictReader(handle), start=2):
                    try:
                        number = validate_institutional_id(row.get("institutional_id"))
                        email = validate_email(row.get("email"))
                        name = validate_name(row.get("full_name"))
                    except ValidationError as err:
                        click.echo(f"line {line}: {err}", err=True)
                        refused += 1
                        continue
                    extra = (row.get("course") if role == "student" else row.get("department"))
                    extra = (extra or "").strip()
                    # a student's department (version 12); None = column not in the file
                    department = row.get("department") if role == "student" else None
                    if directory.add(role, number, email, name, extra, department or ""):
                        added += 1
                        continue
                    outcome = directory.update(role, number, email, name, extra,
                                               department) if update else "same"
                    if outcome == "conflict" or (outcome == "changed" and not UserRepository(
                            db).follow_directory(role, number, email, name)):
                        click.echo(f"line {line}: {email} is already used by another record "
                                   "or account; check it by hand", err=True)
                        conflicts += 1
                    elif outcome == "changed":
                        updated += 1
                    else:
                        existing += 1
                AuditRepository(db).add("directory_imported", "directory", role, None,
                                        {"added": added, "existing": existing,
                                         "updated": updated, "conflicts": conflicts,
                                         "refused": refused})
        finally:
            db.close()
        click.echo(f"{added} added, {existing} already there (unchanged), {updated} updated, "
                   f"{conflicts} to check by hand, {refused} refused.")

    @app.cli.command("link-legacy-accounts")
    def link_legacy_accounts():
        """Link accounts made before identity checks to their directory record,
        only where the role, ID and email all match exactly."""
        db = connect(app.config["DATABASE"])
        try:
            linked = AccountService(db, app.config["CLOCK"]).link_legacy_accounts()
        finally:
            db.close()
        click.echo(f"Linked {linked} account(s). Others stay as they are; check them in "
                   "Admin > Users.")

    @app.cli.command("create-admin")
    @click.option("--email", required=True, help="their staff email, listed in ADMIN_EMAILS")
    @click.option("--name", default=None, help="ignored: the name comes from the staff record")
    @click.password_option()
    def create_admin(email, name, password):
        """Create the account of an admin listed in ADMIN_EMAILS, without waiting
        for an emailed code (for the first admin, before email works). Admins
        are staff: the account is linked to their staff record. Admin access
        itself only ever comes from ADMIN_EMAILS. No default password exists."""
        try:
            email = validate_email(email)
        except ValidationError as err:
            raise click.ClickException(str(err)) from None
        if email not in app.config["ADMIN_EMAILS"]:
            raise click.ClickException(f"{email} isn't in ADMIN_EMAILS. Add it to .env (that "
                                       "list decides who is an admin), then run this again.")
        db = connect(app.config["DATABASE"])
        try:
            record = DirectoryRepository(db).by_email("staff", email)
            if record is None:
                raise click.ClickException("No staff record has that email. Admins are members "
                                           "of staff: import their record first "
                                           "(flask --app run import-directory staff FILE).")
            try:
                validate_password(password, email, record["full_name"])
            except ValidationError as err:
                raise click.ClickException(str(err)) from None
            users = UserRepository(db)
            with transaction(db):
                existing = users.get_by_email(email) or users.get_by_identity(
                    "staff", record["staff_id"])
                if existing is not None and not existing["is_guest"]:
                    if is_admin(existing):
                        click.echo(f"{email} already has an account, and it has admin access.")
                        return
                    unlinked_staff = (existing["role"] == "staff" and existing["email"] == email
                                      and not existing["staff_id"]
                                      and not existing["student_number"])
                    if not unlinked_staff:
                        raise click.ClickException(
                            f"{email} already has an account that can't be linked to staff "
                            f"record {record['staff_id']} (it is linked elsewhere, or isn't a "
                            "staff account). Use another address.")
                    # An older staff account with this address (e.g. a former admin
                    # account after the v9 upgrade): link it to the staff record.
                    users.link_identity(existing["user_id"], "staff", record["staff_id"],
                                        utc_stamp(app.config["CLOCK"]()))
                    users.update_profile(existing["user_id"], record["full_name"],
                                         record["department_id"], None)
                    users.set_password_hash(existing["user_id"], hash_password(password))
                    AuditRepository(db).add("admin_created", "user", existing["user_id"], None,
                                            {"by": "command line", "linked": True,
                                             "staff_id": record["staff_id"]})
                    click.echo(f"The existing account for {email} is now linked to staff record "
                               f"{record['staff_id']}, with the new password. It is an admin "
                               "because ADMIN_EMAILS lists its email.")
                    return
                password_hash = hash_password(password)
                if existing is not None:          # their guest bookings become the account's
                    users.upgrade_guest(existing["user_id"], record["full_name"], password_hash,
                                        record["department_id"], None)
                    user_id = existing["user_id"]
                else:
                    user_id = users.create(
                        record["staff_id"], record["full_name"], email, password_hash,
                        role="staff", department_id=record["department_id"],
                        staff_id=record["staff_id"],
                        verified_at=utc_stamp(app.config["CLOCK"]()))
                AuditRepository(db).add("admin_created", "user", user_id, None,
                                        {"by": "command line", "staff_id": record["staff_id"]})
        except sqlite3.IntegrityError:
            raise click.ClickException("That email or staff ID already has an account.") from None
        finally:
            db.close()
        click.echo(f"Account created for {record['full_name']} (staff {record['staff_id']}). "
                   "They are an admin because ADMIN_EMAILS lists their email.")

    @app.cli.command("admins")
    def list_admins():
        """Who ADMIN_EMAILS makes an admin, and whether each one can sign in yet."""
        if not app.config["ADMIN_EMAILS"]:
            click.echo("ADMIN_EMAILS is empty: nobody can open the admin pages.")
            return
        db = connect(app.config["DATABASE"])
        try:
            users, directory = UserRepository(db), DirectoryRepository(db)
            for email in sorted(app.config["ADMIN_EMAILS"]):
                user = users.get_by_email(email)
                if user is not None and is_admin(user):
                    status = f"admin (staff {user['staff_id']}, {user['full_name']})"
                elif user is not None and not user["is_guest"] and user["role"] == "student":
                    status = "a student account: admin access is for staff only"
                elif user is not None and not user["is_guest"]:
                    status = ("an account not linked to a staff record, so not an admin: "
                              "import their staff record, then run create-admin to link it")
                elif directory.by_email("staff", email) is not None:
                    status = ("no account yet: register as staff on the website, or run "
                              "create-admin")
                else:
                    status = "no staff record has this email: admins must be staff"
                click.echo(f"{email}: {status}")
        finally:
            db.close()
