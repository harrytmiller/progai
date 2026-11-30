"""Admin area: booking CRUD, resources and their hours, availability, settings,
users and student records, analytics, the activity log and the email outbox.
Every route requires an admin account (the 'manage_bookings' permission)."""

import csv
import io
import logging
import sqlite3
from datetime import timedelta

from flask import (Blueprint, Response, abort, flash, g, redirect, render_template, request,
                   url_for)

from ..charts import bar_chart, heatmap, line_chart
from ..db import DEFAULT_SETTINGS, transaction
from ..repositories import (AvailabilityRepository, BookingRepository, DepartmentRepository,
                            EmailRepository, EventRepository, ResourceRepository,
                            SettingsRepository, UserRepository, WaitlistRepository)
from ..services import BookingError, BookingRequest
from ..services.analytics import DATASETS, AnalyticsService
from ..validation import (BOOKING_REASONS, ValidationError, iso, parse_bool, parse_choice,
                          parse_date, parse_end_time, parse_id_in, parse_int,
                          parse_optional_date, parse_optional_int, parse_time, safe_csv_cell,
                          validate_email, validate_name, validate_optional_text,
                          validate_reason, validate_university_id)
from . import account_service, admin_required, booking_service, now, run_once

bp = Blueprint("admin", __name__, url_prefix="/admin")
log = logging.getLogger("booking.admin")
PAGE_SIZE = 25


@bp.before_request
@admin_required
def guard():
    """Applies admin_required to every route in this blueprint."""
    return None


def _today():
    return now().date()


def _csv_response(filename, header, rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    for row in rows:
        writer.writerow([safe_csv_cell(v) for v in row])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})


# ---------------------------------------------------------------- home
@bp.route("/")
def dashboard():
    """The admin area opens on the bookings list."""
    return redirect(url_for("admin.bookings"))


# ------------------------------------------------------------------ bookings
def _booking_filters(show_errors=True):
    """Validated filters from the query string. A bad value is dropped (and
    explained) instead of breaking the page."""
    a = request.args
    parsers = {
        "type_id": lambda: parse_optional_int(a.get("type_id"), "Type", 1),
        "resource_id": lambda: parse_optional_int(a.get("resource_id"), "Resource", 1),
        "status_id": lambda: parse_optional_int(a.get("status_id"), "Status", 1, 4),
        "department_id": lambda: parse_optional_int(a.get("department_id"), "Department", 1),
        "date_from": lambda: iso(parse_optional_date(a.get("from"), "From date")),
        "date_to": lambda: iso(parse_optional_date(a.get("to"), "To date")),
    }
    filters = {"text": (a.get("q") or "").strip()[:100] or None}
    for key, parse in parsers.items():
        try:
            filters[key] = parse()
        except ValidationError as err:
            filters[key] = None
            if show_errors:
                flash(f"{err} That filter was ignored.", "error")
    return filters


@bp.route("/bookings")
def bookings():
    repo = BookingRepository(g.db)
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
    rows, _ = BookingRepository(g.db).search(**_booking_filters(show_errors=False), limit=None,
                                             order="oldest")
    columns = ["booking_id", "booking_date", "start_time", "end_time", "status",
               "resource_name", "resource_type", "university_id", "full_name",
               "user_department", "course", "reason", "attendees", "checked_in_at",
               "created_at"]
    return _csv_response("bookings.csv", columns, ([r[c] for c in columns] for r in rows))


def _request_from_form(form):
    start = parse_time(form.get("start_time"), "Start time")
    end = parse_end_time(form.get("end_time"), "End time")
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
            uni_id = validate_university_id(form.get("university_id"))
            user = UserRepository(g.db).get_by_university_id(uni_id)
            if user is None or user["anonymised_at"]:
                raise ValidationError(f"No user with University ID '{uni_id}'.")
            req = _request_from_form(form)

            def action():
                booking_id = booking_service().create(user["user_id"], req, enforce_policy=False,
                                                      actor_id=g.user["user_id"])
                flash(f"Booking #{booking_id} created for {user['full_name']}.", "success")
                return url_for("admin.bookings")
            url, duplicate = run_once(form.get("form_token"), action)
        except ValidationError as err:
            flash(str(err), "error")
        except BookingError as err:
            for p in err.problems:
                flash(p, "error")
        else:
            if duplicate:
                flash("That booking was already created.", "info")
            return redirect(url)
    return render_template("admin/booking_form.html", form=form, booking=None, events=[],
                           **_form_context())


@bp.route("/bookings/<int:booking_id>", methods=["GET", "POST"])
def edit_booking(booking_id):
    service = booking_service()
    booking = service.bookings.get(booking_id)
    if booking is None:
        abort(404)
    form = request.form if request.method == "POST" else dict(booking)
    if request.method == "POST":
        try:
            req = _request_from_form(form)
            new_status = parse_int(form.get("status_id"), "Status", 1, 4)
            service.admin_update(booking_id, req, new_status, actor_id=g.user["user_id"])
        except ValidationError as err:
            flash(str(err), "error")
        except BookingError as err:
            for p in err.problems:
                flash(p, "error")
        else:
            flash(f"Booking #{booking_id} updated.", "success")
            return redirect(url_for("admin.bookings"))
    return render_template("admin/booking_form.html", form=form, booking=booking,
                           events=service.events.for_booking(booking_id), **_form_context())


@bp.route("/bookings/<int:booking_id>/cancel", methods=["POST"])
def cancel_booking(booking_id):
    try:
        booking_service().cancel(booking_id, actor_id=g.user["user_id"], is_admin=True,
                                 reason=validate_optional_text(request.form.get("reason"),
                                                               "Reason", 200) or None)
        flash(f"Booking #{booking_id} cancelled. The person has been notified.", "success")
    except (BookingError, ValidationError) as err:
        flash(str(err), "error")
    target = request.referrer if (request.referrer or "").startswith(request.host_url) else None
    return redirect(target or url_for("admin.bookings"))


@bp.route("/bookings/<int:booking_id>/delete", methods=["POST"])
def delete_booking(booking_id):
    try:
        booking_service().delete(booking_id, actor_id=g.user["user_id"])
    except BookingError:
        abort(404)
    flash(f"Booking #{booking_id} permanently deleted (the activity log keeps a record).",
          "success")
    return redirect(url_for("admin.bookings"))


@bp.route("/series/<int:series_id>/cancel", methods=["POST"])
def cancel_series(series_id):
    try:
        count = booking_service().cancel_series(series_id, request.form.get("from_date")
                                                or _today().isoformat(), g.user["user_id"])
        flash(f"Cancelled {count} remaining booking(s) in the series.", "success")
    except (BookingError, ValidationError) as err:
        flash(str(err), "error")
    return redirect(url_for("admin.bookings"))


# ----------------------------------------------------------------- resources
@bp.route("/resources")
def resources():
    repo = ResourceRepository(g.db)
    try:
        type_id = parse_optional_int(request.args.get("type_id"), "Type", 1)
    except ValidationError:
        type_id = None
    rows = repo.list(type_id=type_id)
    return render_template("admin/resources.html", rows=rows, types=repo.types(), type_id=type_id)


def _resource_from_form(form, types, departments):
    name = validate_name(form.get("name"), "Name", 80)
    type_id = parse_int(form.get("type_id"), "Type", 1)
    if type_id not in {t["type_id"] for t in types}:
        raise ValidationError("Choose a resource type.")
    return dict(name=name, type_id=type_id,
                location=validate_optional_text(form.get("location"), "Location", 120),
                capacity=parse_int(form.get("capacity"), "Capacity", 1, 500),
                accessible=parse_bool(form.get("accessible")),
                department_id=parse_id_in(form.get("department_id"),
                                          {d["department_id"] for d in departments},
                                          "Department"),
                active=parse_bool(form.get("active")))


DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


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
        except sqlite3.IntegrityError:
            flash("A resource with that name already exists.", "error")
        else:
            flash(f"Resource '{data['name']}' saved.", "success")
            return redirect(url_for("admin.resources"))
    availability = AvailabilityRepository(g.db)
    return render_template("admin/resource_form.html", form=form, resource=resource,
                           types=types, departments=departments, day_names=DAY_NAMES,
                           campus_hours=availability.opening_hours(),
                           own_hours=availability.resource_hours(resource_id) if resource else {},
                           booking_count=repo.booking_count(resource_id) if resource else 0)


@bp.route("/resources/<int:resource_id>/hours", methods=["POST"])
def resource_hours(resource_id):
    if ResourceRepository(g.db).get(resource_id) is None:
        abort(404)
    repo = AvailabilityRepository(g.db)
    try:
        updates = []
        for dow in range(7):
            if not parse_bool(request.form.get(f"custom_{dow}")):
                updates.append((dow, None))
                continue
            closed = parse_bool(request.form.get(f"closed_{dow}"))
            open_t = parse_time(request.form.get(f"open_{dow}") or "00:00", f"{DAY_NAMES[dow]} opening")
            close_t = parse_end_time(request.form.get(f"close_{dow}") or "00:00",
                                     f"{DAY_NAMES[dow]} closing")
            if not closed and close_t <= open_t:
                raise ValidationError(f"{DAY_NAMES[dow]}: closing time must be after opening.")
            updates.append((dow, (open_t, close_t, closed)))
    except ValidationError as err:
        flash(str(err), "error")
    else:
        with transaction(g.db):
            for dow, hours in updates:
                if hours is None:
                    repo.clear_resource_hours(resource_id, dow)
                else:
                    repo.set_resource_hours(resource_id, dow, *hours)
        flash("Opening hours for this resource saved. Existing bookings are not changed.",
              "success")
    return redirect(url_for("admin.edit_resource", resource_id=resource_id))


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
@bp.route("/availability", methods=["GET", "POST"])
def availability():
    repo = AvailabilityRepository(g.db)
    if request.method == "POST":
        try:
            updates = []
            for dow in range(7):
                closed = parse_bool(request.form.get(f"closed_{dow}"))
                open_t = parse_time(request.form.get(f"open_{dow}"), f"{DAY_NAMES[dow]} opening")
                close_t = parse_end_time(request.form.get(f"close_{dow}"),
                                         f"{DAY_NAMES[dow]} closing")
                if not closed and close_t <= open_t:
                    raise ValidationError(f"{DAY_NAMES[dow]}: closing time must be after opening.")
                updates.append((dow, open_t, close_t, closed))
        except ValidationError as err:
            flash(str(err), "error")
        else:
            with transaction(g.db):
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
    form = request.form
    try:
        result = booking_service().add_closure(
            parse_date(form.get("closure_date"), "Closure date"),
            resource_id=parse_id_in(form.get("resource_id"),
                                    {r["resource_id"] for r in ResourceRepository(g.db).list()},
                                    "Resource"),
            reason=validate_optional_text(form.get("reason"), "Reason", 120),
            start_time=(form.get("start_time") or "").strip() or None,
            end_time=(form.get("end_time") or "").strip() or None,
            cancel_affected=parse_bool(form.get("cancel_affected")),
            actor_id=g.user["user_id"])
    except (ValidationError, BookingError) as err:
        flash(str(err), "error")
        return redirect(url_for("admin.availability"))
    msg = "Closure added."
    if result["cancelled"]:
        msg += (f" {result['cancelled']} booking(s) on that date were cancelled and the people "
                "affected have been notified.")
    elif result["affected"]:
        msg += (f" {result['affected']} confirmed booking(s) fall in that closure - review them "
                "in Bookings, or remove the closure and add it again with 'cancel affected'.")
    flash(msg, "success")
    return redirect(url_for("admin.availability"))


@bp.route("/availability/closures/<int:closure_id>/delete", methods=["POST"])
def delete_closure(closure_id):
    AvailabilityRepository(g.db).delete_closure(closure_id)
    flash("Closure removed.", "success")
    return redirect(url_for("admin.availability"))


# ------------------------------------------------------------------ settings
NUMERIC_SETTINGS = {   # key: (label, minimum, maximum)
    "max_advance_days": ("Students: book up to this many days ahead", 1, 365),
    "max_active_bookings": ("Students: upcoming bookings at once", 1, 50),
    "max_duration_minutes": ("Students: longest single booking (minutes)", 30, 720),
    "staff_max_advance_days": ("Staff: book up to this many days ahead", 1, 365),
    "staff_max_active_bookings": ("Staff: upcoming bookings at once", 1, 200),
    "staff_max_duration_minutes": ("Staff: longest single booking (minutes)", 30, 1440),
    "checkin_opens_minutes": ("Check-in opens this many minutes before the start", 0, 120),
    "checkin_grace_minutes": ("Check-in closes this many minutes after the start", 5, 120),
    "max_no_shows": ("No-shows that pause booking (0 = never)", 0, 50),
    "no_show_window_days": ("... counted over this many days", 1, 365),
    "reminder_hours": ("Send reminders this many hours before", 1, 168),
    "retention_days": ("Anonymise people inactive for this many days", 90, 3650),
    "lockout_threshold": ("Failed logins before a temporary lock", 3, 50),
    "lockout_minutes": ("Lock lasts this many minutes", 1, 1440),
}
BOOL_SETTINGS = {
    "registration_enabled": "Allow new students to register",
    "checkin_required": "Require check-in (no check-in = no-show)",
    "waitlist_enabled": "Waiting list for fully booked times",
    "require_admin_mfa": "Admins must use two-step sign-in",
}


@bp.route("/settings", methods=["GET", "POST"])
def settings():
    repo = SettingsRepository(g.db)
    if request.method == "POST":
        try:
            values = {key: parse_bool(request.form.get(key)) for key in BOOL_SETTINGS}
            for key, (label, low, high) in NUMERIC_SETTINGS.items():
                raw = request.form.get(key)
                values[key] = (repo.get_int(key, int(DEFAULT_SETTINGS[key])) if raw in (None, "")
                               else parse_int(raw, label, low, high))
            for key in ("max_duration_minutes", "staff_max_duration_minutes"):
                if values[key] % 30:
                    raise ValidationError("Booking lengths must be a multiple of 30 minutes.")
        except ValidationError as err:
            flash(str(err), "error")
        else:
            with transaction(g.db):
                for key, value in values.items():
                    repo.set(key, value)
            log.info("Settings changed by user %s", g.user["user_id"])
            flash("Settings saved.", "success")
            return redirect(url_for("admin.settings"))
    return render_template(
        "admin/settings.html",
        numeric=[(k, label, low, high, repo.get_int(k)) for k, (label, low, high)
                 in NUMERIC_SETTINGS.items()],
        booleans=[(k, label, repo.get_bool(k)) for k, label in BOOL_SETTINGS.items()])


# --------------------------------------------------------------------- users
@bp.route("/users")
def users():
    q = request.args.get("q", "")
    role = request.args.get("role") if request.args.get("role") in ("student", "staff", "admin") \
        else None
    return render_template("admin/users.html", rows=UserRepository(g.db).search(q, role),
                           q=q, role=role)


def _user_or_404(user_id):
    user = UserRepository(g.db).get(user_id)
    if user is None:
        abort(404)
    return user


@bp.route("/users/<int:user_id>")
def user_record(user_id):
    user = _user_or_404(user_id)
    service = booking_service()
    bookings = BookingRepository(g.db).for_user(user_id)
    return render_template(
        "admin/user_record.html", user=user, bookings=list(reversed(bookings)),
        counts=BookingRepository(g.db).status_counts_for_user(user_id),
        no_shows=service.no_show_status(user_id),
        waitlist=WaitlistRepository(g.db).for_user(user_id),
        departments=DepartmentRepository(g.db).list(), today=_today().isoformat())


@bp.route("/users/<int:user_id>/details", methods=["POST"])
def user_details(user_id):
    _user_or_404(user_id)
    form = request.form
    try:
        values = dict(full_name=validate_name(form.get("full_name")),
                      email=validate_email(form.get("email")),
                      university_id=validate_university_id(form.get("university_id")),
                      department_id=parse_id_in(form.get("department_id"),
                                                DepartmentRepository(g.db).ids(), "Department"),
                      course=validate_optional_text(form.get("course"), "Course") or None)
        UserRepository(g.db).update_identity(user_id, **values)
    except ValidationError as err:
        flash(str(err), "error")
    except sqlite3.IntegrityError:
        flash("That email or University ID is already used by another person.", "error")
    else:
        flash("Details saved.", "success")
    return redirect(url_for("admin.user_record", user_id=user_id))


@bp.route("/users/<int:user_id>/suspend", methods=["POST"])
def suspend_user(user_id):
    _user_or_404(user_id)
    try:
        until = parse_date(request.form.get("until"), "Suspended until")
        if until < _today():
            raise ValidationError("Choose a date from today onwards.")
        reason = validate_optional_text(request.form.get("reason"), "Reason", 200)
    except ValidationError as err:
        flash(str(err), "error")
    else:
        UserRepository(g.db).set_suspension(user_id, until.isoformat(), reason or None)
        booking_service().notifier.notify(
            user_id, "Your booking access is suspended",
            f"You can't make new bookings until {until:%A} {until.day} {until:%B %Y}"
            + (f". Reason: {reason}" if reason else "") + ". Existing bookings are kept.",
            "/account/")
        log.info("User %s suspended until %s by %s", user_id, until, g.user["user_id"])
        flash("Booking suspended for this person.", "success")
    return redirect(url_for("admin.user_record", user_id=user_id))


@bp.route("/users/<int:user_id>/unsuspend", methods=["POST"])
def unsuspend_user(user_id):
    _user_or_404(user_id)
    UserRepository(g.db).set_suspension(user_id, None, None)
    flash("Suspension lifted.", "success")
    return redirect(url_for("admin.user_record", user_id=user_id))


@bp.route("/users/<int:user_id>/no-shows/reset", methods=["POST"])
def reset_no_shows(user_id):
    _user_or_404(user_id)
    UserRepository(g.db).reset_no_shows(user_id, now().isoformat(timespec="minutes"))
    flash("Past no-shows forgiven: they no longer count towards the limit.", "success")
    return redirect(url_for("admin.user_record", user_id=user_id))


@bp.route("/users/<int:user_id>/no-shows/exempt", methods=["POST"])
def exempt_no_shows(user_id):
    _user_or_404(user_id)
    exempt = parse_bool(request.form.get("exempt"))
    UserRepository(g.db).set_no_show_exempt(user_id, exempt)
    flash("No-show exemption " + ("on (for example an agreed accessibility need)."
                                  if exempt else "removed."), "success")
    return redirect(url_for("admin.user_record", user_id=user_id))


@bp.route("/users/<int:user_id>/role", methods=["POST"])
def set_role(user_id):
    repo = UserRepository(g.db)
    target = _user_or_404(user_id)
    try:
        role = parse_choice(request.form.get("role"), {"student", "staff", "admin"}, "Role")
    except ValidationError:
        abort(400)
    if target["role"] == "admin" and role != "admin" and repo.count_admins() <= 1:
        flash("There must be at least one admin.", "error")
    else:
        repo.set_role(user_id, role)
        log.info("User %s role set to %s by %s", user_id, role, g.user["user_id"])
        flash(f"{target['full_name']} is now {role}.", "success")
    return redirect(url_for("admin.users", q=request.args.get("q", "")))


@bp.route("/users/<int:user_id>/delete", methods=["POST"])
def delete_user(user_id):
    target = _user_or_404(user_id)
    if target["user_id"] == g.user["user_id"]:
        flash("You can't delete your own account from here.", "error")
        return redirect(url_for("admin.users"))
    if target["role"] == "admin" and UserRepository(g.db).count_admins() <= 1:
        flash("There must be at least one admin.", "error")
        return redirect(url_for("admin.users"))
    outcome = account_service().delete_or_anonymise(user_id, g.user["user_id"])
    if outcome == "anonymised":
        flash(f"{target['full_name']}'s personal details were erased. Their bookings stay in "
              "the history anonymously, so reports don't change.", "success")
    else:
        flash(f"{target['full_name']} was deleted.", "success")
    return redirect(url_for("admin.users"))


# ------------------------------------------------------------------ analytics
def analytics_filters(default_days=28):
    """Date range (default: the last 4 weeks) and optional filters."""
    today = _today()
    try:
        date_from = parse_optional_date(request.args.get("from"), "From date") \
            or today - timedelta(days=default_days - 1)
        date_to = parse_optional_date(request.args.get("to"), "To date") or today
        if date_to < date_from:
            raise ValidationError("The end date must be after the start date.")
        if (date_to - date_from).days > 366:
            raise ValidationError("Choose a period of at most one year.")
        department_id = parse_optional_int(request.args.get("department_id"), "Department", 1)
        type_id = parse_optional_int(request.args.get("type_id"), "Type", 1)
    except ValidationError as err:
        flash(str(err), "error")
        date_from, date_to = today - timedelta(days=default_days - 1), today
        department_id = type_id = None
    return {"date_from": date_from, "date_to": date_to, "department_id": department_id,
            "type_id": type_id}


def build_charts(report):
    """Each chart with the same numbers as a table (so nothing relies on seeing the chart)."""
    util, weekly = report["utilisation"], report["weekly"]
    nos, lead = report["no_shows_by_resource"], report["lead_time"]
    by_type, by_dept = report["by_type"], report["by_department"]
    return {
        "utilisation": {
            "svg": bar_chart([{"label": u["name"], "value": u["utilisation"],
                               "hint": f"{u['name']}: {u['utilisation']:.1%} "
                                       f"({u['booked_minutes'] / 60:.1f} of "
                                       f"{u['open_minutes'] / 60:.0f} open hours)"} for u in util],
                             "Utilisation by resource", value_format="{:.1%}",
                             max_value=max([u["utilisation"] for u in util] + [0.01])),
            "headers": ["Resource", "Type", "Hours held", "Open hours", "Utilisation"],
            "rows": [[u["name"], u["resource_type"], f"{u['booked_minutes'] / 60:.1f}",
                      f"{u['open_minutes'] / 60:.0f}", f"{u['utilisation']:.1%}"] for u in util]},
        "heatmap": {"svg": heatmap(report["heatmap"]["cells"],
                                   "Busiest times (bookings held per hour)"),
                    "headers": [], "rows": []},
        "weekly": {"svg": line_chart([{"label": w["label"][-3:] + ("*" if w["partial"] else ""),
                                       "value": w["count"]} for w in weekly],
                                     "Bookings per week"),
                   "headers": ["Week", "Starts", "Bookings", "Cancelled", "Full week?"],
                   "rows": [[w["label"], w["week_start"], w["count"], w["cancelled"],
                             "partial" if w["partial"] else "yes"] for w in weekly]},
        "no_shows": {"svg": bar_chart([{"label": r["label"], "value": r["rate"],
                                        "hint": f"{r['label']}: {r['no_shows']} of {r['resolved']}"}
                                       for r in nos], "No-show rate by resource",
                                      value_format="{:.0%}", max_value=1),
                     "headers": ["Resource", "No-shows", "Known outcomes", "Rate"],
                     "rows": [[r["label"], r["no_shows"], r["resolved"], f"{r['rate']:.0%}"]
                              for r in nos]},
        "by_type": {"svg": bar_chart([{"label": r["label"], "value": r["count"]} for r in by_type],
                                     "Bookings by resource type"),
                    "headers": ["Type", "Bookings"],
                    "rows": [[r["label"], r["count"]] for r in by_type]},
        "by_department": {"svg": bar_chart([{"label": r["label"], "value": r["count"]}
                                            for r in by_dept], "Bookings by department"),
                          "headers": ["Department", "Bookings"],
                          "rows": [[r["label"], r["count"]] for r in by_dept]},
        "lead_time": {"svg": bar_chart([{"label": r["label"], "value": r["count"]} for r in lead],
                                       "How far ahead people book"),
                      "headers": ["Booked", "Bookings"],
                      "rows": [[r["label"], r["count"]] for r in lead]},
    }


@bp.route("/analytics")
def analytics():
    filters = analytics_filters()
    report = AnalyticsService(g.db, now).report(**filters)
    return render_template("admin/analytics.html", report=report, charts=build_charts(report),
                           filters=filters, departments=DepartmentRepository(g.db).list(),
                           types=ResourceRepository(g.db).types(), datasets=list(DATASETS),
                           export_endpoint="admin.export_analytics", staff_view=False)


@bp.route("/analytics/export/<dataset>.csv")
def export_analytics(dataset):
    if dataset not in DATASETS:
        abort(404)
    filters = analytics_filters()
    report = AnalyticsService(g.db, now).report(**filters)
    header, rows = DATASETS[dataset]
    return _csv_response(f"{dataset}_{iso(filters['date_from'])}_{iso(filters['date_to'])}.csv",
                         header, rows(report))


# ------------------------------------------------------- activity and outbox
@bp.route("/activity")
def activity():
    action = request.args.get("action") or None
    return render_template("admin/activity.html",
                           rows=EventRepository(g.db).recent(200, action=action), action=action)


@bp.route("/outbox")
def outbox():
    return render_template("admin/outbox.html", rows=EmailRepository(g.db).recent(100))

