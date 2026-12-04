"""Admin: resources and when they can be booked - the resource tables and
forms, availability slots, device collection days, a resource's opening hours,
campus hours and closures."""

import json
import sqlite3

from flask import (
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from ...db import CATEGORY_LABELS, transaction
from ...repositories import (
    AvailabilityRepository,
    DepartmentRepository,
    ResourceRepository,
)
from ...services import BookingError
from ...services.common import day_list
from ...validation import (
    ValidationError,
    from_minutes,
    parse_bool,
    parse_date,
    parse_end_time,
    parse_id_in,
    parse_int,
    parse_optional_int,
    parse_time,
    to_minutes,
    validate_name,
    validate_optional_text,
)
from .. import (
    booking_service,
)
from .shared import (
    DAY_NAMES,
    _applied_message,
    _audit,
    _impact_page,
    _today,
    bp,
)


# ----------------------------------------------------------------- resources
@bp.route("/resources")
def resources():
    """Three tables (labs and classrooms, study rooms, physical devices), plus
    the other kinds this campus has."""
    rows = ResourceRepository(g.db).list()
    groups = [(category, label, [r for r in rows if r["category"] == category])
              for category, label in CATEGORY_LABELS.items()]
    slots, days = AvailabilityRepository(g.db).summary()
    return render_template("admin/resources.html",
                           groups=[grp for grp in groups if grp[2] or grp[0] in (
                               "lab_classroom", "study_room", "physical_device")],
                           slots=slots, days={rid: day_list(d) for rid, d in days.items()})


def _parse_specs(text):
    """'Key: value' lines -> a dict (the resource's specifications)."""
    specs = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        if not sep or not key.strip() or not value.strip():
            raise ValidationError(f"Write each specification as 'Name: value' ('{line[:40]}').")
        if len(key.strip()) > 40 or len(value.strip()) > 120 or len(specs) >= 30:
            raise ValidationError("Keep specifications short: up to 30 lines, names up to 40 "
                                  "and values up to 120 characters.")
        specs[key.strip()] = value.strip()
    return specs


def _resource_from_form(form, types, departments):
    name = validate_name(form.get("name"), "Name", 80)
    type_id = parse_int(form.get("type_id"), "Type", 1)
    kinds = {t["type_id"]: t["category"] for t in types}
    if type_id not in kinds:
        raise ValidationError("Choose a resource type.")
    device = kinds[type_id] == "physical_device"
    return {"name": name, "type_id": type_id,
            "location": validate_optional_text(form.get("location"), "Location", 120),
            "capacity": 1 if device else parse_int(form.get("capacity"), "Capacity", 1, 500),
            "accessible": parse_bool(form.get("accessible")),
            "department_id": parse_id_in(form.get("department_id"),
                                         {d["department_id"] for d in departments},
                                         "Department"),
            "active": parse_bool(form.get("active")),
            "description": validate_optional_text(form.get("description"), "Description",
                                                  1000),
            "attributes": _parse_specs(form.get("specs")),
            "device_number": parse_optional_int(form.get("device_number"), "Unit number", 1,
                                                9999) if device else None}




@bp.route("/resources/new", methods=["GET", "POST"])
@bp.route("/resources/<int:resource_id>", methods=["GET", "POST"])
def edit_resource(resource_id=None):
    repo = ResourceRepository(g.db)
    types, departments = repo.types(), DepartmentRepository(g.db).list()
    resource = repo.get(resource_id) if resource_id else None
    if resource_id and resource is None:
        abort(404)
    form = request.form if request.method == "POST" else (
        {**dict(resource), "specs": "\n".join(f"{k}: {v}" for k, v in
                                               json.loads(resource["attributes"]).items())}
        if resource else {"capacity": 1, "active": 1})   # step-free: ticked only when it is
    if request.method == "POST":
        try:
            data = _resource_from_form(form, types, departments)
            if resource:
                impact = booking_service().update_resource(
                    resource_id, data, g.user["user_id"], confirm=parse_bool(form.get("confirm")))
                if not impact["applied"]:
                    return _impact_page(impact, f"Save changes to {resource['name']}")
                flash(_applied_message(impact, f"Resource '{data['name']}' saved."), "success")
                return redirect(url_for("admin.resources"))
            with transaction(g.db):
                new_id = repo.create(**data)
                _audit("resource_created", "resource", new_id, name=data["name"])
        except ValidationError as err:
            flash(str(err), "error")
        except BookingError as err:
            for problem in err.problems:
                flash(problem, "error")
        except sqlite3.IntegrityError as err:
            flash("That device type already has that unit number." if "device" in str(err)
                  else "A resource with that name already exists.", "error")
        else:
            flash(f"Resource '{data['name']}' saved.", "success")
            return redirect(url_for("admin.resources"))
    availability = AvailabilityRepository(g.db)
    return render_template("admin/resource_form.html", form=form, resource=resource,
                           types=types, departments=departments, day_names=DAY_NAMES,
                           campus_hours=availability.opening_hours(),
                           own_hours=availability.resource_hours(resource_id) if resource else {},
                           slots=availability.slots(resource_id) if resource else [],
                           device_days=availability.device_days(resource_id) if resource else [],
                           booking_count=repo.booking_count(resource_id) if resource else 0)


@bp.route("/resources/<int:resource_id>/hours", methods=["POST"])
def resource_hours(resource_id):
    if ResourceRepository(g.db).get(resource_id) is None:
        abort(404)
    try:
        hours = {}
        for dow in range(7):
            if not parse_bool(request.form.get(f"custom_{dow}")):
                hours[dow] = None
                continue
            closed = parse_bool(request.form.get(f"closed_{dow}"))
            open_t = parse_time(request.form.get(f"open_{dow}") or "00:00", f"{DAY_NAMES[dow]} opening")
            close_t = parse_end_time(request.form.get(f"close_{dow}") or "00:00",
                                     f"{DAY_NAMES[dow]} closing")
            if not closed and close_t <= open_t:
                raise ValidationError(f"{DAY_NAMES[dow]}: closing time must be after opening.")
            hours[dow] = (open_t, close_t, closed)
        impact = booking_service().set_resource_hours(resource_id, hours, g.user["user_id"],
                                                      confirm=parse_bool(request.form.get(
                                                          "confirm")))
    except ValidationError as err:
        flash(str(err), "error")
    except BookingError as err:
        for problem in err.problems:
            flash(problem, "error")
    else:
        if not impact["applied"]:
            return _impact_page(impact, "Change this resource's opening hours")
        flash(_applied_message(impact, "Opening hours for this resource saved."), "success")
    return redirect(url_for("admin.edit_resource", resource_id=resource_id))


def _slot_times(form):
    """Slots from the form: one (start, end), or a run of them generated from
    a first start, a last end and a length (with an optional gap between)."""
    if form.get("mode") == "single":
        return [(parse_time(form.get("start"), "Slot start"),
                 parse_end_time(form.get("end"), "Slot end"))]
    first = to_minutes(parse_time(form.get("start"), "First slot starts"))
    last = to_minutes(parse_end_time(form.get("end"), "Last slot ends"))
    length = parse_int(form.get("length"), "Slot length (minutes)", 15, 480)
    gap = parse_int(form.get("gap") or 0, "Gap between slots (minutes)", 0, 240)
    if last - first < length:
        raise ValidationError("The last slot must end at least one slot length after the "
                              "first starts.")
    times, at = [], first
    while at + length <= last:
        times.append((from_minutes(at), from_minutes(at + length)))
        at += length + gap
    return times


@bp.route("/resources/<int:resource_id>/slots", methods=["POST"])
def resource_slots(resource_id):
    """Set, add or clear availability slots for a lab, classroom or study room."""
    if ResourceRepository(g.db).get(resource_id) is None:
        abort(404)
    form = request.form
    try:
        days = [parse_int(d, "Day", 0, 6) for d in form.getlist("days")]
        mode = form.get("mode")
        slots = [] if mode == "clear" else _slot_times(form)
        impact = booking_service().set_resource_slots(
            resource_id, days, slots, g.user["user_id"],
            confirm=parse_bool(form.get("confirm")), replace=mode != "single")
    except ValidationError as err:
        flash(str(err), "error")
    except BookingError as err:
        for problem in err.problems:
            flash(problem, "error")
    else:
        if not impact["applied"]:
            return _impact_page(impact, "Change this resource's availability slots")
        flash(_applied_message(impact, "Availability slots saved."), "success")
    return redirect(url_for("admin.edit_resource", resource_id=resource_id) + "#slots-h")


@bp.route("/resources/<int:resource_id>/device-days", methods=["POST"])
def device_days(resource_id):
    """Set the weekdays a device can be collected and returned on."""
    if ResourceRepository(g.db).get(resource_id) is None:
        abort(404)
    form = request.form
    try:
        days = [parse_int(d, "Day", 0, 6) for d in form.getlist("days")]
        impact = booking_service().set_device_days(
            resource_id, days, g.user["user_id"], confirm=parse_bool(form.get("confirm")),
            same_type=parse_bool(form.get("same_type")))
    except ValidationError as err:
        flash(str(err), "error")
    except BookingError as err:
        for problem in err.problems:
            flash(problem, "error")
    else:
        if not impact["applied"]:
            return _impact_page(impact, "Change the collection days")
        flash(_applied_message(impact, "Collection days saved." if days else
                               "Collection days cleared: it can't be booked until you set "
                               "some."), "success")
    return redirect(url_for("admin.edit_resource", resource_id=resource_id) + "#desk-h")


@bp.route("/resources/<int:resource_id>/slots/<int:slot_id>/delete", methods=["POST"])
def delete_resource_slot(resource_id, slot_id):
    try:
        impact = booking_service().delete_resource_slot(resource_id, slot_id,
                                                        g.user["user_id"],
                                                        parse_bool(request.form.get("confirm")))
    except BookingError as err:
        for problem in err.problems:
            flash(problem, "error")
    else:
        if not impact["applied"]:
            return _impact_page(impact, "Remove this availability slot")
        flash(_applied_message(impact, "Slot removed."), "success")
    return redirect(url_for("admin.edit_resource", resource_id=resource_id) + "#slots-h")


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
    with transaction(g.db):
        repo.delete(resource_id)
        _audit("resource_deleted", "resource", resource_id, name=resource["name"])
    flash(f"Resource '{resource['name']}' deleted.", "success")
    return redirect(url_for("admin.resources"))


# -------------------------------------------------------------- availability
@bp.route("/availability", methods=["GET", "POST"])
def availability():
    repo = AvailabilityRepository(g.db)
    if request.method == "POST":
        try:
            hours = {}
            for dow in range(7):
                closed = parse_bool(request.form.get(f"closed_{dow}"))
                open_t = parse_time(request.form.get(f"open_{dow}"), f"{DAY_NAMES[dow]} opening")
                close_t = parse_end_time(request.form.get(f"close_{dow}"),
                                         f"{DAY_NAMES[dow]} closing")
                if not closed and close_t <= open_t:
                    raise ValidationError(f"{DAY_NAMES[dow]}: closing time must be after opening.")
                hours[dow] = (open_t, close_t, closed)
            impact = booking_service().set_campus_hours(hours, g.user["user_id"],
                                                        confirm=parse_bool(request.form.get(
                                                            "confirm")))
        except ValidationError as err:
            flash(str(err), "error")
        except BookingError as err:
            for problem in err.problems:
                flash(problem, "error")
        else:
            if not impact["applied"]:
                return _impact_page(impact, "Change the campus opening hours")
            flash(_applied_message(impact, "Opening hours saved."), "success")
            return redirect(url_for("admin.availability"))
    return render_template("admin/availability.html", hours=repo.opening_hours(),
                           day_names=DAY_NAMES,
                           closures=repo.closures(_today().isoformat()),
                           resources=ResourceRepository(g.db).list())


@bp.route("/availability/closures", methods=["POST"])
def add_closure():
    form = request.form
    try:
        impact = booking_service().add_closure(
            parse_date(form.get("closure_date"), "Closure date"),
            resource_id=parse_id_in(form.get("resource_id"),
                                    {r["resource_id"] for r in ResourceRepository(g.db).list()},
                                    "Resource"),
            reason=validate_optional_text(form.get("reason"), "Reason", 120),
            start_time=(form.get("start_time") or "").strip() or None,
            end_time=(form.get("end_time") or "").strip() or None,
            actor_id=g.user["user_id"], confirm=parse_bool(form.get("confirm")))
    except (ValidationError, BookingError) as err:
        flash(str(err), "error")
        return redirect(url_for("admin.availability"))
    if not impact["applied"]:
        return _impact_page(impact, "Add this closure")
    flash(_applied_message(impact, "Closure added."), "success")
    return redirect(url_for("admin.availability"))


@bp.route("/availability/closures/<int:closure_id>/delete", methods=["POST"])
def delete_closure(closure_id):
    with transaction(g.db):
        AvailabilityRepository(g.db).delete_closure(closure_id)
        _audit("closure_removed", "resource", None, closure_id=closure_id)
    flash("Closure removed.", "success")
    return redirect(url_for("admin.availability"))
