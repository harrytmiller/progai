"""Admin area: booking CRUD, resources, availability, settings and user roles.
Every route requires an admin account."""

import csv
import io

from flask import (Blueprint, Response, abort, current_app, flash, g, redirect,
                   render_template, request, url_for)

from ..db import Status
from ..repositories import (AvailabilityRepository, BookingRepository,
                            DepartmentRepository, ResourceRepository,
                            SettingsRepository, UserRepository)
from ..services import BookingError, BookingRequest, BookingService
from ..validation import (BOOKING_REASONS, ValidationError, parse_date, parse_int,
                          parse_time, validate_name, validate_reason)
from . import admin_required

bp = Blueprint("admin", __name__, url_prefix="/admin")
PAGE_SIZE = 25


@bp.before_request
@admin_required
def guard():
    """Applies admin_required to every route in this blueprint."""
    return None


def _service():
    return BookingService(g.db, clock=current_app.config["CLOCK"])


def _today():
    return current_app.config["CLOCK"]().date()


# ---------------------------------------------------------------- home
@bp.route("/")
def dashboard():
    """The admin area opens on the bookings list."""
    return redirect(url_for("admin.bookings"))


# ------------------------------------------------------------------ bookings
def _booking_filters():
    a = request.args
    return {
        "text": a.get("q") or None,
        "type_id": a.get("type_id", type=int) or None,
        "resource_id": a.get("resource_id", type=int) or None,
        "status_id": a.get("status_id", type=int) or None,
        "date_from": a.get("from") or None,
        "date_to": a.get("to") or None,
        "department_id": a.get("department_id", type=int) or None,
    }


@bp.route("/bookings")
def bookings():
    repo = BookingRepository(g.db)
    repo.mark_past_completed(_today().isoformat())
    page = max(request.args.get("page", 1, type=int), 1)
    filters = _booking_filters()
    rows, total = repo.search(**filters, limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE)
    args = {k: v for k, v in request.args.items() if k != "page"}
    return render_template(
        "admin/bookings.html", rows=rows, total=total, page=page,
        pages=max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1), args=args,
        types=ResourceRepository(g.db).types(),
        resources=ResourceRepository(g.db).list(),
        statuses=repo.statuses(), departments=DepartmentRepository(g.db).list(),
    )


@bp.route("/bookings/export.csv")
def export_bookings():
    rows, _ = BookingRepository(g.db).search(**_booking_filters(), limit=None,
                                             order="b.booking_date, b.start_time")
    out = io.StringIO()
    writer = csv.writer(out)
    columns = ["booking_id", "booking_date", "start_time", "end_time", "status",
               "resource_name", "resource_type", "university_id", "full_name",
               "user_department", "course", "reason", "attendees", "created_at"]
    writer.writerow(columns)
    for r in rows:
        writer.writerow([r[c] for c in columns])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=bookings.csv"})


def _request_from_form(form):
    start = parse_time(form.get("start_time"), "Start time")
    end = parse_time(form.get("end_time"), "End time")
    return BookingRequest(
        resource_id=parse_int(form.get("resource_id"), "Resource", 1),
        booking_date=parse_date(form.get("booking_date")),
        start_time=start, end_time=end,
        reason=validate_reason(form.get("reason")),
        attendees=parse_int(form.get("attendees") or 1, "Number of people", 1, 500),
    )


def _form_context(**extra):
    return dict(resources=ResourceRepository(g.db).list(),
                statuses=BookingRepository(g.db).statuses(),
                reasons=BOOKING_REASONS, **extra)


@bp.route("/bookings/new", methods=["GET", "POST"])
def new_booking():
    form = request.form if request.method == "POST" else {
        "booking_date": _today().isoformat(), "attendees": 1}
    if request.method == "POST":
        try:
            uni_id = (form.get("university_id") or "").strip()
            user = g.db.execute("SELECT user_id FROM users WHERE university_id = ?",
                                (uni_id,)).fetchone()
            if user is None:
                raise ValidationError(f"No user with University ID '{uni_id}'.")
            booking_id = _service().create(user["user_id"], _request_from_form(form),
                                           enforce_policy=False)
        except ValidationError as err:
            flash(str(err), "error")
        except BookingError as err:
            for p in err.problems:
                flash(p, "error")
        else:
            flash(f"Booking #{booking_id} created.", "success")
            return redirect(url_for("admin.bookings"))
    return render_template("admin/booking_form.html", form=form, booking=None,
                           **_form_context())


@bp.route("/bookings/<int:booking_id>", methods=["GET", "POST"])
def edit_booking(booking_id):
    service = _service()
    booking = service.bookings.get(booking_id)
    if booking is None:
        abort(404)
    form = request.form if request.method == "POST" else dict(booking)
    if request.method == "POST":
        try:
            req = _request_from_form(form)
            new_status = parse_int(form.get("status_id"), "Status", 1, 4)
            unchanged_slot = (req.resource_id == booking["resource_id"]
                              and req.booking_date.isoformat() == booking["booking_date"]
                              and req.start_time == booking["start_time"]
                              and req.end_time == booking["end_time"])
            if new_status == Status.CANCELLED:
                if not unchanged_slot:
                    raise ValidationError("Cancel the booking or move it - not both at once.")
                if booking["status_id"] != Status.CANCELLED:
                    service.set_status(booking_id, Status.CANCELLED)
                service.bookings.update(booking_id, reason=req.reason, attendees=req.attendees)
            else:
                if booking["status_id"] == Status.CANCELLED:
                    service.set_status(booking_id, new_status)  # checks the slot is still free
                service.reschedule(booking_id, req, enforce_policy=False)
                service.set_status(booking_id, new_status)
        except ValidationError as err:
            flash(str(err), "error")
        except BookingError as err:
            for p in err.problems:
                flash(p, "error")
        else:
            flash(f"Booking #{booking_id} updated.", "success")
            return redirect(url_for("admin.bookings"))
    return render_template("admin/booking_form.html", form=form, booking=booking,
                           **_form_context())


@bp.route("/bookings/<int:booking_id>/cancel", methods=["POST"])
def cancel_booking(booking_id):
    try:
        _service().cancel(booking_id, is_admin=True)
        flash(f"Booking #{booking_id} cancelled.", "success")
    except BookingError as err:
        flash(str(err), "error")
    return redirect(request.referrer or url_for("admin.bookings"))


@bp.route("/bookings/<int:booking_id>/delete", methods=["POST"])
def delete_booking(booking_id):
    repo = BookingRepository(g.db)
    if repo.get(booking_id) is None:
        abort(404)
    repo.delete(booking_id)
    flash(f"Booking #{booking_id} permanently deleted.", "success")
    return redirect(url_for("admin.bookings"))


# ----------------------------------------------------------------- resources
@bp.route("/resources")
def resources():
    repo = ResourceRepository(g.db)
    rows = repo.list(type_id=request.args.get("type_id", type=int) or None)
    return render_template("admin/resources.html", rows=rows, types=repo.types(),
                           type_id=request.args.get("type_id", type=int))


def _resource_from_form(form, types, departments):
    name = validate_name(form.get("name"), "Name", 80)
    type_id = parse_int(form.get("type_id"), "Type", 1)
    if type_id not in {t["type_id"] for t in types}:
        raise ValidationError("Choose a resource type.")
    department_id = int(form.get("department_id") or 0) or None
    if department_id and department_id not in {d["department_id"] for d in departments}:
        raise ValidationError("Choose a department from the list.")
    return dict(name=name, type_id=type_id,
                location=(form.get("location") or "").strip()[:120],
                capacity=parse_int(form.get("capacity"), "Capacity", 1, 500),
                accessible=bool(form.get("accessible")), department_id=department_id,
                active=bool(form.get("active")))


@bp.route("/resources/new", methods=["GET", "POST"])
@bp.route("/resources/<int:resource_id>", methods=["GET", "POST"])
def edit_resource(resource_id=None):
    repo = ResourceRepository(g.db)
    types, departments = repo.types(), DepartmentRepository(g.db).list()
    resource = repo.get(resource_id) if resource_id else None
    if resource_id and resource is None:
        abort(404)
    form = request.form if request.method == "POST" else (
        dict(resource) if resource else {"capacity": 1, "accessible": 1, "active": 1})
    if request.method == "POST":
        try:
            data = _resource_from_form(form, types, departments)
            if resource:
                repo.update(resource_id, **data)
            else:
                repo.create(**data)
        except ValidationError as err:
            flash(str(err), "error")
        except Exception as err:  # sqlite3.IntegrityError for duplicate names
            if "UNIQUE" in str(err):
                flash("A resource with that name already exists.", "error")
            else:
                raise
        else:
            flash(f"Resource '{data['name']}' saved.", "success")
            return redirect(url_for("admin.resources"))
    return render_template("admin/resource_form.html", form=form, resource=resource,
                           types=types, departments=departments,
                           booking_count=repo.booking_count(resource_id) if resource else 0)


@bp.route("/resources/<int:resource_id>/delete", methods=["POST"])
def delete_resource(resource_id):
    repo = ResourceRepository(g.db)
    resource = repo.get(resource_id)
    if resource is None:
        abort(404)
    if repo.booking_count(resource_id):
        flash(f"'{resource['name']}' has booking history, so it can't be deleted without "
              "losing that data. Mark it inactive instead.", "error")
        return redirect(url_for("admin.edit_resource", resource_id=resource_id))
    repo.delete(resource_id)
    flash(f"Resource '{resource['name']}' deleted.", "success")
    return redirect(url_for("admin.resources"))


# -------------------------------------------------------------- availability
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


@bp.route("/availability", methods=["GET", "POST"])
def availability():
    repo = AvailabilityRepository(g.db)
    if request.method == "POST":
        try:
            updates = []
            for dow in range(7):
                closed = bool(request.form.get(f"closed_{dow}"))
                open_t = parse_time(request.form.get(f"open_{dow}"), f"{DAY_NAMES[dow]} opening")
                close_t = parse_time(request.form.get(f"close_{dow}"), f"{DAY_NAMES[dow]} closing")
                if not closed and close_t <= open_t:
                    raise ValidationError(f"{DAY_NAMES[dow]}: closing time must be after opening.")
                updates.append((dow, open_t, close_t, closed))
        except ValidationError as err:
            flash(str(err), "error")
        else:
            for u in updates:
                repo.set_hours(*u)
            flash("Opening hours saved. Existing bookings are not changed.", "success")
            return redirect(url_for("admin.availability"))
    return render_template("admin/availability.html", hours=repo.opening_hours(),
                           day_names=DAY_NAMES,
                           closures=repo.closures(_today().isoformat()),
                           resources=ResourceRepository(g.db).list())


@bp.route("/availability/closures", methods=["POST"])
def add_closure():
    try:
        day = parse_date(request.form.get("closure_date"))
        resource_id = int(request.form.get("resource_id") or 0) or None
        reason = (request.form.get("reason") or "").strip()[:120]
    except (ValidationError, ValueError) as err:
        flash(str(err), "error")
        return redirect(url_for("admin.availability"))
    AvailabilityRepository(g.db).add_closure(day.isoformat(), reason, resource_id)
    _, affected = BookingRepository(g.db).search(
        status_id=Status.CONFIRMED, date_from=day.isoformat(), date_to=day.isoformat(),
        resource_id=resource_id, limit=0)
    msg = f"Closure added for {day:%a %d %b %Y}."
    if affected:
        msg += (f" {affected} confirmed booking(s) fall on that date - review them "
                "in Bookings and cancel or reschedule as needed.")
    flash(msg, "success")
    return redirect(url_for("admin.availability"))


@bp.route("/availability/closures/<int:closure_id>/delete", methods=["POST"])
def delete_closure(closure_id):
    AvailabilityRepository(g.db).delete_closure(closure_id)
    flash("Closure removed.", "success")
    return redirect(url_for("admin.availability"))


# ------------------------------------------------------------------ settings
@bp.route("/settings", methods=["GET", "POST"])
def settings():
    repo = SettingsRepository(g.db)
    if request.method == "POST":
        try:
            values = {
                "registration_enabled": bool(request.form.get("registration_enabled")),
                "max_advance_days": parse_int(request.form.get("max_advance_days"),
                                              "Advance booking window", 1, 365),
                "max_active_bookings": parse_int(request.form.get("max_active_bookings"),
                                                 "Upcoming bookings limit", 1, 50),
                "max_duration_minutes": parse_int(request.form.get("max_duration_minutes"),
                                                  "Maximum booking length", 30, 720),
            }
            if values["max_duration_minutes"] % 30:
                raise ValidationError("Maximum booking length must be a multiple of 30 minutes.")
        except ValidationError as err:
            flash(str(err), "error")
        else:
            for key, value in values.items():
                repo.set(key, value)
            flash("Settings saved.", "success")
            return redirect(url_for("admin.settings"))
    return render_template("admin/settings.html", s={
        "registration_enabled": repo.get_bool("registration_enabled"),
        "max_advance_days": repo.get_int("max_advance_days"),
        "max_active_bookings": repo.get_int("max_active_bookings"),
        "max_duration_minutes": repo.get_int("max_duration_minutes"),
    })


# --------------------------------------------------------------------- users
@bp.route("/users")
def users():
    return render_template("admin/users.html",
                           rows=UserRepository(g.db).search(request.args.get("q", "")),
                           q=request.args.get("q", ""))


@bp.route("/users/<int:user_id>/role", methods=["POST"])
def set_role(user_id):
    repo = UserRepository(g.db)
    role = request.form.get("role")
    target = repo.get(user_id)
    if target is None or role not in ("student", "staff", "admin"):
        abort(400)
    if target["role"] == "admin" and role != "admin" and repo.count_admins() <= 1:
        flash("There must be at least one admin.", "error")
    else:
        repo.set_role(user_id, role)
        flash(f"{target['full_name']} is now {role}.", "success")
    return redirect(url_for("admin.users", q=request.args.get("q", "")))


@bp.route("/users/<int:user_id>/delete", methods=["POST"])
def delete_user(user_id):
    repo = UserRepository(g.db)
    target = repo.get(user_id)
    if target is None:
        abort(404)
    if target["user_id"] == g.user["user_id"]:
        flash("You can't delete your own account from here.", "error")
    else:
        repo.delete(user_id)
        flash(f"{target['full_name']} and their booking history were deleted.", "success")
    return redirect(url_for("admin.users"))
