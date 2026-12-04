"""Public pages: home, booking (with or without an account), check-in, the
and the pages for changing or cancelling a booking."""

import ipaddress
import json
import secrets
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from .. import codes
from ..calendar import has_calendar
from ..db import CATEGORY_LABELS, Status, transaction
from ..permissions import bookable_categories
from ..repositories import (
    AppealRepository,
    AttendeeRepository,
    BookingRepository,
    DepartmentRepository,
    ExtensionRepository,
    ResourceRepository,
    SettingsRepository,
    UserRepository,
)
from ..services import BookingError, BookingRequest
from ..services.common import DESK_HOURS, DEVICE_CATEGORY, SLOT_CATEGORIES, day_list
from ..validation import (
    BOOKING_REASONS,
    ValidationError,
    end_after,
    from_minutes,
    parse_bool,
    parse_date,
    parse_end_time,
    parse_int,
    parse_optional_int,
    parse_role,
    parse_time,
    to_minutes,
    validate_email,
    validate_institutional_id,
    validate_reason,
)
from . import (
    FORM_TOKEN_RE,
    account_service,
    appeal_service,
    booking_service,
    calendar_response,
    event_service,
    login_required,
    now,
    run_once,
    user_policy,
)

bp = Blueprint("public", __name__)

SEARCH_FIELDS = ("date", "start", "duration", "attendees", "type_id", "accessible", "category",
                 "as", "return_date", "return_time", "resource_id")
GUEST_FIELDS = ("guest_role", "guest_id", "email")
# Kept when a booking is refused, so the form comes back as it was typed
BOOKING_FORM_FIELDS = ("booking_type", "event_capacity", "event_title", "event_description",
                       "reason")


@bp.route("/")
def home():
    """The public front page. Every number on it is read live from the system."""
    service = booking_service()
    settings = SettingsRepository(g.db)
    current = now()
    resources = ResourceRepository(g.db).list(active_only=True)
    window = service.available.day_window(current.date())
    # Start the availability form on the next day with reading spaces.
    day = current.date() + timedelta(days=1)
    later = service.find_available(day, "10:00", "11:00")
    for ahead in range(2, 8):
        if any(r["category"] == "study_room" for r in later):
            break
        day = current.date() + timedelta(days=ahead)
        later = service.find_available(day, "10:00", "11:00")
    # "Free now": open and not booked or out on loan for the current slot
    slot = settings.get_int("slot_minutes", 30)
    minute = current.hour * 60 + current.minute
    start = minute - minute % slot
    free_now = service.find_available(current.date(), from_minutes(start),
                                      from_minutes(start + slot)) \
        if start + slot <= 24 * 60 else []
    who = {"lab_classroom": "Staff (students join events)", "study_room": "Students",
           "physical_device": "Students and staff"}
    availability = [{"label": CATEGORY_LABELS[key], "who": who[key],
                     "total": sum(r["category"] == key for r in resources),
                     "now": sum(r["category"] == key for r in free_now),
                     "later": sum(r["category"] == key for r in later)} for key in who]
    later_label = (f"{'tomorrow' if day == current.date() + timedelta(days=1) else day.strftime('%A')}"
                   " 10:00–11:00")
    return render_template(
        "home.html", resource_count=len(resources),
        type_count=len({r["type_id"] for r in resources}), today_hours=window,
        sample_day=day, campus_today=current.date(),
        initial_category="lab_classroom" if g.user and g.user["role"] == "staff" else "study_room", limits=service.limits("student"),
        staff_limits=service.limits("staff"), availability=availability, slot=slot,
        open_now=bool(window) and window[0] <= current.strftime("%H:%M") < window[1],
        later_label=later_label,
        collect_remind=settings.get_int("collection_reminder_hours", 24),
        collect_release=settings.get_int("collection_release_hours", 48),
        checkin=settings.get_int("checkin_grace_minutes", 15),
        ban_days=settings.get_int("no_show_ban_days", 14),
        staff_devices=service.device_limit("staff"),
        student_devices=service.device_limit("student"))


def _policy_facts():
    settings = SettingsRepository(g.db)
    service = booking_service()
    return {"retention_days": settings.get_int("retention_days", 730),
            "audit_retention_days": settings.get_int("audit_retention_days", 2190),
            "ban_days": settings.get_int("no_show_ban_days", 14),
            "loan_days": settings.get_int("max_loan_days", 7),
            "study_daily": settings.get_int("study_room_daily_minutes", 120),
            "study_weekly": settings.get_int("study_room_weekly_minutes", 420),
            "collect_release": settings.get_int("collection_release_hours", 48),
            "collect_remind": settings.get_int("collection_reminder_hours", 24),
            "checkin": settings.get_int("checkin_grace_minutes", 15),
            "checkin_opens": settings.get_int("checkin_opens_minutes", 15),
            "staff_devices": service.device_limit("staff"),
            "student_devices": service.device_limit("student"),
            "student": service.limits("student"), "staff": service.limits("staff"),
            "controller": current_app.config["DATA_CONTROLLER"],
            "dpo": current_app.config["DPO_CONTACT"]}


def _monitor_allowed():
    """/healthz is for the institution's monitoring: requests from the
    networks in HEALTH_ALLOWED_NETWORKS (by default this machine only), or
    carrying "Authorization: Bearer <HEALTH_TOKEN>"."""
    token = current_app.config.get("HEALTH_TOKEN") or ""
    sent = request.headers.get("Authorization", "")
    if token and secrets.compare_digest(sent.encode(), f"Bearer {token}".encode()):
        return True
    try:
        address = ipaddress.ip_address(request.remote_addr or "")
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return any(address in network for network in current_app.config["HEALTH_NETWORKS"])


@bp.route("/healthz")
def healthz():
    """For monitoring: 200 while the database answers; "degraded" (still 200,
    so a load balancer keeps serving pages) when scheduled checks are late or
    email is backing up. Counts only - no personal data."""
    from flask import jsonify

    from ..repositories import EmailRepository
    from ..services.scheduler import health
    if not _monitor_allowed():
        abort(404)            # not a monitor: the page doesn't exist for them
    try:
        g.db.execute("SELECT 1").fetchone()
    except sqlite3.Error:      # the database is the one thing the site can't run without
        return jsonify({"status": "down", "database": "unreachable"}), 503
    scheduler, mail = health(g.db), EmailRepository(g.db).health()
    return jsonify({"status": "degraded" if scheduler["late"] or mail["delayed"] else "ok",
                    "database": "ok", "scheduled_checks": scheduler, "email": mail})


@bp.route("/privacy-policy")
def privacy_policy():
    return render_template("privacy_policy.html", **_policy_facts())


@bp.route("/terms-of-service")
def terms_of_service():
    return render_template("terms_of_service.html", **_policy_facts())


DEVICE = DEVICE_CATEGORY


def _duration_options(settings, role="student", category=None):
    """Booking lengths offered. Students' study rooms: whole hours up to the
    study-room maximum (1 or 2 hours by default)."""
    if role == "student" and category == "study_room":
        longest = settings.get_int("study_room_max_booking_minutes", 120)
        return [(m, f"{m // 60}h") for m in range(60, longest + 1, 60)]
    step = settings.get_int("slot_minutes", 30)
    key = "staff_max_duration_minutes" if role == "staff" else "max_duration_minutes"
    longest = settings.get_int(key, 180)
    options = []
    for minutes in range(step, longest + 1, step):
        h, m = divmod(minutes, 60)
        label = (f"{h}h " if h else "") + (f"{m}m" if m else "")
        options.append((minutes, label.strip()))
    return options


def _grid(service, windows):
    """Start times on the slot_minutes grid across the given (first, last) windows."""
    windows = [w for w in windows if w]
    if not windows:
        return []
    step = service.settings.get_int("slot_minutes", 30)
    first = min(to_minutes(w[0]) for w in windows)
    last = max(to_minutes(w[1]) for w in windows)
    return [from_minutes(m) for m in range(first, last, step)]


def _grid_starts(service, day):
    """Start times inside opening hours (campus or a resource's own), for the
    resources booked by opening hours."""
    windows = [service.opening_window(day)]
    extra = service.availability.latest_close_any_resource(day.weekday())
    if extra and not service.availability.closure_for(day.isoformat(), None):
        windows.append(extra)
    return _grid(service, windows)


def _desk_starts(service, day, device_ids=None):
    """Collection times for devices: the desk hours, on a day some device (of
    ``device_ids``, or any) can be collected - unless the campus is closed."""
    if service.availability.closure_for(day.isoformat(), None):
        return []
    open_today = service.availability.devices_on_day(day.weekday())
    if device_ids is not None:
        open_today &= set(device_ids)
    return _grid(service, [DESK_HOURS]) + [DESK_HOURS[1]] if open_today else []


def _start_options(service, day, categories=None):
    """Start times to offer for the resources in view: rooms' slot starts,
    device collection times, and the opening-hours grid for the rest."""
    if service.availability.closure_for(day.isoformat(), None):
        return []                      # the whole campus is closed that day
    resources = [r for r in service.resources.list(active_only=True)
                 if categories is None or r["category"] in categories]
    rooms = sorted(r["resource_id"] for r in resources if r["category"] in SLOT_CATEGORIES)
    starts = set(service.availability.slot_starts(day.weekday(), rooms))
    devices = [r["resource_id"] for r in resources if r["category"] == DEVICE]
    if devices:
        starts |= set(_desk_starts(service, day, devices))
    if any(r["category"] not in (*SLOT_CATEGORIES, DEVICE) for r in resources):
        starts |= set(_grid_starts(service, day))
    return sorted(starts)


def _booker_role():
    """Who the page is booking for: the account's role, or what a guest chose
    first ("I am a student / a member of staff"). None: a guest who hasn't said."""
    if g.user is not None:
        return g.user["role"]
    chosen = request.values.get("as")
    return chosen if chosen in ("student", "staff") else None


def _fits(service, resource, day, start, end, end_date, role):
    """A free resource that this search may offer: the role books its kind, the
    time is one of its slots, and a student's study room is a whole 1-2 hours."""
    if role in ("student", "staff") and resource["category"] not in bookable_categories(role):
        return False
    probe = SimpleNamespace(booking_date=day, end_date=end_date, start_time=start,
                            end_time=end, duration_minutes=int(
                                (datetime.combine(end_date, datetime.min.time())
                                 + timedelta(minutes=to_minutes(end))
                                 - datetime.combine(day, datetime.min.time())
                                 - timedelta(minutes=to_minutes(start))).total_seconds() // 60))
    if service.slot_problems(resource, probe):
        return False
    return not (role == "student" and resource["category"] == "study_room"
                and service.study_room_problems(None, probe))


def _specs(resource):
    try:
        return json.loads(resource["attributes"] or "{}")
    except (TypeError, ValueError):
        return {}


def _explore_search(args, role):
    """Translate the homepage interval into the portal's existing search fields."""
    category = args.get("category", "study_room")
    params = {"date": args.get("date", ""), "category": category}
    if role and category not in bookable_categories(role):
        flash("This category is outside your booking permissions. Choose an eligible resource below.", "info")
        return redirect(url_for("public.book", date=params["date"]))
    if not g.user and category in ("study_room", "lab_classroom"):
        params["as"] = "staff" if category == "lab_classroom" else "student"
    try:
        start = parse_time(args.get("start"), "Start time")
        end = parse_end_time(args.get("until"), "End time")
        duration = to_minutes(end) - to_minutes(start)
        if duration <= 0:
            raise ValidationError("Choose an end time after the start time.")
        params.update(start=start, duration=duration)
        if category == DEVICE:
            params.update(return_date=params["date"], return_time=end, choose_device="1")
    except ValidationError as err:
        flash(str(err), "error")
    anchor = "results-h" if "duration" in params and category != DEVICE else None
    return redirect(url_for("public.book", **params, _anchor=anchor))


@bp.route("/book")
def book():
    service = booking_service()
    settings = SettingsRepository(g.db)
    current = now()
    enforce, policy = user_policy()
    role = _booker_role()
    limits = service.limits(policy)
    search = None
    results, alternatives, errors = [], [], []
    args = request.args
    if args.get("explore") == "1":
        return _explore_search(args, role)

    allowed = bookable_categories(role) if role in ("student", "staff") else ()
    category = args.get("category") if args.get("category") in allowed else None
    in_view = (category,) if category else allowed
    types = [t for t in ResourceRepository(g.db).types() if t["category"] in in_view]
    device_mode = category == DEVICE

    try:
        day = parse_date(args.get("date") or current.date().isoformat())
    except ValidationError as err:
        errors.append(str(err))
        day = current.date()
    starts = _start_options(service, day, in_view) if allowed else []
    if day == current.date():  # only offer start times that haven't passed
        starts = [s for s in starts if to_minutes(s) > current.hour * 60 + current.minute]

    choosing_device = device_mode and args.get("choose_device") == "1" and not args.get("type_id")
    if args.get("start") and allowed and not choosing_device:
        try:
            start = parse_time(args.get("start"), "Start time")
            attendees = parse_int(args.get("attendees") or 1, "Number of people", 1, 500)
            type_id = parse_optional_int(args.get("type_id"), "Type", 1)
            accessible = parse_bool(args.get("accessible"))
            if device_mode:
                if type_id is None:
                    raise ValidationError("Choose the kind of device first.")
                end_date = parse_date(args.get("return_date") or day.isoformat(), "Return date")
                end = parse_end_time(args.get("return_time"), "Return time")
                if (end_date, to_minutes(end)) <= (day, to_minutes(start)):
                    raise ValidationError("Return it after you collect it.")
                duration = int((datetime.combine(end_date, datetime.min.time())
                                - datetime.combine(day, datetime.min.time())
                                ).total_seconds() // 60) + to_minutes(end) - to_minutes(start)
                attendees = 1
            else:
                duration = parse_int(args.get("duration"), "Duration", 1)
                end_date, end = end_after(day, start, duration)
            search = {"date": day, "start": start, "end": end, "end_date": end_date,
                      "duration": duration, "attendees": attendees, "type_id": type_id,
                      "accessible": accessible}
            if device_mode:
                # a loan needs the desk open when it is collected and returned, and the
                # unit free throughout: the booking rules themselves decide
                results = [r for r in service.resources.list(type_id=type_id, active_only=True,
                                                             accessible_only=accessible)
                           if r["category"] == DEVICE and not service.check(
                               -1, BookingRequest(r["resource_id"], day, start, end,
                                                  "Other", end_date=end_date),
                               enforce_policy=False, role=role)]
            else:
                results = [r for r in service.find_available(day, start, end, type_id,
                                                             attendees, accessible, end_date)
                           if r["category"] in in_view
                           and _fits(service, r, day, start, end, end_date, role)]
            if g.user and service.bookings.user_overlapping(
                    g.user["user_id"], day.isoformat(), start, end, None, end_date.isoformat()) \
                    and not device_mode:
                errors.append("You already have a booking that overlaps this time. "
                              "Cancel it below first, or pick another time.")
            if not results and not device_mode:
                for s in starts:
                    e = to_minutes(s) + duration
                    if s == start or e > 24 * 60:
                        continue
                    starts_at = datetime.combine(day, datetime.min.time()) + timedelta(
                        minutes=to_minutes(s))
                    if starts_at > current and any(
                            r["category"] in in_view
                            and _fits(service, r, day, s, from_minutes(e), day, role)
                            for r in service.find_available_cached(
                                day, s, from_minutes(e), type_id=type_id,
                                min_capacity=attendees, accessible_only=accessible)):
                        alternatives.append(s)
        except ValidationError as err:
            errors.append(str(err))

    my_bookings = (BookingRepository(g.db).for_user(g.user["user_id"], current.date().isoformat())
                   if g.user else [])
    event_places, _ = event_service().my_places(g.user)
    usage = None
    if g.user is not None and role == "student" and category in (None, "study_room"):
        today_used, week_used = service.study_room_usage(g.user["user_id"], day)
        usage = {"day": today_used, "week": week_used,
                 "day_max": settings.get_int("study_room_daily_minutes", 120),
                 "week_max": settings.get_int("study_room_weekly_minutes", 420)}
    request_extra = None      # over an allowance: offer to ask an admin instead
    if args.get("request_extra") and g.user is not None:
        try:
            wanted = ResourceRepository(g.db).get(
                parse_optional_int(args.get("request_extra"), "Resource", 1) or 0)
        except ValidationError:
            wanted = None
        if wanted is not None and wanted["active"] and (
                (wanted["category"] == "study_room" and role == "student")
                or (wanted["category"] == DEVICE and policy == "staff")):
            request_extra = wanted
    collection_days = []
    if device_mode:            # which days each kind of device can be collected
        _slots, days = service.availability.summary()
        for t in types:
            units = [days.get(r["resource_id"], []) for r in service.resources.list(
                type_id=t["type_id"], active_only=True)]
            if units:
                collection_days.append((t["name"], day_list(set().union(*units))
                                        if any(units) else "no collection days yet"))
    guest_search = {key: args[key] for key in (*SEARCH_FIELDS, "choose_device") if key in args}
    switch_role = "student" if role == "staff" else "staff"
    switch_search = {**{k: v for k, v in guest_search.items() if k not in ("as", "resource_id")},
                     "as": switch_role}
    if switch_search.get("category") not in bookable_categories(switch_role):
        switch_search.pop("category", None)
    return render_template(
        "book.html", student_search={**guest_search, "as": "student"},
        staff_search={**guest_search, "as": "staff"}, switch_search=switch_search,
        role=role, allowed=allowed, category=category, device_mode=device_mode,
        types=types, specs=_specs, usage=usage, request_extra=request_extra,
        collection_days=collection_days, device_limit=service.device_limit(policy),
        durations=_duration_options(settings, policy, category),
        starts=starts, day=day, search=search, results=results,
        alternatives=alternatives, errors=errors, reasons=BOOKING_REASONS,
        my_bookings=my_bookings, today=current.date(),
        event_places=event_places,
        last_day=current.date() + timedelta(days=limits["max_days"]) if enforce else None,
        loan_days=settings.get_int("max_loan_days", 7),
        args=args, now=current, departments=DepartmentRepository(g.db).list(),
        guest=session.get("guest_form", {}),
        booking_form=session.pop("booking_form", {}),
    )


def _guest_details(form):
    """What a guest gives instead of logging in: who they are on the university
    record. Their name and department come from the directory, not the form."""
    if not form.get("privacy"):
        raise ValidationError("Please confirm you have read how your details are used.")
    return {"role": parse_role(form.get("guest_role")),
            "institutional_id": validate_institutional_id(form.get("guest_id")),
            "email": validate_email(form.get("email"))}


def _request_from(form):
    """The booking asked for. The kind of booking is only taken from staff and
    admins; for everyone else the resource decides it (the service checks too)."""
    start = parse_time(form.get("start"), "Start time")
    day = parse_date(form.get("date"))
    if form.get("return_time"):           # a device: collected then, returned then
        end_date = parse_date(form.get("return_date") or form.get("date"), "Return date")
        end = parse_end_time(form.get("return_time"), "Return time")
    else:
        duration = parse_int(form.get("duration"), "Duration", 1)
        end_date, end = end_after(day, start, duration)
    booking_type = (form.get("booking_type") or "").strip() or None
    staff = g.get("user") is not None and g.user["role"] == "staff"
    if booking_type and not staff:
        raise ValidationError("Only staff can choose the kind of booking.")
    return BookingRequest(
        resource_id=parse_int(form.get("resource_id"), "Resource", 1),
        booking_date=day, start_time=start, end_time=end, end_date=end_date,
        reason=validate_reason(form.get("reason")),
        attendees=parse_int(form.get("attendees") or 1, "Number of people", 1, 500),
        booking_type=booking_type,
        event_capacity=form.get("event_capacity") if booking_type == "staff_event" else None,
        event_title=form.get("event_title") if booking_type == "staff_event" else None,
        event_description=form.get("event_description") if booking_type == "staff_event"
        else None,
    )


def _book_guest(service, details, req, code_id, request_note=None):
    """After the email code is checked: use up the code, find or create the
    verified guest record from the directory and make the booking - all in ONE
    transaction, so a refused booking leaves nothing behind and keeps the code.
    ``request_note``: a request for an extra study-room appointment, as an
    account can send (the same rules apply to guests)."""
    accounts = account_service()
    with transaction(g.db):
        accounts.consume_code(code_id)            # a replay or a parallel request stops here
        user_id, _record = accounts.guest_identity(details["role"], details["institutional_id"],
                                                   details["email"])
        booking_id = service.create(
            user_id, req, enforce_policy=True, role=details["role"], actor_id=user_id,
            idempotency_key=details.get("form_token"),
            guest=True, request_note=request_note)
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
            note = form.get("request_note") if form.get("request_extra") else None

            def action(key):
                booking_id = service.create(g.user["user_id"], req, enforce_policy=enforce,
                                            role=role, idempotency_key=key, request_note=note)
                booking = service.bookings.get(booking_id)
                if booking["status_id"] == Status.PENDING_APPROVAL:
                    flash(f"Requested {booking['resource_name']} on {req.booking_date:%a %d %b} "
                          f"{booking['start_time']}-{booking['end_time']} (ref #{booking_id}). "
                          "We'll let you know when it's approved.", "success")
                else:
                    flash(f"Booked {booking['resource_name']} on {req.booking_date:%a %d %b} "
                          f"{booking['start_time']}-{booking['end_time']} (ref #{booking_id}). "
                          + ("Collect it from the desk at the start time."
                             if booking["category"] == "physical_device"
                             else "Please check in when you arrive."), "success")
                return url_for("public.book", date=req.booking_date.isoformat())
        else:
            details = _guest_details(form)
            key = form.get("form_token") or ""
            if not FORM_TOKEN_RE.match(key):
                raise ValidationError("This form is out of date. Reload the page and try again.")
            # Refuse a booking that breaks a rule now, before asking for a code.
            problems = service.check(-1, req, enforce_policy=True, role=details["role"])
            if problems:
                raise BookingError(problems)
            # Every guest proves who they are: the details must be one directory
            # record and a code goes to that record's email. The same response is
            # given whatever happened (no directory or account enumeration).
            nonce = secrets.token_urlsafe(16)  # ties the emailed code to this browser
            session["pending_guest"] = {"email": details["email"], "nonce": nonce}
            account_service().start_guest_verification(
                details["role"], details["institutional_id"], details["email"], payload={
                    **{k: form.get(k, "") for k in SEARCH_FIELDS}, **details,
                    "resource_id": req.resource_id, "reason": req.reason,
                    "attendees": req.attendees, "nonce": nonce, "form_token": key},
                ip_address=request.remote_addr or "")
            return redirect(url_for("public.guest_verify"))
        url, duplicate = run_once(form.get("form_token"), action, "create_booking",
                                  {"request": req.fingerprint()})
    except ValidationError as err:
        flash(str(err), "error")
        session["booking_form"] = {k: form.get(k, "") for k in BOOKING_FORM_FIELDS}
        return redirect(back)
    except BookingError as err:
        for problem in err.problems:
            flash(problem, "error")
        session["booking_form"] = {k: form.get(k, "") for k in BOOKING_FORM_FIELDS}
        if codes.ALLOWANCE & set(err.codes) and g.user is not None \
                and not form.get("request_extra"):
            # over the study-room or device allowance: offer to ask an admin instead
            return redirect(url_for("public.book", **{k: form.get(k, "") for k in SEARCH_FIELDS},
                                    request_extra=form.get("resource_id", ""),
                                    reason=form.get("reason", "")))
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
            details = accounts.pending(pending["email"], "guest")
            if details:
                accounts.start_guest_verification(details["role"], details["institutional_id"],
                                                  pending["email"], payload=details,
                                                  ip_address=request.remote_addr or "")
            flash("If a new code can be sent, it's on its way (at most 3 every 15 minutes).",
                  "success")
            return redirect(url_for("public.guest_verify"))
        service = booking_service()
        details = {}
        note = (request.form.get("request_note") or "").strip() or None
        try:
            row = accounts.verify_code(pending["email"], "guest", request.form.get("code"))
            details = accounts.payload_for(row, pending.get("nonce"))
            url = _book_guest(service, details, _request_from(details), row["code_id"], note)
        except ValidationError as err:
            flash(str(err), "error")
            return render_template("verify_code.html", email=pending["email"],
                                   action=url_for("public.guest_verify"),
                                   purpose="confirm this booking",
                                   extra_request=pending.get("extra_request")), 400
        except BookingError as err:
            for problem in err.problems:
                flash(problem, "error")
            allowance = codes.ALLOWANCE & set(err.codes)
            if allowance and note is None:
                # Over an allowance, like an account: offer to send it as a
                # request instead. The code wasn't used, so it works again.
                kind = "device" if codes.DEVICE_ALLOWANCE in allowance else "study_room"
                session["pending_guest"] = {**pending, "extra_request": kind}
                return render_template("verify_code.html", email=pending["email"],
                                       action=url_for("public.guest_verify"),
                                       purpose="send the request", extra_request=kind), 409
            session.pop("pending_guest", None)
            return redirect(url_for("public.book", **{k: details.get(k, "")
                                                      for k in SEARCH_FIELDS}))
        session.pop("pending_guest", None)
        session.pop("guest_form", None)
        return redirect(url)
    return render_template("verify_code.html", email=pending["email"],
                           action=url_for("public.guest_verify"), purpose="confirm this booking",
                           extra_request=pending.get("extra_request"))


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


# ------------------------------------------------------- change a booking
def reschedule_page(booking, enforce_policy, cancel_url, back_url, guest=False, role="student"):
    """Shared GET/POST handler for moving a booking (account page and guest link)."""
    service = booking_service()
    current = now()
    device = booking["category"] == DEVICE
    # the whole length, across days (an overnight room booking, a multi-day loan)
    length = int((datetime.fromisoformat(f"{booking['end_date']}T00:00")
                  - datetime.fromisoformat(f"{booking['booking_date']}T00:00")
                  ).total_seconds() // 60) + to_minutes(booking["end_time"]) \
        - to_minutes(booking["start_time"])
    settings = SettingsRepository(g.db)
    durations = _duration_options(settings, role, booking["category"])
    if not device and length not in [m for m, _ in durations]:
        h, m = divmod(length, 60)
        durations.append((length, f"{h}h{f' {m}m' if m else ''} (current)"))

    if request.method == "POST":
        try:
            day = parse_date(request.form.get("date"))
            start = parse_time(request.form.get("start"), "Start time")
            if device:          # a loan: when it is collected and when it comes back
                end_date = parse_date(request.form.get("return_date"), "Return date")
                end = parse_end_time(request.form.get("return_time"), "Return time")
            else:
                duration = parse_int(request.form.get("duration"), "Duration", 1)
                end_date, end = end_after(day, start, duration)
            req = BookingRequest(booking["resource_id"], day, start, end,
                                 booking["reason"], booking["attendees"], end_date=end_date)
            moved = service.reschedule(booking["booking_id"], req, enforce_policy=enforce_policy,
                                       role=role, actor_id=booking["user_id"])
        except ValidationError as err:
            flash(str(err), "error")
        except BookingError as err:
            for problem in err.problems:
                flash(problem, "error")
        else:
            if moved["status_id"] == Status.PENDING_APPROVAL:
                flash("The new equipment time is reserved while an admin reviews your request.",
                      "success")
            else:
                flash(f"Booking #{booking['booking_id']} moved to {day:%a %d %b}, "
                      f"{req.start_time}-{req.end_time}.", "success")
            return redirect(back_url)
        return redirect(request.full_path.rstrip("?"))    # this page again, on this site

    try:
        day = parse_date(request.args.get("date") or booking["booking_date"])
        duration = parse_int(request.args.get("duration") or length, "Duration", 1)
    except ValidationError as err:
        flash(str(err), "error")
        day, duration = datetime.fromisoformat(booking["booking_date"]).date(), length
    options = [] if device else service.reschedule_options(booking, day, duration,
                                                           enforce_policy, role)
    limits = service.limits(role)
    starts_at = datetime.fromisoformat(f"{booking['booking_date']}T{booking['start_time']}")
    opens = starts_at - timedelta(minutes=settings.get_int("checkin_opens_minutes", 15))
    closes = starts_at + timedelta(minutes=settings.get_int("checkin_grace_minutes", 15))
    extend_url = None
    if device and booking["status_id"] in (Status.CONFIRMED, Status.CHECKED_OUT) \
            and not booking["open_ended"]:
        extend_url = (url_for("public.extend_guest_loan", token=booking["manage_token"]) if guest
                      else url_for("account.extend_loan", booking_id=booking["booking_id"]))
    return render_template(
        "reschedule.html", booking=booking, day=day, duration=duration, device=device,
        extend_url=extend_url, appeal=_guest_appeal_state(service, booking) if guest else None,
        collect_times=_desk_starts(service, day, [booking["resource_id"]]) if device else [],
        collection_days=day_list(service.availability.device_days(booking["resource_id"]))
        if device else "",
        loan_days=settings.get_int("max_loan_days", 7),
        durations=durations, options=options, cancel_url=cancel_url, back_url=back_url,
        guest=guest, today=current.date(), new=request.args.get("new"),
        last_day=current.date() + timedelta(days=limits["max_days"]) if enforce_policy else None,
        editable=(booking["status_id"] == Status.CONFIRMED and starts_at > current),
        can_check_in=(booking["status_id"] == Status.CONFIRMED and not booking["checked_in_at"]
                      and opens <= current <= closes),
        events=service.events.for_booking(booking["booking_id"]),
    )


def _guest_appeal_state(service, booking):
    """A guest has no account page, so their booking page is where they appeal
    no-shows or a suspension on their university record."""
    user = UserRepository(g.db).get(booking["user_id"])
    record = service.directory_record(user) if user else None
    if record is None or not (record["no_show_count"] or record["is_restricted"]):
        return None
    appeals = AppealRepository(g.db).for_identity(user["role"], user["institutional_id"])
    return {"record": record, "status": service.no_show_status(user["user_id"]),
            "pending": next((a for a in appeals if a["status"] == "pending"), None)}


def extend_loan_page(booking, user_id, done_url):
    """Shared GET/POST for asking to keep a device longer than the booked loan
    (account page and guest link): until a new date and time, or open-ended
    (saying what will end it). An admin decides."""
    if booking["category"] != DEVICE:
        abort(404)
    service = booking_service()
    if request.method == "POST":
        form = request.form
        kind = form.get("kind")
        until = f"{form.get('until_date', '')}T{form.get('until_time', '')}" \
            if kind == "until" else None
        try:
            service.request_extension(booking["booking_id"], user_id, kind, form.get("reason"),
                                      until, form.get("end_condition"))
            flash("Extension requested. Keep to your current return time unless it's "
                  "approved - we'll email you the decision.", "success")
            return redirect(done_url)
        except BookingError as err:
            for problem in err.problems:
                flash(problem, "error")
    return render_template(
        "extend_loan.html", booking=booking, form=request.form, back_url=done_url,
        history=ExtensionRepository(g.db).for_booking(booking["booking_id"]),
        loan_days=service.settings.get_int("max_loan_days", 7),
        collection_days=day_list(service.availability.device_days(booking["resource_id"])))


@bp.route("/booking/<token>/extend", methods=["GET", "POST"])
def extend_guest_loan(token):
    booking = _guest_booking(token)
    return extend_loan_page(booking, booking["user_id"],
                            url_for("public.manage_booking", token=token))


@bp.route("/booking/<token>/appeal", methods=["POST"])
def guest_appeal(token):
    """A guest appeals the no-shows or suspension on their university record."""
    booking = _guest_booking(token)
    try:
        appeal_service().submit(booking["user_id"], request.form.get("reason"))
        flash("Your appeal was sent. We'll email you when it's decided.", "success")
    except (ValidationError, BookingError) as err:
        flash(str(err), "error")
    return redirect(url_for("public.manage_booking", token=token))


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
    # a guest follows the same rules as an account of their role (student or staff)
    return reschedule_page(booking, enforce_policy=True,
                           cancel_url=url_for("public.cancel_guest_booking", token=token),
                           back_url=url, guest=True, role=booking["user_role"])


@bp.route("/booking/<token>/calendar.ics")
def booking_calendar_by_token(token):
    """The calendar file for whoever holds the booking's private link (guests,
    and the link in confirmation emails). Pending requests have none."""
    booking = BookingRepository(g.db).get_by_token(token)
    if booking is None or not has_calendar(booking):
        abort(404)
    return calendar_response(booking)


@bp.route("/events/<int:booking_id>/calendar.ics")
@login_required
def event_calendar(booking_id):
    """An event's calendar file, for a student with a place at it."""
    event = BookingRepository(g.db).get(booking_id)
    place = (AttendeeRepository(g.db).get(booking_id, g.user["student_number"])
             if event is not None and g.user["student_number"] else None)
    if event is None or event["booking_type"] != "staff_event" or place is None \
            or place["status"] != "confirmed" or not has_calendar(event):
        abort(404)
    return calendar_response(event)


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


# ------------------------------------------------------------- staff events
@bp.route("/events")
def events():
    """Upcoming staff events students can sign up to."""
    return render_template("events.html", rows=event_service().upcoming(g.user))


@bp.route("/events/<int:booking_id>/signup", methods=["POST"])
@login_required
def event_signup(booking_id):
    try:
        event_service().register(booking_id, g.user["user_id"])
        flash("You're signed up. It's in your notifications too.", "success")
    except BookingError as err:
        for problem in err.problems:
            flash(problem, "error")
    return redirect(url_for("public.events"))


@bp.route("/events/<int:booking_id>/leave", methods=["POST"])
@login_required
def event_leave(booking_id):
    try:
        event_service().cancel(booking_id, g.user["user_id"])
        flash("Your place was given up, so someone else can have it.", "success")
    except BookingError as err:
        flash(str(err), "error")
    return redirect(url_for("account.account", _anchor="event-places")
                    if request.form.get("next") == "account" else url_for("public.events"))
