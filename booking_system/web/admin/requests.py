"""Admin: decisions and loans - the Requests & appeals page, computer
requests, loan extensions, collections and returns."""


from flask import (
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from ...db import Status
from ...repositories import (
    AppealRepository,
    BookingRepository,
    ExtensionRepository,
)
from ...services import BookingError
from ...services.scheduler import recent_runs, run_scheduled_checks
from ...validation import (
    ValidationError,
    parse_date,
    parse_int,
)
from .. import (
    appeal_service,
    base_url,
    booking_service,
    now,
)
from .shared import (
    _back,
    _today,
    bp,
)


# ---------------------------------------------------- loans and computer requests
@bp.route("/loans")
def loans():
    """Pending computer requests, today's device loans to hand over, and
    devices that are out (overdue ones first)."""
    repo = BookingRepository(g.db)
    today = _today().isoformat()
    now_text = now().isoformat(timespec="minutes")
    due_today, _ = repo.search(status_id=Status.CONFIRMED, date_from=today, date_to=today,
                               limit=None, order="oldest")
    started = [b for b in repo.uncollected_devices(today)
               if f"{b['booking_date']}T{b['start_time']}" <= now_text]
    devices = booking_service().devices
    out = []
    for b in repo.checked_out():
        nxt = (repo.upcoming_on_resource(b["resource_id"], now_text, b["booking_id"])
               or [None])[0]
        at_risk = nxt is not None and bool(b["expected_return_at"]) \
            and b["expected_return_at"] < now_text
        out.append({"loan": b, "next": nxt,
                    "units": devices.free_units_for(nxt) if at_risk else []})
    return render_template(
        "admin/loans.html", pending=[b for b in repo.pending_approvals()
                                     if b["booking_type"] == "computer_request"],
        out=out, uncollected=started,
        due_today=[b for b in due_today if b["category"] == "physical_device"],
        now_text=now_text)


def _loan_action(booking_id, action, done):
    try:
        action()
        flash(done, "success")
    except BookingError as err:
        for problem in err.problems:
            flash(problem, "error")
    return _back("admin.loans")


# ------------------------------------------------------------------ requests
@bp.route("/requests")
def requests_page():
    """Everything waiting for an admin's decision in one place: extra
    study-room appointments, specialist equipment, devices, extensions and appeals."""
    pending = BookingRepository(g.db).pending_approvals()
    service = booking_service()
    study, devices = [], []
    for b in pending:
        if b["booking_type"] == "standard":
            day, week = service.study_room_usage(b["user_id"], parse_date(b["booking_date"]),
                                                 b["booking_id"])
            study.append({"b": b, "day": day, "week": week})
        elif b["booking_type"] == "device_loan":
            devices.append({"b": b, "held": service.devices_held(
                b["user_id"], service.request_for(b), b["booking_id"])})
    return render_template(
        "admin/requests.html", study=study, devices=devices,
        device_limit=service.device_limit("staff"),
        computers=[b for b in pending if b["booking_type"] == "computer_request"],
        equipment=[b for b in pending if b["booking_type"] == "equipment_request"],
        extensions=[{"x": x, "b": service.bookings.get(x["booking_id"])}
                    for x in ExtensionRepository(g.db).list("pending")],
        appeals=AppealRepository(g.db).list_with_context("pending"),
        limits={"day": service.settings.get_int("study_room_daily_minutes", 120),
                "week": service.settings.get_int("study_room_weekly_minutes", 420)})


@bp.route("/extensions/<int:extension_id>/decide", methods=["POST"])
def decide_extension(extension_id):
    approve = request.form.get("decision") == "approve"
    try:
        booking_service().decide_extension(extension_id, g.user["user_id"], approve,
                                           (request.form.get("notes") or "")[:1000])
        flash(f"Extension #{extension_id} {'approved' if approve else 'declined'}; the person "
              "has been told.", "success")
    except BookingError as err:
        for problem in err.problems:
            flash(problem, "error")
    return _back("admin.requests_page")


@bp.route("/loans/<int:booking_id>/move-unit", methods=["POST"])
def move_unit(booking_id):
    try:
        resource_id = parse_int(request.form.get("resource_id"), "Unit", 1)
    except ValidationError as err:
        flash(str(err), "error")
        return redirect(url_for("admin.loans"))
    return _loan_action(booking_id, lambda: booking_service().devices.move_to_unit(
        booking_id, resource_id, g.user["user_id"]),
        f"Booking #{booking_id} moved to another unit; the person has been told.")


@bp.route("/loans/<int:booking_id>/approve", methods=["POST"])
def approve_request(booking_id):
    return _loan_action(booking_id, lambda: booking_service().approve(booking_id,
                                                                     g.user["user_id"]),
                        f"Request #{booking_id} approved; the person has been told.")


@bp.route("/loans/<int:booking_id>/reject", methods=["POST"])
def reject_request(booking_id):
    reason = (request.form.get("reason") or "").strip()[:200]
    return _loan_action(booking_id, lambda: booking_service().reject(booking_id,
                                                                    g.user["user_id"], reason),
                        f"Request #{booking_id} declined; the person has been told.")


@bp.route("/loans/<int:booking_id>/checkout", methods=["POST"])
def checkout(booking_id):
    return _loan_action(booking_id, lambda: booking_service().check_out(booking_id,
                                                                       g.user["user_id"]),
                        f"Loan #{booking_id} checked out.")


@bp.route("/loans/<int:booking_id>/return", methods=["POST"])
def return_loan(booking_id):
    return _loan_action(booking_id, lambda: booking_service().return_device(booking_id,
                                                                           g.user["user_id"]),
                        f"Loan #{booking_id} returned.")


# ---------------------------------------------------------- scheduled checks
@bp.route("/scheduled-checks", methods=["GET", "POST"])
def scheduled_checks():
    """Run the scheduled checks now (the same services cron runs), and the
    record of recent runs. A run already going is never started twice."""
    if request.method == "POST":
        summary = run_scheduled_checks(g.db, now, base_url(), trigger="admin",
                                       actor_id=g.user["user_id"])
        if summary["status"] == "skipped":
            flash(f"Not run: {summary['reason']}. Try again in a moment.", "error")
        elif summary["errors"]:
            flash("The checks stopped with an error: " + "; ".join(summary["errors"]), "error")
        else:
            flash(f"Checks complete. Bookings evaluated: {summary['bookings_evaluated']}; "
                  f"reminders queued: {summary['reminders_queued']}.", "success")
        return redirect(url_for("admin.scheduled_checks"))
    return render_template("admin/scheduled_checks.html", runs=recent_runs(g.db))


# ----------------------------------------------------------- no-show appeals
@bp.route("/appeals")
def appeals():
    status = request.args.get("status") if request.args.get("status") in (
        "pending", "approved", "rejected") else None
    return render_template("admin/appeals.html", status=status,
                           rows=AppealRepository(g.db).list_with_context(status))


@bp.route("/appeals/<int:appeal_id>/decide", methods=["POST"])
def decide_appeal(appeal_id):
    approve = request.form.get("decision") == "approve"
    try:
        appeal_service().decide(appeal_id, g.user["user_id"], approve,
                                request.form.get("notes"))
        flash(f"Appeal #{appeal_id} {'approved' if approve else 'rejected'}.", "success")
    except (ValidationError, BookingError) as err:
        flash(str(err), "error")
    return _back("admin.appeals", status="pending")
