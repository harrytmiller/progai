"""Admin: the overview, analytics, settings, audit log, email outbox and the
scheduled checks."""

from datetime import timedelta

from flask import (
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from ...db import CATEGORY_LABELS, DEFAULT_SETTINGS, Status, transaction
from ...repositories import (
    AppealRepository,
    AvailabilityRepository,
    BookingRepository,
    DepartmentRepository,
    DirectoryRepository,
    EmailRepository,
    EventRepository,
    ExtensionRepository,
    ResourceRepository,
    SettingsRepository,
)
from ...services.analytics import DATASETS, AnalyticsService
from ...services.scheduler import health as scheduler_health
from ...validation import (
    ValidationError,
    iso,
    parse_bool,
    parse_int,
)
from .. import (
    now,
)
from ..reporting import analytics_filters, build_charts, csv_response
from .shared import (
    _audit,
    _today,
    bp,
    log,
)


# ---------------------------------------------------------------- home
@bp.route("/")
def dashboard():
    """Overview: what needs an admin today, each linking to where it is handled."""
    repo = BookingRepository(g.db)
    today_date = _today()
    today, now_text = today_date.isoformat(), now().isoformat(timespec="minutes")
    week_start = today_date - timedelta(days=today_date.weekday())
    week_dates = [week_start + timedelta(days=offset) for offset in range(7)]
    week_end = week_dates[-1]
    daily_counts = repo.confirmed_counts_by_date(week_start.isoformat(), week_end.isoformat())
    week = [(day, daily_counts.get(day.isoformat(), 0)) for day in week_dates]
    out = repo.checked_out()
    directory = DirectoryRepository(g.db)
    uncollected = repo.uncollected_devices(today)
    collections = [booking for booking in uncollected
                   if booking["booking_date"] == today]
    return render_template("admin/overview.html", counts={
        "pending": len(repo.pending_approvals()),
        "extensions": len(ExtensionRepository(g.db).list("pending")),
        "uncollected": sum(f"{b['booking_date']}T{b['start_time']}" <= now_text
                           for b in uncollected),
        "out": len(out), "overdue": sum(bool(b["expected_return_at"])
                                        and b["expected_return_at"] < now_text for b in out),
        "appeals": len(AppealRepository(g.db).list("pending")),
        "today": daily_counts.get(today, 0),
        "restricted": sum(directory.records(kind, restricted=True, limit=0)[1]
                          for kind in ("student", "staff")),
        "closures": len(AvailabilityRepository(g.db).closures(today))}, today=today,
        scheduler=scheduler_health(g.db), mail=EmailRepository(g.db).health(),
        today_date=today_date, week=week, week_start=week_start, week_end=week_end,
        chart_max=max(daily_counts.values(), default=1),
        upcoming=repo.upcoming_confirmed(today, now_text[11:16]), collections=collections[:5],
        collection_count=len(collections))



@bp.route("/analytics")
def analytics():
    filters = analytics_filters()
    service = AnalyticsService(g.db, now)
    report = service.report(**filters)
    return render_template("admin/analytics.html", report=report, charts=build_charts(report),
                           kpis=service.kpis(filters["date_from"], filters["date_to"]),
                           underused=service.underused(_today()), categories=CATEGORY_LABELS,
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
    return csv_response(f"{dataset}_{iso(filters['date_from'])}_{iso(filters['date_to'])}.csv",
                         header, rows(report))


# ------------------------------------------------------- activity and outbox
@bp.route("/activity")
def activity():
    action = request.args.get("action") or None
    return render_template("admin/activity.html",
                           rows=EventRepository(g.db).recent(200, action=action), action=action)


@bp.route("/outbox")
def outbox():
    repo = EmailRepository(g.db)
    return render_template("admin/outbox.html", rows=repo.recent(100), mail=repo.health())


@bp.route("/outbox/retry", methods=["POST"])
def retry_failed_emails():
    """After a mail outage: try the last day's failed emails again."""
    with transaction(g.db):
        count = EmailRepository(g.db).retry_recent_failures()
        _audit("emails_retried", "settings", None, count=count)
    flash(f"{count} failed email(s) from the last 24 hours will be sent again now.", "success")
    return redirect(url_for("admin.outbox"))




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
    "no_show_ban_days": (("No-shows on two different days: suspend booking for this many "
                          "days (0 = never)"), 0, 365),
    "max_loan_days": (("Device loans: return within this many days of collecting "
                       "(longer = an extension request)"), 1, 30),
    "student_max_devices": ("Students: devices at a time (a firm limit)", 1, 10),
    "staff_max_devices": ("Staff: devices at a time (more = a request)", 1, 50),
    "study_room_daily_minutes": ("Students: study-room minutes a day", 60, 1440),
    "study_room_weekly_minutes": ("Students: study-room minutes a week", 60, 10080),
    "study_room_max_booking_minutes": (("Students: longest single study-room booking "
                                        "(minutes, whole hours)"), 60, 480),
    "collection_reminder_hours": ("Uncollected device: remind after this many hours", 1, 168),
    "collection_release_hours": ("Uncollected device: release after this many hours", 1, 336),
    "reminder_hours": ("Send reminders this many hours before", 1, 168),
    "retention_days": ("Anonymise people inactive for this many days", 90, 3650),
    "audit_retention_days": ("Delete audit records older than this many days", 365, 7300),
    "lockout_threshold": ("Failed logins before a temporary lock", 3, 50),
    "lockout_minutes": ("Lock lasts this many minutes", 1, 1440),
}
BOOL_SETTINGS = {
    "registration_enabled": "Allow new accounts to be registered (students and staff)",
    "checkin_required": "Require check-in (no check-in = no-show)",
    "computer_request_auto_release": "Release computer requests still unanswered when they start",
    "admin_request_alerts": "Email admins when a request, extension or appeal is waiting",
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
                changed = {k: v for k, v in values.items() if str(int(v) if isinstance(
                    v, bool) else v) != repo.get(k)}
                for key, value in values.items():
                    repo.set(key, value)
                _audit("settings_changed", "settings", None, changed=changed)
            log.info("Settings changed by user %s", g.user["user_id"])
            flash("Settings saved.", "success")
            return redirect(url_for("admin.settings"))
    return render_template(
        "admin/settings.html",
        numeric=[(k, label, low, high, repo.get_int(k)) for k, (label, low, high)
                 in NUMERIC_SETTINGS.items()],
        booleans=[(k, label, repo.get_bool(k)) for k, label in BOOL_SETTINGS.items()])
