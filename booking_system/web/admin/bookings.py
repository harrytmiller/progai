"""Admin: bookings - search and export, on-behalf bookings, editing and
cancelling, device holds and releases, recurring series."""


from urllib.parse import urlsplit

from flask import (
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from ... import codes
from ...db import CATEGORY_LABELS, Status
from ...repositories import (
    BOOKING_ORDERS,
    BookingRepository,
    DepartmentRepository,
    ResourceRepository,
    UserRepository,
)
from ...services import BookingError, BookingRequest
from ...validation import (
    BOOKING_REASONS,
    ValidationError,
    iso,
    parse_bool,
    parse_choice,
    parse_date,
    parse_end_time,
    parse_int,
    parse_optional_date,
    parse_optional_int,
    parse_time,
    validate_institutional_id,
    validate_optional_text,
    validate_reason,
)
from .. import (
    booking_service,
    run_once,
    safe_redirect_target,
)
from ..reporting import csv_response
from .shared import (
    BOOKING_MODES,
    PAGE_SIZE,
    SORTS,
    _page,
    _today,
    bp,
)


# ------------------------------------------------------------------ bookings
def _booking_filters(show_errors=True):
    """Validated filters from the query string. A bad value is dropped (and
    explained) instead of breaking the page."""
    a = request.args
    parsers = {
        "type_id": lambda: parse_optional_int(a.get("type_id"), "Type", 1),
        "resource_id": lambda: parse_optional_int(a.get("resource_id"), "Resource", 1),
        "status_id": lambda: parse_optional_int(a.get("status_id"), "Status", 1,
                                                len(Status.NAMES)),
        "department_id": lambda: parse_optional_int(a.get("department_id"), "Department", 1),
        "date_from": lambda: iso(parse_optional_date(a.get("from"), "From date")),
        "date_to": lambda: iso(parse_optional_date(a.get("to"), "To date")),
        "category": lambda: a.get("category") and parse_choice(a.get("category"),
                                                               CATEGORY_LABELS, "Category"),
        "role": lambda: a.get("role") and parse_choice(a.get("role"), ("student", "staff"),
                                                       "Booker role"),
        "mode": lambda: a.get("mode") and parse_choice(a.get("mode"), BOOKING_MODES,
                                                       "Booking mode"),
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
    page = _page()
    filters = _booking_filters()
    sort = request.args.get("sort") if request.args.get("sort") in BOOKING_ORDERS else "newest"
    rows, total = repo.search(**filters, limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE,
                              order=sort)
    args = {k: v for k, v in request.args.items() if k != "page"}
    return render_template(
        "admin/bookings.html", rows=rows, total=total, page=page,
        pages=max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1), args=args,
        types=ResourceRepository(g.db).types(), categories=CATEGORY_LABELS,
        modes=BOOKING_MODES, sorts=SORTS,
        resources=ResourceRepository(g.db).list(),
        statuses=repo.statuses(), departments=DepartmentRepository(g.db).list(),
    )


EXPORT_MAX_ROWS = 50_000   # roughly 15 MB; bigger exports go in parts by date range


@bp.route("/bookings/export.csv")
def export_bookings():
    rows, total = BookingRepository(g.db).search(**_booking_filters(show_errors=False),
                                                 limit=EXPORT_MAX_ROWS, order="oldest")
    if total > EXPORT_MAX_ROWS:
        flash(f"That export would have {total:,} rows; the most in one file is "
              f"{EXPORT_MAX_ROWS:,}. Narrow the dates and export it in parts.", "error")
        return redirect(url_for("admin.bookings", **request.args))
    columns = ["booking_id", "booking_date", "start_time", "end_time", "status",
               "resource_name", "resource_type", "university_id", "full_name",
               "user_department", "course", "reason", "attendees", "checked_in_at",
               "created_at"]
    return csv_response("bookings.csv", columns, ([r[c] for c in columns] for r in rows))


def _request_from_form(form):
    start = parse_time(form.get("start_time"), "Start time")
    end = parse_end_time(form.get("end_time"), "End time")
    return BookingRequest(
        resource_id=parse_int(form.get("resource_id"), "Resource", 1),
        booking_date=parse_date(form.get("booking_date")),
        # a device loan over several days (up to max_loan_days); blank = same day
        end_date=parse_optional_date(form.get("end_date"), "Return date"),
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
            uni_id = validate_institutional_id(form.get("university_id"), "University ID")
            user = UserRepository(g.db).get_by_university_id(uni_id)
            if user is None or user["anonymised_at"]:
                raise ValidationError(f"No user with University ID '{uni_id}'.")
            req = _request_from_form(form)

            def action(key):
                # An admin booking on someone's behalf: no fair-use limits, and the
                # audit log records the admin as the actor ("on_behalf").
                booking_id = booking_service().create(user["user_id"], req, enforce_policy=False,
                                                      actor_id=g.user["user_id"],
                                                      idempotency_key=key)
                flash(f"Booking #{booking_id} created for {user['full_name']}.", "success")
                return url_for("admin.bookings")
            url, duplicate = run_once(form.get("form_token"), action, "admin_create_booking",
                                      {"for": user["user_id"], "request": req.fingerprint()})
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
            new_status = parse_int(form.get("status_id"), "Status", 1, len(Status.NAMES))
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
    # back to the admin page the cancel came from (only ever a path on this site)
    came_from = urlsplit(request.referrer or "")
    target = safe_redirect_target(came_from.path + (f"?{came_from.query}" if came_from.query
                                                     else ""), prefix="/admin/") \
        if came_from.netloc == request.host else None
    return redirect(target or url_for("admin.bookings"))


@bp.route("/bookings/<int:booking_id>/delete", methods=["POST"])
def delete_booking(booking_id):
    try:
        booking_service().delete(booking_id, actor_id=g.user["user_id"])
    except BookingError as err:
        if err.code == codes.NOT_FOUND:
            abort(404)
        flash(str(err), "error")
        return redirect(url_for("admin.edit_booking", booking_id=booking_id))
    flash(f"Booking #{booking_id} permanently deleted (the activity log keeps a record).",
          "success")
    return redirect(url_for("admin.bookings"))


# ------------------------------------------------------- device hold / release
@bp.route("/bookings/<int:booking_id>/hold", methods=["POST"])
def hold_booking(booking_id):
    service = booking_service()
    try:
        service.hold_device(booking_id, request.form.get("days"), request.form.get("reason"),
                            g.user["user_id"])
        until = service.bookings.get(booking_id)["hold_until"]
        flash(f"Device kept for booking #{booking_id} until {until.replace('T', ' ')}; the "
              "person has been told.", "success")
    except (ValidationError, BookingError) as err:
        flash(str(err), "error")
    return redirect(url_for("admin.edit_booking", booking_id=booking_id))


@bp.route("/bookings/<int:booking_id>/release", methods=["POST"])
def release_booking(booking_id):
    no_show = parse_bool(request.form.get("counts_as_no_show"))
    try:
        booking_service().release_device(booking_id, g.user["user_id"],
                                         request.form.get("reason"), counts_as_no_show=no_show)
        flash(f"Booking #{booking_id} released" + (" and counted as a no-show." if no_show
                                                   else " (no penalty)."), "success")
    except (ValidationError, BookingError) as err:
        flash(str(err), "error")
    return redirect(url_for("admin.edit_booking", booking_id=booking_id))



@bp.route("/series/<int:series_id>/cancel", methods=["POST"])
def cancel_series(series_id):
    try:
        count = booking_service().cancel_series(series_id, request.form.get("from_date")
                                                or _today().isoformat(), g.user["user_id"])
        flash(f"Cancelled {count} remaining booking(s) in the series.", "success")
    except (BookingError, ValidationError) as err:
        flash(str(err), "error")
    return redirect(url_for("admin.bookings"))
