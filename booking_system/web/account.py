"""The signed-in user's account: bookings, check-in, notifications,
details, password, two-step sign-in and deleting the account."""

from datetime import datetime, timedelta

from flask import (
    Blueprint,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from ..calendar import has_calendar
from ..db import Status
from ..passwords import hash_password, verify_password
from ..permissions import admin_emails, is_admin
from ..repositories import (
    AppealRepository,
    BookingRepository,
    DepartmentRepository,
    ExtensionRepository,
    NotificationRepository,
    SettingsRepository,
    UserRepository,
)
from ..security import matching_totp_step, new_totp_secret, provisioning_uri, qr_svg
from ..services import BookingError
from ..validation import ValidationError, parse_id_in, validate_name, validate_password
from . import (
    account_service,
    appeal_service,
    authenticator_time,
    booking_service,
    calendar_response,
    event_service,
    login_required,
    now,
    refresh_session_version,
    user_policy,
)
from .public import extend_loan_page, reschedule_page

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
        device = b["category"] == "physical_device"
        if b["status_id"] == Status.CHECKED_OUT or (
                b["status_id"] in Status.UPCOMING and b["booking_date"] >= today):
            upcoming.append({**dict(b), "started": starts <= current, "device": device,
                             "can_check_in": (not device and b["status_id"] == Status.CONFIRMED
                                              and not b["checked_in_at"]
                                              and starts - opens <= current <= starts + grace)})
        else:
            history.append(b)
    history.reverse()
    service = booking_service()
    record = service.directory_record(g.user)
    appeals = (AppealRepository(g.db).for_identity(g.user["role"], g.user["institutional_id"])
               if record else [])
    extensions = ExtensionRepository(g.db)
    for b in upcoming:
        if b["device"]:
            b["extensions"] = extensions.for_booking(b["booking_id"])
    event_places, event_history = event_service().my_places(g.user)
    return render_template(
        "account.html", upcoming=upcoming, history=history, record=record, appeals=appeals,
        event_places=event_places, event_history=event_history,
        departments=DepartmentRepository(g.db).list(), today=today,
        no_shows=service.no_show_status(g.user["user_id"]),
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


@bp.route("/bookings/<int:booking_id>/calendar.ics")
@login_required
def booking_calendar(booking_id):
    """Your own booking as a calendar file (never someone else's, never a
    request still waiting for approval)."""
    booking = BookingRepository(g.db).get(booking_id)
    if booking is None or booking["user_id"] != g.user["user_id"] or not has_calendar(booking):
        abort(404)
    return calendar_response(booking)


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
    if g.user["identity_verified_at"]:
        flash("Name, email, ID and course or department come from the university record, so they can't be changed here.", "error")
        return redirect(url_for("account.account", _anchor="settings"))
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
    return redirect(url_for("account.account", _anchor="settings"))


@bp.route("/password", methods=["POST"])
@login_required
def change_password():
    try:
        if not verify_password(g.user["password_hash"], request.form.get("current") or "")[0]:
            raise ValidationError("Your current password is incorrect.")
        new = validate_password(request.form.get("new"), g.user["email"], g.user["full_name"])
        if new != request.form.get("confirm"):
            raise ValidationError("New passwords do not match.")
    except ValidationError as err:
        flash(str(err), "error")
    else:
        if not UserRepository(g.db).set_password_hash(
                g.user["user_id"], hash_password(new), g.user["session_version"]):
            session.clear()
            return redirect(url_for("auth.login"))
        refresh_session_version()
        account_service().security_notice(g.user["user_id"], "Your password was changed",
                                          "The password for your Campus Resource Booking "
                                          "account was changed, and any other devices signed "
                                          "in to it were signed out.")
        flash("Password changed. Any other devices signed in to your account were signed out.",
              "success")
    return redirect(url_for("account.account", _anchor="settings"))


# --------------------------------------------------------- two-step sign-in
@bp.route("/mfa")
@login_required
def mfa():
    user = g.user
    secret = user["mfa_secret"] if not user["mfa_enabled"] else None
    return render_template("mfa.html", enabled=bool(user["mfa_enabled"]), secret=secret,
                           admin_account=is_admin(user),
                           uri=provisioning_uri(secret, user["email"]) if secret else None,
                           qr=qr_svg(provisioning_uri(secret, user["email"])) if secret else None)


@bp.route("/mfa/start", methods=["POST"])
@login_required
def mfa_start():
    # Ask for the password, so someone using a stolen session can't attach
    # their own authenticator to the account.
    if not verify_password(g.user["password_hash"], request.form.get("password") or "")[0]:
        flash("Enter your password to set up two-step sign-in.", "error")
        return redirect(url_for("account.mfa"))
    UserRepository(g.db).set_pending_mfa_secret(g.user["user_id"], new_totp_secret(),
                                               g.user["session_version"])
    return redirect(url_for("account.mfa"))


@bp.route("/mfa/confirm", methods=["POST"])
@login_required
def mfa_confirm():
    secret = g.user["mfa_secret"]
    step = matching_totp_step(secret, request.form.get("code"), for_time=authenticator_time())
    if step is None or not UserRepository(g.db).confirm_mfa(
            g.user["user_id"], secret, g.user["session_version"], step):
        flash("That code didn't match. Check the time on your phone and try the current code.",
              "error")
        return redirect(url_for("account.mfa"))
    refresh_session_version()
    account_service().security_notice(g.user["user_id"], "Authenticator enabled",
                                      "Signing in now requires a code from your authenticator app.")
    flash("Authenticator enabled. Use it to get a code each time you log in.", "success")
    return redirect(url_for("admin.bookings" if is_admin(g.user) else "account.account"))


@bp.route("/mfa/disable", methods=["POST"])
@login_required
def mfa_disable():
    if is_admin(g.user):
        abort(403)
    if not verify_password(g.user["password_hash"], request.form.get("password") or "")[0]:
        flash("Enter your password to switch to emailed codes.", "error")
        return redirect(url_for("account.mfa"))
    if not UserRepository(g.db).set_mfa(
            g.user["user_id"], None, False, g.user["session_version"]):
        session.clear()
        return redirect(url_for("auth.login"))
    refresh_session_version()
    account_service().security_notice(g.user["user_id"], "Switched to emailed sign-in codes",
                                      "Signing in now requires a password and an emailed code.")
    flash("Switched to emailed sign-in codes.", "success")
    return redirect(url_for("account.account"))


@bp.route("/delete", methods=["POST"])
@login_required
def delete_account():
    """Right to erasure: personal data is removed; anonymous booking history stays
    so the statistics the team relies on don't change."""
    users = UserRepository(g.db)
    if is_admin(g.user) and users.count_admins(admin_emails()) <= 1:
        flash("You are the only admin, so this account cannot be deleted.", "error")
        return redirect(url_for("account.account"))
    if not verify_password(g.user["password_hash"], request.form.get("password") or "")[0]:
        flash("Enter your password to confirm deleting your account.", "error")
        return redirect(url_for("account.account"))
    try:
        account_service().delete_or_anonymise(g.user["user_id"], g.user["user_id"])
    except BookingError as err:
        flash(str(err), "error")
        return redirect(url_for("account.account"))
    session.clear()
    flash("Your account and personal details have been deleted.", "success")
    return redirect(url_for("public.home"))


def _own_booking(booking_id):
    booking = BookingRepository(g.db).get(booking_id)
    if booking is None or booking["user_id"] != g.user["user_id"]:
        abort(404)
    return booking


@bp.route("/bookings/<int:booking_id>/extend", methods=["GET", "POST"])
@login_required
def extend_loan(booking_id):
    """Ask to keep a device longer than the booked loan (an admin decides)."""
    return extend_loan_page(_own_booking(booking_id), g.user["user_id"],
                            url_for("account.account"))


@bp.route("/bookings/<int:booking_id>/host-event", methods=["GET", "POST"])
@login_required
def host_event(booking_id):
    """Staff: turn a private lab or classroom booking into an event students
    can sign up to."""
    booking = _own_booking(booking_id)
    if request.method == "POST":
        try:
            booking_service().host_event(booking_id, g.user["user_id"],
                                         request.form.get("event_capacity"),
                                         request.form.get("event_title"),
                                         request.form.get("event_description"))
            flash("Your booking is now an event: students can sign up on the Events page.",
                  "success")
            return redirect(url_for("staff.events"))
        except (ValidationError, BookingError) as err:
            for problem in getattr(err, "problems", [str(err)]):
                flash(problem, "error")
    return render_template("host_event.html", booking=booking, form=request.form)


@bp.route("/appeal", methods=["POST"])
@login_required
def appeal():
    """Appeal recorded no-shows or a restriction (decided by an admin)."""
    try:
        appeal_service().submit(g.user["user_id"], request.form.get("reason"))
        flash("Your appeal was sent. You'll get a notification when it's decided.", "success")
    except (ValidationError, BookingError) as err:
        flash(str(err), "error")
    return redirect(url_for("account.account", _anchor="record"))
