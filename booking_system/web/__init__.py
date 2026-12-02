"""Web layer: blueprints for public pages, authentication, accounts, staff and admin.

Routes stay thin: parse input with ``validation``, call a service, show the
result. Shared helpers live here.
"""

import hashlib
import json
import re
from functools import wraps
from urllib.parse import urlsplit

from flask import (
    Response,
    abort,
    current_app,
    flash,
    g,
    redirect,
    request,
    session,
    url_for,
)

from .. import codes
from ..calendar import ics_for
from ..db import transaction
from ..permissions import ADMIN_ONLY, admin_mfa_pending, can, policy_role
from ..repositories import FormTokenRepository
from ..services import BookingError, BookingService
from ..services.accounts import AccountService
from ..timeutil import local_to_utc
from ..validation import ValidationError


def base_url():
    """Links in emails use the configured BASE_URL, never the request's Host
    header (which an attacker controls: "host header poisoning")."""
    return (current_app.config.get("BASE_URL") or request.url_root).rstrip("/")


def safe_redirect_target(target, prefix="/"):
    """A redirect target from the request, or None unless it is a path on this
    site under ``prefix``. Browsers ignore tabs and newlines and treat "\\" like
    "/", so "/\t/evil.example" would become "//evil.example": any control
    character, space or backslash is refused, as is anything with a scheme or
    a host (an open redirect)."""
    if not target or not isinstance(target, str) or len(target) > 2000:
        return None
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in target) or "\\" in target:
        return None
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or not target.startswith(prefix) or \
            target.startswith("//") or "//" in parts.path:
        return None
    return target


def booking_service():
    return BookingService(g.db, clock=current_app.config["CLOCK"], base_url=base_url())


def account_service():
    return AccountService(g.db, clock=current_app.config["CLOCK"], base_url=base_url())


def event_service():
    from ..services.events import EventService
    return EventService(g.db, clock=current_app.config["CLOCK"], base_url=base_url())


def appeal_service():
    from ..services.appeals import AppealService
    return AppealService(g.db, clock=current_app.config["CLOCK"], base_url=base_url())


def now():
    return current_app.config["CLOCK"]()


def authenticator_time():
    return local_to_utc(now(), current_app.config["INSTITUTION_TZ"]).timestamp()


def calendar_response(booking):
    """A booking's .ics file (the caller has checked the person may see it)."""
    body = ics_for(booking, base_url(), now(), current_app.config["INSTITUTION_TZ"])
    return Response(body, mimetype="text/calendar", headers={
        "Content-Disposition": f'attachment; filename="booking-{booking["booking_id"]}.ics"'})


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
            if permission in ADMIN_ONLY and admin_mfa_pending(g.user):
                flash("Admins must set up two-step sign-in before using the admin pages.", "error")
                return redirect(url_for("account.mfa"))
            if not can(g.user, permission):
                abort(403, "You don't have permission to open this page.")
            return view(*args, **kwargs)
        return wrapped
    return decorator


def admin_required(view):
    return permission_required("manage_bookings")(view)


FORM_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def run_once(token, action, operation="", payload=None, actor=None):
    """Duplicate-submit protection (idempotency) for one form submission.

    Every form that creates something carries a one-time key (``form_token()``
    in the template: 128 random bits). ``action(key)`` does the work and
    returns the URL to show afterwards; the key is stored with that URL, the
    person, the operation and a hash of the request *in the same transaction*:

    * the same submit again (double click, refresh, retry after a dropped
      connection) finds the key and gets the first result without doing the
      work twice -> (url, True);
    * the same key from someone else, for another operation or with different
      content is refused (IDEMPOTENCY_CONFLICT) and reveals nothing;
    * if the action fails, everything rolls back, so the key is not used up and
      the person can retry;
    * a missing or malformed key is refused: protection is never optional.
    BEGIN IMMEDIATE makes two simultaneous submits run one after the other.
    """
    if not token or not FORM_TOKEN_RE.match(token):
        raise ValidationError("This form is out of date. Reload the page and try again.")
    actor = str(actor if actor is not None else (g.user["user_id"] if g.get("user") else ""))
    fingerprint = hashlib.sha256(json.dumps(payload or {}, sort_keys=True, default=str)
                                 .encode()).hexdigest()
    tokens = FormTokenRepository(g.db)
    with transaction(g.db):
        done = tokens.get(token)
        if done:
            if (done["actor"], done["operation"], done["fingerprint"]) != (
                    actor, operation, fingerprint):
                raise BookingError("That form was already used for something else. Reload the "
                                   "page and try again.", codes.IDEMPOTENCY_CONFLICT)
            return done["result_url"], True
        url = action(token)
        tokens.record(token, url, actor, operation, fingerprint)
        return url, False


def start_user_session(user):
    session.clear()
    session.permanent = True          # expires after PERMANENT_SESSION_LIFETIME
    session["user_id"] = user["user_id"]
    session["session_version"] = user["session_version"]
    session["mfa_verified"] = True


def refresh_session_version():
    """After changing your own password/MFA, keep *this* session logged in."""
    session["session_version"] = g.user["session_version"] + 1
