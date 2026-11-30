"""The signed-in user's account: bookings, check-in, waiting list, notifications,
details, password, two-step sign-in and deleting the account."""

from datetime import datetime, timedelta

from flask import Blueprint, abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from ..db import Status
from ..repositories import (BookingRepository, DepartmentRepository, NotificationRepository,
                            SettingsRepository, UserRepository, WaitlistRepository)
from ..security import new_totp_secret, provisioning_uri, verify_totp
from ..validation import ValidationError, parse_id_in, validate_name, validate_password
from . import (account_service, booking_service, login_required, now,
               refresh_session_version, user_policy)
from .public import reschedule_page

bp = Blueprint("account", __name__, url_prefix="/account")


@bp.route("/")
@login_required
def account():
    current = now()
    today = current.date().isoformat()
    settings = SettingsRepository(g.db)
    opens = timedelta(minutes=settings.get_int("checkin_opens_minutes", 15))
    grace = timedelta(minutes=settings.get_int("checkin_grace_minutes", 15))
    bookings = BookingRepository(g.db).for_user(g.user["user_id"])
    upcoming, history = [], []
    for b in bookings:
        starts = datetime.fromisoformat(f"{b['booking_date']}T{b['start_time']}")
        if b["status_id"] == Status.CONFIRMED and b["booking_date"] >= today:
            upcoming.append({**dict(b), "started": starts <= current,
                             "can_check_in": (not b["checked_in_at"]
                                              and starts - opens <= current <= starts + grace)})
        else:
            history.append(b)
    history.reverse()
    service = booking_service()
    return render_template(
        "account.html", upcoming=upcoming, history=history,
        departments=DepartmentRepository(g.db).list(), today=today,
        no_shows=service.no_show_status(g.user["user_id"]),
        waitlist=[w for w in WaitlistRepository(g.db).for_user(g.user["user_id"])
                  if w["status"] == "waiting"],
        checkin_required=settings.get_bool("checkin_required"))


@bp.route("/bookings/<int:booking_id>/change", methods=["GET", "POST"])
@login_required
def change_booking(booking_id):
    """Move one of your own bookings to another date or time."""
    booking = BookingRepository(g.db).get(booking_id)
    if booking is None or booking["user_id"] != g.user["user_id"]:
        abort(404)
    enforce, role = user_policy()
    return reschedule_page(
        booking, enforce_policy=enforce, role=role,
        cancel_url=url_for("public.cancel_booking", booking_id=booking_id),
        back_url=url_for("account.account"))


@bp.route("/notifications")
@login_required
def notifications():
    return render_template("notifications.html",
                           rows=NotificationRepository(g.db).for_user(g.user["user_id"]))


@bp.route("/notifications/read", methods=["POST"])
@login_required
def mark_notifications_read():
    NotificationRepository(g.db).mark_all_read(g.user["user_id"])
    return redirect(url_for("account.notifications"))


@bp.route("/details", methods=["POST"])
@login_required
def update_details():
    try:
        full_name = validate_name(request.form.get("full_name"))
        department_id = parse_id_in(request.form.get("department_id"),
                                    DepartmentRepository(g.db).ids(), "Department")
        course = (request.form.get("course") or "").strip()
        if course:
            course = validate_name(course, "Course", 120)
    except ValidationError as err:
        flash(str(err), "error")
    else:
        UserRepository(g.db).update_profile(g.user["user_id"], full_name, department_id,
                                            course or None)
        flash("Your details were updated.", "success")
    return redirect(url_for("account.account"))


@bp.route("/password", methods=["POST"])
@login_required
def change_password():
    try:
        if not check_password_hash(g.user["password_hash"], request.form.get("current") or ""):
            raise ValidationError("Your current password is incorrect.")
        new = validate_password(request.form.get("new"), g.user["email"], g.user["full_name"])
        if new != request.form.get("confirm"):
            raise ValidationError("New passwords do not match.")
    except ValidationError as err:
        flash(str(err), "error")
    else:
        UserRepository(g.db).set_password_hash(g.user["user_id"], generate_password_hash(new))
        refresh_session_version(g.user["user_id"])
        flash("Password changed. Any other devices signed in to your account were signed out.",
              "success")
    return redirect(url_for("account.account"))


# --------------------------------------------------------- two-step sign-in
@bp.route("/mfa")
@login_required
def mfa():
    user = g.user
    secret = user["mfa_secret"] if not user["mfa_enabled"] else None
    return render_template("mfa.html", enabled=bool(user["mfa_enabled"]), secret=secret,
                           uri=provisioning_uri(secret, user["email"]) if secret else None)


@bp.route("/mfa/start", methods=["POST"])
@login_required
def mfa_start():
    # Ask for the password, so someone using a stolen session can't attach
    # their own authenticator to the account.
    if not check_password_hash(g.user["password_hash"], request.form.get("password") or ""):
        flash("Enter your password to set up two-step sign-in.", "error")
        return redirect(url_for("account.mfa"))
    UserRepository(g.db).set_pending_mfa_secret(g.user["user_id"], new_totp_secret())
    return redirect(url_for("account.mfa"))


@bp.route("/mfa/confirm", methods=["POST"])
@login_required
def mfa_confirm():
    secret = g.user["mfa_secret"]
    if not secret or not verify_totp(secret, request.form.get("code"),
                                     for_time=now().timestamp()):
        flash("That code didn't match. Check the time on your phone and try the current code.",
              "error")
        return redirect(url_for("account.mfa"))
    UserRepository(g.db).set_mfa(g.user["user_id"], secret, True)
    refresh_session_version(g.user["user_id"])
    flash("Two-step sign-in is on. You'll be asked for a code each time you log in.", "success")
    return redirect(url_for("account.account"))


@bp.route("/mfa/disable", methods=["POST"])
@login_required
def mfa_disable():
    if not check_password_hash(g.user["password_hash"], request.form.get("password") or ""):
        flash("Enter your password to turn off two-step sign-in.", "error")
        return redirect(url_for("account.mfa"))
    UserRepository(g.db).set_mfa(g.user["user_id"], None, False)
    refresh_session_version(g.user["user_id"])
    flash("Two-step sign-in is off.", "success")
    return redirect(url_for("account.account"))


@bp.route("/delete", methods=["POST"])
@login_required
def delete_account():
    """Right to erasure: personal data is removed; anonymous booking history stays
    so the statistics the team relies on don't change."""
    users = UserRepository(g.db)
    if g.user["role"] == "admin" and users.count_admins() <= 1:
        flash("You are the only admin, so this account cannot be deleted.", "error")
        return redirect(url_for("account.account"))
    if not check_password_hash(g.user["password_hash"], request.form.get("password") or ""):
        flash("Enter your password to confirm deleting your account.", "error")
        return redirect(url_for("account.account"))
    account_service().delete_or_anonymise(g.user["user_id"], g.user["user_id"])
    session.clear()
    flash("Your account and personal details have been deleted.", "success")
    return redirect(url_for("public.home"))
