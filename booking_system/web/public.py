"""Public pages: home, booking (with or without an account), and the pages for
changing or cancelling a booking."""

from datetime import datetime, timedelta

from flask import (Blueprint, abort, current_app, flash, g, redirect, render_template,
                   request, session, url_for)

from ..db import Status
from ..repositories import (BookingRepository, DepartmentRepository, ResourceRepository,
                            SettingsRepository, UserRepository)
from ..services import BookingError, BookingRequest, BookingService
from ..validation import (BOOKING_REASONS, ValidationError, from_minutes, parse_date,
                          parse_int, parse_time, to_minutes, validate_email,
                          validate_name, validate_reason, validate_university_id)
from . import login_required

bp = Blueprint("public", __name__)


def _service():
    return BookingService(g.db, clock=current_app.config["CLOCK"])


@bp.route("/")
def home():
    return render_template("home.html")


def _duration_options(settings):
    step = settings.get_int("slot_minutes", 30)
    longest = settings.get_int("max_duration_minutes", 180)
    options = []
    for minutes in range(step, longest + 1, step):
        h, m = divmod(minutes, 60)
        label = (f"{h}h " if h else "") + (f"{m}m" if m else "")
        options.append((minutes, label.strip()))
    return options


def _start_options(service, day):
    """Every bookable start time on that day (empty if closed)."""
    window = service.opening_window(day)
    if window is None:
        return []
    step = service.settings.get_int("slot_minutes", 30)
    return [from_minutes(m) for m in range(to_minutes(window[0]), to_minutes(window[1]), step)]


@bp.route("/book")
def book():
    service = _service()
    settings = SettingsRepository(g.db)
    now = service.clock()
    max_days = settings.get_int("max_advance_days", 14)
    search = None
    results, alternatives, errors = [], [], []

    args = request.args
    day_text = args.get("date") or now.date().isoformat()
    try:
        day = parse_date(day_text)
    except ValidationError as err:
        errors.append(str(err))
        day = now.date()
    starts = _start_options(service, day)
    if day == now.date():  # only offer start times that haven't passed
        starts = [s for s in starts if to_minutes(s) > now.hour * 60 + now.minute]

    if args.get("start"):
        try:
            start = parse_time(args.get("start"), "Start time")
            duration = parse_int(args.get("duration"), "Duration", 1)
            attendees = parse_int(args.get("attendees") or 1, "Number of people", 1, 200)
            type_id = int(args.get("type_id") or 0) or None
            accessible = bool(args.get("accessible"))
            end_m = to_minutes(start) + duration
            if end_m > 24 * 60:
                raise ValidationError("That booking would run past midnight.")
            end = from_minutes(end_m)
            search = {"date": day, "start": start, "end": end, "duration": duration,
                      "attendees": attendees, "type_id": type_id, "accessible": accessible}
            results = service.find_available(day, start, end, type_id, attendees, accessible)
            if g.user and service.bookings.user_overlapping(
                    g.user["user_id"], day.isoformat(), start, end):
                errors.append("You already have a booking that overlaps this time. "
                              "Cancel it below first, or pick another time.")
            if not results:
                for s in starts:
                    e = to_minutes(s) + duration
                    if s == start or e > 24 * 60:
                        continue
                    starts_at = datetime.combine(day, datetime.min.time()) + timedelta(
                        minutes=to_minutes(s))
                    if starts_at > now and service.find_available(
                            day, s, from_minutes(e), type_id, attendees, accessible):
                        alternatives.append(s)
        except (ValidationError, ValueError) as err:
            errors.append(str(err) if isinstance(err, ValidationError) else "Check your search.")

    my_bookings = (BookingRepository(g.db).for_user(g.user["user_id"], now.date().isoformat())
                   if g.user else [])
    return render_template(
        "book.html",
        types=ResourceRepository(g.db).types(),
        durations=_duration_options(settings),
        starts=starts, day=day, search=search, results=results,
        alternatives=alternatives, errors=errors, reasons=BOOKING_REASONS,
        my_bookings=my_bookings, today=now.date(),
        last_day=now.date() + timedelta(days=max_days),
        args=args, now=now, departments=DepartmentRepository(g.db).list(),
        guest=session.get("guest_form", {}),
    )


GUEST_FIELDS = ("full_name", "university_id", "email", "department_id", "course")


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


def _existing_guest_id(details):
    """Return the guest record these details belong to, None if they are new,
    or raise if they clash with someone else's record."""
    matches = UserRepository(g.db).find_by_email_or_id(details["email"], details["university_id"])
    if not matches:
        return None
    if any(not m["is_guest"] for m in matches):
        raise ValidationError("An account already uses that email or University ID. "
                              "Log in to that account to book.")
    same = [m for m in matches if m["email"] == details["email"]
            and m["university_id"] == details["university_id"]]
    if len(matches) == 1 and same:
        return same[0]["user_id"]
    raise ValidationError("That email and University ID don't match the details used "
                          "for an earlier guest booking.")


@bp.route("/book", methods=["POST"])
def confirm_booking():
    service = _service()
    users = UserRepository(g.db)
    form = request.form
    back = url_for("public.book", **{k: form.get(k, "") for k in
                                     ("date", "start", "duration", "attendees", "type_id",
                                      "accessible")})
    if g.user is None:  # remember what the guest typed in case we send them back
        session["guest_form"] = {k: form.get(k, "") for k in GUEST_FIELDS}
    try:
        day = parse_date(form.get("date"))
        start = parse_time(form.get("start"), "Start time")
        duration = parse_int(form.get("duration"), "Duration", 1)
        req = BookingRequest(
            resource_id=parse_int(form.get("resource_id"), "Resource", 1),
            booking_date=day, start_time=start,
            end_time=from_minutes(to_minutes(start) + duration),
            reason=validate_reason(form.get("reason")),
            attendees=parse_int(form.get("attendees") or 1, "Number of people", 1, 200),
        )
        if g.user:
            user_id = g.user["user_id"]
            enforce = g.user["role"] == "student"
        else:
            details = _guest_details(form)
            user_id = _existing_guest_id(details)
            enforce = True
            # Check the rules before creating a guest record, so a rejected
            # booking doesn't leave personal data behind.
            problems = service.check(user_id or -1, req, enforce_policy=True)
            if problems:
                raise BookingError(problems)
            if user_id is None:
                user_id = users.create(details["university_id"], details["full_name"],
                                       details["email"], "", role="student",
                                       department_id=details["department_id"],
                                       course=details["course"], is_guest=True)
            else:
                users.update_profile(user_id, details["full_name"],
                                     details["department_id"], details["course"])
        booking_id = service.create(user_id, req, enforce_policy=enforce)
    except ValidationError as err:
        flash(str(err), "error")
        return redirect(back)
    except BookingError as err:
        for problem in err.problems:
            flash(problem, "error")
        return redirect(back)

    session.pop("guest_form", None)
    booking = service.bookings.get(booking_id)
    if g.user is None:
        return redirect(url_for("public.manage_booking", token=booking["manage_token"], new=1))
    flash(f"Booked {booking['resource_name']} on {day:%a %d %b} "
          f"{booking['start_time']}–{booking['end_time']} (ref #{booking_id}).", "success")
    return redirect(url_for("public.book", date=day.isoformat()))


@bp.route("/book/<int:booking_id>/cancel", methods=["POST"])
@login_required
def cancel_booking(booking_id):
    try:
        _service().cancel(booking_id, actor_id=g.user["user_id"])
        flash(f"Booking #{booking_id} cancelled.", "success")
    except BookingError as err:
        flash(str(err), "error")
    if request.form.get("next") == "account":
        return redirect(url_for("account.account"))
    return redirect(url_for("public.book"))


# ------------------------------------------------------- change a booking
def reschedule_page(booking, enforce_policy, cancel_url, back_url, guest=False):
    """Shared GET/POST handler for moving a booking (account page and guest link)."""
    service = _service()
    now = service.clock()
    current = to_minutes(booking["end_time"]) - to_minutes(booking["start_time"])
    settings = SettingsRepository(g.db)
    durations = _duration_options(settings)
    if current not in [m for m, _ in durations]:
        durations.append((current, f"{current} min (current)"))

    if request.method == "POST":
        try:
            day = parse_date(request.form.get("date"))
            start = parse_time(request.form.get("start"), "Start time")
            duration = parse_int(request.form.get("duration"), "Duration", 1)
            req = BookingRequest(booking["resource_id"], day, start,
                                 from_minutes(to_minutes(start) + duration),
                                 booking["reason"], booking["attendees"])
            service.reschedule(booking["booking_id"], req, enforce_policy=enforce_policy)
        except ValidationError as err:
            flash(str(err), "error")
        except BookingError as err:
            for problem in err.problems:
                flash(problem, "error")
        else:
            flash(f"Booking #{booking['booking_id']} moved to {day:%a %d %b}, "
                  f"{req.start_time}–{req.end_time}.", "success")
            return redirect(back_url)
        return redirect(request.url)

    try:
        day = parse_date(request.args.get("date") or booking["booking_date"])
        duration = parse_int(request.args.get("duration") or current, "Duration", 1)
    except ValidationError as err:
        flash(str(err), "error")
        day, duration = datetime.fromisoformat(booking["booking_date"]).date(), current
    options = service.reschedule_options(booking, day, duration, enforce_policy)
    max_days = settings.get_int("max_advance_days", 14)
    return render_template(
        "reschedule.html", booking=booking, day=day, duration=duration,
        durations=durations, options=options, cancel_url=cancel_url, back_url=back_url,
        guest=guest, today=now.date(), new=request.args.get("new"),
        last_day=now.date() + timedelta(days=max_days) if enforce_policy else None,
        editable=(booking["status_id"] == Status.CONFIRMED
                  and f"{booking['booking_date']}T{booking['start_time']}" > now.isoformat()),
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
        _service().cancel(booking["booking_id"], actor_id=booking["user_id"])
        flash(f"Booking #{booking['booking_id']} cancelled.", "success")
    except BookingError as err:
        flash(str(err), "error")
    return redirect(url_for("public.manage_booking", token=token))
