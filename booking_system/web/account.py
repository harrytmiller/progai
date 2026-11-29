"""The signed-in user's account page: details, password, booking history, deletion."""

from flask import (Blueprint, abort, current_app, flash, g, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from ..repositories import BookingRepository, DepartmentRepository, UserRepository
from ..validation import ValidationError, validate_name, validate_password
from . import login_required
from .public import reschedule_page

bp = Blueprint("account", __name__, url_prefix="/account")


@bp.route("/")
@login_required
def account():
    now = current_app.config["CLOCK"]()
    today = now.date().isoformat()
    bookings = BookingRepository(g.db).for_user(g.user["user_id"])
    upcoming = [b for b in bookings
                if b["status"] == "Confirmed" and b["booking_date"] >= today]
    history = [b for b in reversed(bookings) if b not in upcoming]
    return render_template("account.html", upcoming=upcoming, history=history,
                           departments=DepartmentRepository(g.db).list(),
                           now_time=now.strftime("%H:%M"), today=today)


@bp.route("/bookings/<int:booking_id>/change", methods=["GET", "POST"])
@login_required
def change_booking(booking_id):
    """Move one of your own bookings to another date or time."""
    booking = BookingRepository(g.db).get(booking_id)
    if booking is None or booking["user_id"] != g.user["user_id"]:
        abort(404)
    return reschedule_page(
        booking, enforce_policy=g.user["role"] == "student",
        cancel_url=url_for("public.cancel_booking", booking_id=booking_id),
        back_url=url_for("account.account"))


@bp.route("/details", methods=["POST"])
@login_required
def update_details():
    departments = {d["department_id"] for d in DepartmentRepository(g.db).list()}
    try:
        full_name = validate_name(request.form.get("full_name"))
        department_id = int(request.form.get("department_id") or 0) or None
        if department_id and department_id not in departments:
            raise ValidationError("Choose a department from the list.")
        course = (request.form.get("course") or "").strip()
        if course:
            course = validate_name(course, "Course", 120)
    except (ValidationError, ValueError) as err:
        flash(str(err) if isinstance(err, ValidationError) else "Check the form.", "error")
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
        new = validate_password(request.form.get("new"))
        if new != request.form.get("confirm"):
            raise ValidationError("New passwords do not match.")
    except ValidationError as err:
        flash(str(err), "error")
    else:
        UserRepository(g.db).set_password_hash(g.user["user_id"], generate_password_hash(new))
        flash("Password changed.", "success")
    return redirect(url_for("account.account"))


@bp.route("/delete", methods=["POST"])
@login_required
def delete_account():
    """Students can erase their own account and booking history."""
    users = UserRepository(g.db)
    if g.user["role"] == "admin" and users.count_admins() <= 1:
        flash("You are the only admin, so this account cannot be deleted.", "error")
        return redirect(url_for("account.account"))
    if not check_password_hash(g.user["password_hash"], request.form.get("password") or ""):
        flash("Enter your password to confirm deleting your account.", "error")
        return redirect(url_for("account.account"))
    users.delete(g.user["user_id"])
    session.clear()
    flash("Your account and booking history have been deleted.", "success")
    return redirect(url_for("public.home"))
