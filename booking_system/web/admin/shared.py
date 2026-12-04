"""What every admin module shares: the blueprint (with its access guard),
list paging, the audit helper and the pages for previewing changes."""

import logging

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from ...db import Status
from ...permissions import can
from ...repositories import AuditRepository
from .. import admin_required, now, safe_redirect_target

bp = Blueprint("admin", __name__, url_prefix="/admin")
log = logging.getLogger("booking.admin")
PAGE_SIZE = 25
BOOKING_MODES = {"standard": "Standard", "staff_private": "Private (staff)",
                 "staff_event": "Event (staff)", "device_loan": "Device loan",
                 "computer_request": "Computer request", "equipment_request": "Equipment request",
                 "guest": "Made as a guest"}
SORTS = {"newest": "Date, newest first", "oldest": "Date, oldest first",
         "made": "Most recently made"}


@bp.before_request
@admin_required
def guard():
    """Applies admin_required to every route in this blueprint, and stops an
    admin acting on their own things (see _own_target)."""
    if request.method == "POST":
        own = _own_target()
        if own is not None:
            what, back = own
            flash(f"That's {what}, so another admin needs to do this.", "error")
            return redirect(back)
    return None


def _own_target():
    """(what it is, a page to go back to) when this admin POST would act on the
    admin's own account, booking, series, loan extension, appeal or university
    record - approving, editing, forgiving or excusing their own things. Admins
    book as staff, under the same rules as other staff."""
    me, args = g.user, request.view_args or {}

    def owner(sql, key):
        row = g.db.execute(sql, (args[key],)).fetchone()
        return row[0] if row else None

    if args.get("user_id") == me["user_id"]:
        return "your own account", url_for("admin.user_record", user_id=me["user_id"])
    if "booking_id" in args and owner("SELECT user_id FROM bookings WHERE booking_id = ?",
                                      "booking_id") == me["user_id"]:
        return "your own booking", url_for("admin.bookings")
    if "series_id" in args and owner("SELECT user_id FROM recurring_series WHERE series_id = ?",
                                     "series_id") == me["user_id"]:
        return "your own recurring booking", url_for("admin.bookings")
    if "extension_id" in args and owner(
            "SELECT b.user_id FROM loan_extensions e JOIN bookings b"
            " ON b.booking_id = e.booking_id WHERE e.extension_id = ?",
            "extension_id") == me["user_id"]:
        return "your own extension request", url_for("admin.requests_page")
    if "appeal_id" in args and owner(
            "SELECT COALESCE(student_number, staff_id) FROM no_show_appeals WHERE appeal_id = ?",
            "appeal_id") in {me["student_number"], me["staff_id"]} - {None}:
        return "your own appeal", url_for("admin.requests_page")
    if args.get("key") is not None and args.get("key") == {
            "student": me["student_number"], "staff": me["staff_id"]}.get(args.get("kind")):
        return "your own university record", url_for("admin.records")
    if request.endpoint == "admin.new_booking" and (
            request.form.get("university_id") or "").strip().upper() == me["university_id"]:
        return "a booking for yourself - book it from the Book page, under the staff rules", \
            url_for("public.book")
    return None


@bp.app_context_processor
def admin_counts():
    """Break down decisions waiting in the admin Requests tab."""
    def counts():
        if not can(g.get("user"), "manage_bookings"):
            return {"bookings": 0, "extensions": 0, "appeals": 0}
        return g.db.execute(
            "SELECT (SELECT COUNT(*) FROM bookings WHERE status_id = ?) AS bookings,"
            " (SELECT COUNT(*) FROM loan_extensions WHERE status = 'pending') AS extensions,"
            " (SELECT COUNT(*) FROM no_show_appeals WHERE status = 'pending') AS appeals",
            (Status.PENDING_APPROVAL,)).fetchone()
    return {"pending_request_counts": counts}


def _page():
    """The page number of a list (1 if missing or not sensible)."""
    page = request.args.get("page", 1, type=int)
    return page if isinstance(page, int) and 1 <= page <= 100_000 else 1


def _audit(action, target_type, target_id=None, **metadata):
    """Record an admin action in the audit log (call inside the change's transaction)."""
    AuditRepository(g.db).add(action, target_type, target_id, g.user["user_id"], metadata)


def _today():
    return now().date()


DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


# ------------------------------------------------- safe availability changes
def _impact_page(impact, title):
    """The preview of a change that would cancel bookings, with a form that
    sends the same request again with confirm=1."""
    fields = [(k, v) for k, v in request.form.items(multi=True)
              if k not in ("csrf_token", "confirm", "form_token")]
    return render_template("admin/impact.html", impact=impact, title=title, fields=fields,
                           action=request.path)


def _applied_message(impact, done):
    if impact.get("count"):
        return (f"{done} {impact['count']} booking(s) it affected were cancelled "
                "(Resource Closed / Hours Changed) and the people told.")
    return done


def _back(default_endpoint, **kwargs):
    """Where an admin action returns to: the page it was made from (an /admin/
    path given by the form), else the default."""
    back = safe_redirect_target(request.form.get("back"), prefix="/admin/")
    return redirect(back or url_for(default_endpoint, **kwargs))
