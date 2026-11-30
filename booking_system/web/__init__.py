"""Web layer: blueprints for public pages, authentication, accounts, staff and admin.

Routes stay thin: parse input with ``validation``, call a service, show the
result. Shared helpers live here.
"""

from functools import wraps

from flask import abort, current_app, flash, g, redirect, request, session, url_for

from ..db import transaction
from ..permissions import can, policy_role
from ..repositories import FormTokenRepository, SettingsRepository
from ..services import BookingService
from ..services.accounts import AccountService


def base_url():
    """Links in emails use the configured BASE_URL, never the request's Host
    header (which an attacker controls: "host header poisoning")."""
    return (current_app.config.get("BASE_URL") or request.url_root).rstrip("/")


def booking_service():
    return BookingService(g.db, clock=current_app.config["CLOCK"], base_url=base_url())


def account_service():
    return AccountService(g.db, clock=current_app.config["CLOCK"], base_url=base_url())


def now():
    return current_app.config["CLOCK"]()


def user_policy():
    """(enforce_policy, role) for the person using the page."""
    role = policy_role(g.user)
    return role is not None, role or "student"


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def permission_required(permission):
    """Log in first, then require a permission from permissions.ROLE_PERMISSIONS."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if g.user is None:
                return redirect(url_for("auth.login", next=request.path))
            if not can(g.user, permission):
                abort(403, "You don't have permission to open this page.")
            if (g.user["role"] == "admin" and not g.user["mfa_enabled"]
                    and SettingsRepository(g.db).get_bool("require_admin_mfa")):
                flash("Admins must set up two-step sign-in before using the admin pages.", "error")
                return redirect(url_for("account.mfa"))
            return view(*args, **kwargs)
        return wrapped
    return decorator


def admin_required(view):
    return permission_required("manage_bookings")(view)


def run_once(token, action):
    """Duplicate-submit protection (idempotency).

    `action()` does the work and returns the URL to show afterwards. The form's
    one-time token is stored with that URL *in the same transaction*, so:
    * a second submit of the same form finds the token and gets the same page,
      without doing the work twice (returns duplicate=True);
    * if the action fails, everything rolls back and the token can be retried.
    BEGIN IMMEDIATE makes two simultaneous submits run one after the other.
    """
    if not token:
        return action(), False
    tokens = FormTokenRepository(g.db)
    with transaction(g.db):
        done = tokens.result_for(token)
        if done:
            return done, True
        url = action()
        tokens.record(token[:64], url)
        return url, False


def start_user_session(user):
    session.clear()
    session.permanent = True          # expires after PERMANENT_SESSION_LIFETIME
    session["user_id"] = user["user_id"]
    session["session_version"] = user["session_version"]


def refresh_session_version(user_id):
    """After changing your own password/MFA, keep *this* session logged in."""
    from ..repositories import UserRepository
    session["session_version"] = UserRepository(g.db).get(user_id)["session_version"]
