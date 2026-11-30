"""Public pages: home, booking (with or without an account), check-in, the
waiting list, and the pages for changing or cancelling a booking."""

import secrets
from datetime import datetime, timedelta

from flask import (Blueprint, abort, flash, g, redirect, render_template, request, session,
                   url_for)

from ..db import Status, transaction
from ..permissions import can
from ..repositories import (BookingRepository, DepartmentRepository, ResourceRepository,
                            SettingsRepository, UserRepository)
from ..services import BookingError, BookingRequest
from ..validation import (BOOKING_REASONS, ValidationError, end_time_from, from_minutes,
                          parse_bool, parse_date, parse_int, parse_optional_int, parse_time,
                          to_minutes, validate_email, validate_name, validate_reason,
                          validate_university_id)
from . import (account_service, booking_service, login_required, now, run_once,
               user_policy)

bp = Blueprint("public", __name__)

SEARCH_FIELDS = ("date", "start", "duration", "attendees", "type_id", "accessible")
GUEST_FIELDS = ("full_name", "university_id", "email", "department_id", "course")


@bp.route("/")
def home():
    """The public front page. Every number on it is read live from the system."""
    service = booking_service()
    settings = SettingsRepository(g.db)
    current = now()
    resources = ResourceRepository(g.db).list(active_only=True)
    window = service.opening_window(current.date())
    # The hero shows the product itself: a real search for tomorrow at 10:00.
    day = current.date() + timedelta(days=1)
    while service.opening_window(day) is None and (day - current.date()).days < 7:
        day += timedelta(days=1)
    sample = service.find_available(day, "10:00", "11:00", min_capacity=2)[:3]
    return render_template(
        "home.html", resource_count=len(resources),
        type_count=len({r["type_id"] for r in resources}), today_hours=window,
        sample_day=day, sample=sample, limits=service.limits("student"),
        checkin=settings.get_int("checkin_grace_minutes", 15),
        max_no_shows=settings.get_int("max_no_shows", 3),
        no_show_window=settings.get_int("no_show_window_days", 30))


def _duration_options(settings, role="student"):
    step = settings.get_int("slot_minutes", 30)
    key = "staff_max_duration_minutes" if role == "staff" else "max_duration_minutes"
    longest = settings.get_int(key, 180)
    if g.user and g.user["role"] == "admin":
        longest = max(longest, 720)
    options = []
    for minutes in range(step, longest + 1, step):
        h, m = divmod(minutes, 60)
        label = (f"{h}h " if h else "") + (f"{m}m" if m else "")
        options.append((minutes, label.strip()))
    return options


def _start_options(service, day):
    """Every bookable start time on that day across campus and resource hours."""
    windows = [service.opening_window(day)]
    extra = service.availability.latest_close_any_resource(day.weekday())
    if extra and not service.availability.closure_for(day.isoformat(), None):
        windows.append(extra)
    windows = [w for w in windows if w]
    if not windows:
        return []
    step = service.settings.get_int("slot_minutes", 30)
    first = min(to_minutes(w[0]) for w in windows)
    last = max(to_minutes(w[1]) for w in windows)
    return [from_minutes(m) for m in range(first, last, step)]


@bp.route("/book")
def book():
    service = booking_service()
    settings = SettingsRepository(g.db)
    current = now()
    enforce, role = user_policy()
    limits = service.limits(role)
    search = None
    results, busy, alternatives, errors = [], [], [], []

    args = request.args
    try:
        day = parse_date(args.get("date") or current.date().isoformat())
    except ValidationError as err:
        errors.append(str(err))
        day = current.date()
    starts = _start_options(service, day)
    if day == current.date():  # only offer start times that haven't passed
        starts = [s for s in starts if to_minutes(s) > current.hour * 60 + current.minute]

    if args.get("start"):
        try:
            start = parse_time(args.get("start"), "Start time")
            duration = parse_int(args.get("duration"), "Duration", 1)
            attendees = parse_int(args.get("attendees") or 1, "Number of people", 1, 500)
            type_id = parse_optional_int(args.get("type_id"), "Type", 1)
            accessible = parse_bool(args.get("accessible"))
            end = end_time_from(start, duration)
            search = {"date": day, "start": start, "end": end, "duration": duration,
                      "attendees": attendees, "type_id": type_id, "accessible": accessible}
            results = service.find_available(day, start, end, type_id, attendees, accessible)
            if g.user and service.bookings.user_overlapping(
                    g.user["user_id"], day.isoformat(), start, end):
                errors.append("You already have a booking that overlaps this time. "
                              "Cancel it below first, or pick another time.")
            if not results:
                busy = service.find_busy(day, start, end, type_id, attendees, accessible)
                for s in starts:
                    e = to_minutes(s) + duration
                    if s == start or e > 24 * 60:
                        continue
                    starts_at = datetime.combine(day, datetime.min.time()) + timedelta(
                        minutes=to_minutes(s))
                    if starts_at > current and service.find_available_cached(
                            day, s, from_minutes(e), type_id=type_id, min_capacity=attendees,
                            accessible_only=accessible):
                        alternatives.append(s)
        except ValidationError as err:
            errors.append(str(err))

    my_bookings = (BookingRepository(g.db).for_user(g.user["user_id"], current.date().isoformat())
                   if g.user else [])
    return render_template(
        "book.html",
        types=ResourceRepository(g.db).types(),
        durations=_duration_options(settings, role),
        starts=starts, day=day, search=search, results=results, busy=busy,
        alternatives=alternatives, errors=errors, reasons=BOOKING_REASONS,
        my_bookings=my_bookings, today=current.date(),
        last_day=current.date() + timedelta(days=limits["max_days"]) if enforce else None,
        args=args, now=current, departments=DepartmentRepository(g.db).list(),
        guest=session.get("guest_form", {}),
        waitlist_enabled=settings.get_bool("waitlist_enabled"),
    )


def _guest_details(form):
    """Validate the details a guest gives instead of logging in."""
    departments = {d["department_id"] for d in DepartmentRepository(g.db).list()}
    details = {
        "full_name": validate_name(form.get("full_name")),
        "university_id": validate_university_id(form.get("university_id")),
        "email": validate_email(form.get("email")),
        "department_id": parse_int(form.get("department_id"), "Department", 1),
        "course": validate_name(form.get("course"), "Course", 120),
    }
    if details["department_id"] not in departments:
        raise ValidationError("Choose a department from the list.")
    if not form.get("privacy"):
        raise ValidationError("Please confirm you have read how your details are used.")
    return details


def _request_from(form):
    start = parse_time(form.get("start"), "Start time")
    duration = parse_int(form.get("duration"), "Duration", 1)
    return BookingRequest(
        resource_id=parse_int(form.get("resource_id"), "Resource", 1),
        booking_date=parse_date(form.get("date")), start_time=start,
        end_time=end_time_from(start, duration),
        reason=validate_reason(form.get("reason")),
        attendees=parse_int(form.get("attendees") or 1, "Number of people", 1, 500),
    )


def _book_guest(service, details, req, code_id):
    """After the email code is checked: resolve who this is, create or update the
    guest record, make the booking and use up the code, all in ONE transaction,
    so a refused booking never leaves personal data behind or burns the code."""
    users = UserRepository(g.db)
    accounts = account_service()
    with transaction(g.db):
        existing_id = accounts.resolve_identity(details["email"], details["university_id"])
        problems = service.check(existing_id or -1, req, enforce_policy=True)
        if problems:
            raise BookingError(problems)
        if existing_id is None:
            user_id = users.create(details["university_id"], details["full_name"],
                                   details["email"], "", role="student",
                                   department_id=details["department_id"],
                                   course=details["course"], is_guest=True)
        else:
            user_id = existing_id
            users.update_profile(user_id, details["full_name"], details["department_id"],
                                 details["course"])
        booking_id = service.create(user_id, req, enforce_policy=True)
        accounts.consume_code(code_id)
        token = service.bookings.get(booking_id)["manage_token"]
        return url_for("public.manage_booking", token=token, new=1)


@bp.route("/book", methods=["POST"])
def confirm_booking():
    service = booking_service()
    form = request.form
    back = url_for("public.book", **{k: form.get(k, "") for k in SEARCH_FIELDS})
    if g.user is None:  # remember what the guest typed in case we send them back
        session["guest_form"] = {k: form.get(k, "") for k in GUEST_FIELDS}
    try:
        req = _request_from(form)
        if g.user:
            enforce, role = user_policy()

            def action():
                booking_id = service.create(g.user["user_id"], req, enforce_policy=enforce,
                                            role=role)
                booking = service.bookings.get(booking_id)
                flash(f"Booked {booking['resource_name']} on {req.booking_date:%a %d %b} "
                      f"{booking['start_time']}-{booking['end_time']} (ref #{booking_id}). "
                      "Please check in when you arrive.", "success")
                return url_for("public.book", date=req.booking_date.isoformat())
        else:
            details = _guest_details(form)
            # Refuse a booking that breaks a rule now, before asking for a code.
            problems = service.check(-1, req, enforce_policy=True)
            if problems:
                raise BookingError(problems)
            # Every guest proves they own the email address. The same response is
            # given whether or not the address is known (no account enumeration).
            nonce = secrets.token_urlsafe(16)  # ties the emailed code to this browser
            session["pending_guest"] = {"email": details["email"], "nonce": nonce}
            account_service().start_guest_verification(details["email"], payload={
                **{k: form.get(k, "") for k in SEARCH_FIELDS}, **details,
                "resource_id": req.resource_id, "reason": req.reason,
                "attendees": req.attendees, "nonce": nonce})
            return redirect(url_for("public.guest_verify"))
        url, duplicate = run_once(form.get("form_token"), action)
    except ValidationError as err:
        flash(str(err), "error")
        return redirect(back)
    except BookingError as err:
        for problem in err.problems:
            flash(problem, "error")
        return redirect(back)
    if duplicate:
        flash("You already submitted that booking - here it is.", "info")
    session.pop("guest_form", None)
    return redirect(url)


@bp.route("/book/verify", methods=["GET", "POST"])
def guest_verify():
    pending = session.get("pending_guest")
    if not pending:
        return redirect(url_for("public.book"))
    if request.method == "POST":
        accounts = account_service()
        if request.form.get("resend"):
            accounts.start_guest_verification(pending["email"],
                                              payload=accounts.pending(pending["email"], "guest"))
            flash("If a new code can be sent, it's on its way (at most 3 every 15 minutes).",
                  "success")
            return redirect(url_for("public.guest_verify"))
        service = booking_service()
        details = {}
        try:
            row = accounts.verify_code(pending["email"], "guest", request.form.get("code"))
            details = accounts.payload_for(row, pending.get("nonce"))
            url = _book_guest(service, details, _request_from(details), row["code_id"])
        except ValidationError as err:
            flash(str(err), "error")
            return render_template("verify_code.html", email=pending["email"],
                                   action=url_for("public.guest_verify"),
                                   purpose="confirm this booking"), 400
        except BookingError as err:
            for problem in err.problems:
                flash(problem, "error")
            session.pop("pending_guest", None)
            return redirect(url_for("public.book", **{k: details.get(k, "")
                                                      for k in SEARCH_FIELDS}))
        session.pop("pending_guest", None)
        session.pop("guest_form", None)
        return redirect(url)
    return render_template("verify_code.html", email=pending["email"],
                           action=url_for("public.guest_verify"), purpose="confirm this booking")


@bp.route("/book/<int:booking_id>/cancel", methods=["POST"])
@login_required
def cancel_booking(booking_id):
    try:
        booking_service().cancel(booking_id, actor_id=g.user["user_id"])
        flash(f"Booking #{booking_id} cancelled.", "success")
    except BookingError as err:
        flash(str(err), "error")
    if request.form.get("next") == "account":
        return redirect(url_for("account.account"))
    return redirect(url_for("public.book"))


@bp.route("/book/<int:booking_id>/checkin", methods=["POST"])
@login_required
def check_in(booking_id):
    try:
        booking_service().check_in(booking_id, actor_id=g.user["user_id"])
        flash("You're checked in. Enjoy your session.", "success")
    except BookingError as err:
        flash(str(err), "error")
    return redirect(url_for("account.account"))


# ------------------------------------------------------------ waiting list
@bp.route("/waitlist", methods=["POST"])
@login_required
def join_waitlist():
    form = request.form
    if not can(g.user, "join_waitlist"):
        abort(403)
    try:
        req = _request_from(form)
        _, role = user_policy()
        booking_service().join_waitlist(g.user["user_id"], req, role)
        flash("You're on the waiting list. If the space frees up and you're still eligible, "
              "we'll book it for you and let you know.", "success")
    except ValidationError as err:
        flash(str(err), "error")
    except BookingError as err:
        for problem in err.problems:
            flash(problem, "error")
    return redirect(url_for("account.account"))


@bp.route("/waitlist/<int:waitlist_id>/leave", methods=["POST"])
@login_required
def leave_waitlist(waitlist_id):
    try:
        booking_service().leave_waitlist(waitlist_id, g.user["user_id"])
        flash("You've left the waiting list.", "success")
    except BookingError as err:
        flash(str(err), "error")
    return redirect(url_for("account.account"))


# ------------------------------------------------------- change a booking
def reschedule_page(booking, enforce_policy, cancel_url, back_url, guest=False, role="student"):
    """Shared GET/POST handler for moving a booking (account page and guest link)."""
    service = booking_service()
    current = now()
    length = to_minutes(booking["end_time"]) - to_minutes(booking["start_time"])
    settings = SettingsRepository(g.db)
    durations = _duration_options(settings, role)
    if length not in [m for m, _ in durations]:
        durations.append((length, f"{length} min (current)"))

    if request.method == "POST":
        try:
            day = parse_date(request.form.get("date"))
            start = parse_time(request.form.get("start"), "Start time")
            duration = parse_int(request.form.get("duration"), "Duration", 1)
            req = BookingRequest(booking["resource_id"], day, start,
                                 end_time_from(start, duration),
                                 booking["reason"], booking["attendees"])
            service.reschedule(booking["booking_id"], req, enforce_policy=enforce_policy,
                               role=role, actor_id=booking["user_id"])
        except ValidationError as err:
            flash(str(err), "error")
        except BookingError as err:
            for problem in err.problems:
                flash(problem, "error")
        else:
            flash(f"Booking #{booking['booking_id']} moved to {day:%a %d %b}, "
                  f"{req.start_time}-{req.end_time}.", "success")
            return redirect(back_url)
        return redirect(request.url)

    try:
        day = parse_date(request.args.get("date") or booking["booking_date"])
        duration = parse_int(request.args.get("duration") or length, "Duration", 1)
    except ValidationError as err:
        flash(str(err), "error")
        day, duration = datetime.fromisoformat(booking["booking_date"]).date(), length
    options = service.reschedule_options(booking, day, duration, enforce_policy, role)
    limits = service.limits(role)
    starts_at = datetime.fromisoformat(f"{booking['booking_date']}T{booking['start_time']}")
    opens = starts_at - timedelta(minutes=settings.get_int("checkin_opens_minutes", 15))
    closes = starts_at + timedelta(minutes=settings.get_int("checkin_grace_minutes", 15))
    return render_template(
        "reschedule.html", booking=booking, day=day, duration=duration,
        durations=durations, options=options, cancel_url=cancel_url, back_url=back_url,
        guest=guest, today=current.date(), new=request.args.get("new"),
        last_day=current.date() + timedelta(days=limits["max_days"]) if enforce_policy else None,
        editable=(booking["status_id"] == Status.CONFIRMED and starts_at > current),
        can_check_in=(booking["status_id"] == Status.CONFIRMED and not booking["checked_in_at"]
                      and opens <= current <= closes),
        events=service.events.for_booking(booking["booking_id"]),
    )


def _guest_booking(token):
    booking = BookingRepository(g.db).get_by_token(token)
    if booking is None or not booking["is_guest"]:
        abort(404, "This booking link isn't valid. Check you copied the whole link.")
    return booking


@bp.route("/booking/<token>", methods=["GET", "POST"])
def manage_booking(token):
    """Guests manage their booking through a private link (no account needed)."""
    booking = _guest_booking(token)
    url = url_for("public.manage_booking", token=token)
    return reschedule_page(booking, enforce_policy=True,
                           cancel_url=url_for("public.cancel_guest_booking", token=token),
                           back_url=url, guest=True)


@bp.route("/booking/<token>/cancel", methods=["POST"])
def cancel_guest_booking(token):
    booking = _guest_booking(token)
    try:
        booking_service().cancel(booking["booking_id"], actor_id=booking["user_id"])
        flash(f"Booking #{booking['booking_id']} cancelled.", "success")
    except BookingError as err:
        flash(str(err), "error")
    return redirect(url_for("public.manage_booking", token=token))


@bp.route("/booking/<token>/checkin", methods=["POST"])
def guest_check_in(token):
    booking = _guest_booking(token)
    try:
        booking_service().check_in(booking["booking_id"], actor_id=booking["user_id"])
        flash("You're checked in. Enjoy your session.", "success")
    except BookingError as err:
        flash(str(err), "error")
    return redirect(url_for("public.manage_booking", token=token))
