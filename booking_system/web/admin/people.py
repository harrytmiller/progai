"""Admin: people - student and staff records, accounts (details, suspension,
restriction, no-show forgiveness and exemption, identity, role, erasure)."""

import sqlite3

from flask import (
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from ...db import transaction
from ...permissions import admin_emails, is_admin
from ...repositories import (
    AppealRepository,
    AttendeeRepository,
    BookingRepository,
    DepartmentRepository,
    DirectoryRepository,
    NoShowRepository,
    UserRepository,
)
from ...services import BookingError
from ...validation import (
    ValidationError,
    parse_bool,
    parse_choice,
    parse_date,
    parse_id_in,
    validate_email,
    validate_institutional_id,
    validate_name,
    validate_optional_text,
)
from .. import (
    account_service,
    appeal_service,
    booking_service,
    now,
)
from .shared import (
    PAGE_SIZE,
    _audit,
    _page,
    _today,
    bp,
    log,
)


# ------------------------------------------------------- university records
@bp.route("/records")
def records():
    """Students (or staff) on the university record, with or without an
    account, with booking counts. Search and filters run in one SQL query."""
    kind = request.args.get("kind") if request.args.get("kind") in ("student", "staff") \
        else "student"
    repo = DirectoryRepository(g.db)
    extras = repo.extras(kind)
    page = _page()
    yes_no = {"yes": True, "no": False}
    rows, total = repo.records(
        kind, (request.args.get("q") or "").strip()[:100] or None,
        request.args.get("extra") if request.args.get("extra") in extras else None,
        yes_no.get(request.args.get("registered")), yes_no.get(request.args.get("restricted")),
        now().isoformat(timespec="minutes"), PAGE_SIZE, (page - 1) * PAGE_SIZE)
    args = {k: v for k, v in request.args.items() if k != "page"}
    return render_template("admin/records.html", kind=kind, rows=rows, total=total, page=page,
                           pages=max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1), args=args,
                           extras=extras)


@bp.route("/records/<kind>/<key>")
def record_detail(kind, key):
    if kind not in ("student", "staff"):
        abort(404)
    record = DirectoryRepository(g.db).get(kind, key)
    if record is None:
        abort(404)
    user = UserRepository(g.db).get_by_identity(kind, key)
    bookings = BookingRepository(g.db).search(user_id=user["user_id"], limit=None)[0] \
        if user else []
    statuses = {}
    for b in bookings:
        statuses[b["status"]] = statuses.get(b["status"], 0) + 1
    return render_template(
        "admin/record.html", kind=kind, record=record, user=user, bookings=bookings,
        statuses=statuses,
        attendance=AttendeeRepository(g.db).history_for_student(key) if kind == "student"
        else [],
        no_shows=NoShowRepository(g.db).history(user["user_id"] if user else None, kind, key),
        appeals=AppealRepository(g.db).for_identity(kind, key))


@bp.route("/records/<kind>/<key>/invite", methods=["POST"])
def invite_record(kind, key):
    if kind not in DirectoryRepository.TABLES or not current_app.config["ADMIN_USER_INVITES_ENABLED"]:
        abort(404)
    if DirectoryRepository(g.db).get(kind, key) is None:
        abort(404)
    activation_url = current_app.config["BASE_URL"].rstrip("/") + url_for("auth.accept_invitation")
    try:
        account_service().send_invitation(kind, key, current_app.secret_key, activation_url,
                                          g.user["user_id"])
    except ValidationError as err:
        flash(str(err), "error")
    else:
        flash("Invitation queued for delivery.", "success")
    return redirect(url_for("admin.record_detail", kind=kind, key=key))


@bp.route("/records/<kind>/<key>/restriction", methods=["POST"])
def record_restriction(kind, key):
    restricted = parse_bool(request.form.get("restricted"))
    try:
        appeal_service().set_record_restriction(kind, key, restricted, g.user["user_id"],
                                                request.form.get("reason"))
        flash("Booking restricted for this record." if restricted else "Restriction lifted.",
              "success")
    except (ValidationError, BookingError) as err:
        flash(str(err), "error")
    return redirect(url_for("admin.record_detail", kind=kind, key=key))


# --------------------------------------------------------------------- users
@bp.route("/users")
def users():
    q = request.args.get("q", "")
    role = request.args.get("role") if request.args.get("role") in ("student", "staff", "admin") \
        else None
    return render_template("admin/users.html", rows=UserRepository(g.db).search(
        q, role, admin_emails=admin_emails()), q=q, role=role)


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
        record=service.directory_record(user),
        counts=BookingRepository(g.db).status_counts_for_user(user_id),
        no_shows=service.no_show_status(user_id),
        departments=DepartmentRepository(g.db).list(), today=_today().isoformat())


@bp.route("/users/<int:user_id>/details", methods=["POST"])
def user_details(user_id):
    if _user_or_404(user_id)["identity_verified_at"]:
        flash("Name, email, ID and course or department come from the university record, so they can't be changed here.", "error")
        return redirect(url_for("admin.user_record", user_id=user_id))
    form = request.form
    try:
        values = {"full_name": validate_name(form.get("full_name")),
                      "email": validate_email(form.get("email")),
                      "university_id": validate_institutional_id(form.get("university_id"), "University ID"),
                      "department_id": parse_id_in(form.get("department_id"),
                                                DepartmentRepository(g.db).ids(), "Department"),
                      "course": validate_optional_text(form.get("course"), "Course") or None}
        with transaction(g.db):
            UserRepository(g.db).update_identity(user_id, **values)
            _audit("details_changed", "user", user_id, fields=sorted(values))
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
        try:
            appeal_service().suspend(user_id, until, reason, g.user["user_id"])
        except BookingError as err:
            flash(str(err), "error")
        else:
            log.info("User %s suspended until %s by %s", user_id, until, g.user["user_id"])
            flash("Booking suspended for this person; they have been told.", "success")
    return redirect(url_for("admin.user_record", user_id=user_id))


@bp.route("/users/<int:user_id>/unsuspend", methods=["POST"])
def unsuspend_user(user_id):
    _user_or_404(user_id)
    appeal_service().unsuspend(user_id, g.user["user_id"])
    flash("Suspension lifted.", "success")
    return redirect(url_for("admin.user_record", user_id=user_id))


@bp.route("/users/<int:user_id>/no-shows/reset", methods=["POST"])
def reset_no_shows(user_id):
    _user_or_404(user_id)
    appeal_service().forgive_no_shows(user_id, g.user["user_id"])
    flash("Past no-shows forgiven: they no longer count towards the limit.", "success")
    return redirect(url_for("admin.user_record", user_id=user_id))


@bp.route("/users/<int:user_id>/restriction", methods=["POST"])
def set_restriction(user_id):
    _user_or_404(user_id)
    restricted = parse_bool(request.form.get("restricted"))
    try:
        appeal_service().set_restriction(user_id, restricted, g.user["user_id"],
                                         request.form.get("reason"))
        flash("Booking restricted." if restricted else "Restriction lifted.", "success")
    except (ValidationError, BookingError) as err:
        flash(str(err), "error")
    return redirect(url_for("admin.user_record", user_id=user_id))


@bp.route("/users/<int:user_id>/no-shows/exempt", methods=["POST"])
def exempt_no_shows(user_id):
    _user_or_404(user_id)
    exempt = parse_bool(request.form.get("exempt"))
    with transaction(g.db):
        UserRepository(g.db).set_no_show_exempt(user_id, exempt)
        _audit("no_show_exemption", "user", user_id, exempt=exempt)
        service = booking_service()
        service.apply_no_show_rule(service.users.get(user_id))
    flash("No-show exemption " + ("on (for example an agreed accessibility need)."
                                  if exempt else "removed."), "success")
    return redirect(url_for("admin.user_record", user_id=user_id))


@bp.route("/users/<int:user_id>/identity", methods=["POST"])
def move_identity(user_id):
    """A person's university record changed (e.g. a student who became staff)."""
    _user_or_404(user_id)
    try:
        account_service().move_to_record(user_id, request.form.get("role"),
                                         request.form.get("institutional_id"),
                                         g.user["user_id"])
        flash("The account now uses the new university record; the person has been told.",
              "success")
    except (ValidationError, BookingError) as err:
        flash(str(err), "error")
    return redirect(url_for("admin.user_record", user_id=user_id))


@bp.route("/users/<int:user_id>/role", methods=["POST"])
def set_role(user_id):
    """Student or staff, for an account with no university record (an older
    account). Admin access isn't a role: it comes only from ADMIN_EMAILS."""
    repo = UserRepository(g.db)
    target = _user_or_404(user_id)
    try:
        role = parse_choice(request.form.get("role"), {"student", "staff"}, "Role")
    except ValidationError:
        abort(400)
    if target["identity_verified_at"]:
        flash(f"{target['full_name']}'s role comes from their university record "
              f"({target['role']}).", "error")
        return redirect(url_for("admin.users", q=request.args.get("q", "")))
    with transaction(g.db):
        repo.set_role(user_id, role)
        _audit("role_changed", "user", user_id, **{"from": target["role"], "to": role})
    log.info("User %s role set to %s by %s", user_id, role, g.user["user_id"])
    flash(f"{target['full_name']} is now {role}.", "success")
    return redirect(url_for("admin.users", q=request.args.get("q", "")))


@bp.route("/users/<int:user_id>/delete", methods=["POST"])
def delete_user(user_id):
    target = _user_or_404(user_id)
    if target["user_id"] == g.user["user_id"]:
        flash("You can't delete your own account from here.", "error")
        return redirect(url_for("admin.users"))
    if is_admin(target) and UserRepository(g.db).count_admins(admin_emails()) <= 1:
        flash("There must be at least one admin.", "error")
        return redirect(url_for("admin.users"))
    try:
        outcome = account_service().delete_or_anonymise(user_id, g.user["user_id"])
    except BookingError as err:
        flash(str(err), "error")
        return redirect(url_for("admin.users"))
    if outcome == "anonymised":
        flash(f"{target['full_name']}'s personal details were erased. Their bookings stay in "
              "the history anonymously, so reports don't change.", "success")
    else:
        flash(f"{target['full_name']} was deleted.", "success")
    return redirect(url_for("admin.users"))
