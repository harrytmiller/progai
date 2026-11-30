"""Staff area: bookings for your department's resources, attendance, recurring
bookings and department analytics. Admins can use it too (for every department)."""

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from ..permissions import can, can_manage_resource_bookings
from ..repositories import (BookingRepository, DepartmentRepository, ResourceRepository,
                            UserRepository)
from ..services import BookingError
from ..services.analytics import DATASETS, AnalyticsService
from ..validation import (BOOKING_REASONS, ValidationError, parse_bool, parse_date, parse_end_time,
                          parse_int, parse_optional_date, parse_time, validate_reason,
                          validate_university_id)
from . import booking_service, now, permission_required, run_once
from .admin import _csv_response, analytics_filters, build_charts

bp = Blueprint("staff", __name__, url_prefix="/staff")


def _department_scope():
    """Admins see every department (None); staff only their own."""
    return None if can(g.user, "manage_bookings") else g.user["department_id"]


def _my_resources():
    scope = _department_scope()
    if scope is None and not can(g.user, "manage_bookings"):
        return []
    return ResourceRepository(g.db).list(department_id=scope)


@bp.route("/")
@permission_required("view_department_bookings")
def index():
    try:
        day = parse_optional_date(request.args.get("date"), "Date") or now().date()
    except ValidationError as err:
        flash(str(err), "error")
        day = now().date()
    scope = _department_scope()
    rows = []
    if scope is not None or can(g.user, "manage_bookings"):
        rows, _ = BookingRepository(g.db).search(date_from=day.isoformat(),
                                                 date_to=day.isoformat(),
                                                 resource_department_id=scope, limit=None,
                                                 order="oldest")
    department = next((d["name"] for d in DepartmentRepository(g.db).list()
                       if d["department_id"] == g.user["department_id"]), None)
    return render_template("staff/index.html", rows=rows, day=day, department=department,
                           no_department=scope is None and not can(g.user, "manage_bookings"),
                           now=now())


@bp.route("/bookings/<int:booking_id>/attendance", methods=["POST"])
@permission_required("mark_attendance")
def attendance(booking_id):
    booking = BookingRepository(g.db).get(booking_id)
    if booking is None:
        abort(404)
    if not can_manage_resource_bookings(g.user, booking["resource_department_id"]):
        abort(403, "That resource belongs to another department.")
    attended = parse_bool(request.form.get("attended"))
    try:
        booking_service().mark_attendance(booking_id, attended, g.user["user_id"])
        flash(f"#{booking_id}: marked as {'attended' if attended else 'no-show'}.", "success")
    except BookingError as err:
        flash(str(err), "error")
    return redirect(url_for("staff.index", date=booking["booking_date"]))


@bp.route("/recurring", methods=["GET", "POST"])
@permission_required("create_recurring")
def recurring():
    form = request.form if request.method == "POST" else {"occurrences": 10, "interval_weeks": 1,
                                                          "attendees": 1}
    result = None
    if request.method == "POST":
        try:
            user_id = g.user["user_id"]
            if form.get("university_id"):
                if not can(g.user, "manage_bookings"):
                    raise ValidationError("Only admins can book series for other people.")
                person = UserRepository(g.db).get_by_university_id(
                    validate_university_id(form.get("university_id")))
                if person is None:
                    raise ValidationError("No one has that University ID.")
                user_id = person["user_id"]
            resource_id = parse_int(form.get("resource_id"), "Resource", 1)
            resource = ResourceRepository(g.db).get(resource_id)
            if resource is None or (not can(g.user, "manage_bookings")
                                    and resource["department_id"] not in (None,
                                                                          g.user["department_id"])):
                raise ValidationError("Choose a shared resource or one from your department.")
            args = dict(user_id=user_id, resource_id=resource_id,
                        first_date=parse_date(form.get("first_date"), "First date"),
                        start_time=parse_time(form.get("start_time"), "Start time"),
                        end_time=parse_end_time(form.get("end_time"), "End time"),
                        occurrences=parse_int(form.get("occurrences"), "Number of dates", 2, 52),
                        interval_weeks=parse_int(form.get("interval_weeks"), "Repeat every", 1, 2),
                        reason=validate_reason(form.get("reason")),
                        attendees=parse_int(form.get("attendees") or 1, "People", 1, 500),
                        actor_id=g.user["user_id"])
            holder = {}

            def action():
                holder["result"] = booking_service().create_series(**args)
                return url_for("staff.recurring")
            _, duplicate = run_once(form.get("form_token"), action)
            result = holder.get("result")
            if duplicate:
                flash("That series was already created.", "info")
        except ValidationError as err:
            flash(str(err), "error")
        except BookingError as err:
            for p in err.problems:
                flash(p, "error")
    return render_template("staff/recurring.html", form=form, result=result,
                           resources=[r for r in ResourceRepository(g.db).list(active_only=True)
                                      if can(g.user, "manage_bookings")
                                      or r["department_id"] in (None, g.user["department_id"])],
                           reasons=BOOKING_REASONS, today=now().date())


@bp.route("/analytics")
@permission_required("view_department_analytics")
def analytics():
    filters = analytics_filters()
    scope = _department_scope()
    if scope is None and not can(g.user, "manage_bookings"):
        flash("Your account has no department, so there is nothing to show.", "error")
        return redirect(url_for("staff.index"))
    report = AnalyticsService(g.db, now).report(**filters, resource_department_id=scope)
    return render_template("staff/analytics.html", report=report, charts=build_charts(report),
                           filters=filters, departments=DepartmentRepository(g.db).list(),
                           types=ResourceRepository(g.db).types(), datasets=list(DATASETS),
                           export_endpoint="staff.export_analytics", staff_view=True)


@bp.route("/analytics/export/<dataset>.csv")
@permission_required("view_department_analytics")
def export_analytics(dataset):
    if dataset not in DATASETS:
        abort(404)
    scope = _department_scope()
    if scope is None and not can(g.user, "manage_bookings"):
        abort(403)
    filters = analytics_filters()
    report = AnalyticsService(g.db, now).report(**filters, resource_department_id=scope)
    header, rows = DATASETS[dataset]
    return _csv_response(f"{dataset}.csv", header, rows(report))
