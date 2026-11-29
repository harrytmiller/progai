"""Login, logout and (optional) self-registration."""

from flask import (Blueprint, flash, g, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from ..repositories import DepartmentRepository, SettingsRepository, UserRepository
from ..validation import (ValidationError, validate_email, validate_name,
                          validate_password, validate_university_id)

bp = Blueprint("auth", __name__)


def _safe_next(target):
    """Only allow redirects to paths on this site (prevents open redirects)."""
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return None


def _start_session(user):
    session.clear()
    session["user_id"] = user["user_id"]


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        user = UserRepository(g.db).get_by_email(email)
        # Same message for unknown email and wrong password, so the form
        # cannot be used to discover who has an account.
        if (user is None or user["is_guest"] or not user["password_hash"]
                or not check_password_hash(user["password_hash"], password)):
            flash("Email or password is incorrect.", "error")
            return render_template("login.html", email=email), 401
        _start_session(user)
        default = url_for("admin.bookings") if user["role"] == "admin" else url_for("public.book")
        return redirect(_safe_next(request.args.get("next")) or default)
    return render_template("login.html", email="")


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("public.home"))


@bp.route("/register", methods=["GET", "POST"])
def register():
    if not SettingsRepository(g.db).get_bool("registration_enabled"):
        return render_template("register_closed.html"), 403

    departments = DepartmentRepository(g.db).list()
    form = request.form if request.method == "POST" else {}
    if request.method == "POST":
        users = UserRepository(g.db)
        try:
            full_name = validate_name(form.get("full_name"))
            university_id = validate_university_id(form.get("university_id"))
            email = validate_email(form.get("email"))
            password = validate_password(form.get("password"))
            if password != form.get("confirm_password"):
                raise ValidationError("Passwords do not match.")
            department_id = int(form.get("department_id") or 0) or None
            if department_id and department_id not in {d["department_id"] for d in departments}:
                raise ValidationError("Choose a department from the list.")
            course = validate_name(form.get("course"), "Course", 120)
            matches = users.find_by_email_or_id(email, university_id)
            guest = None
            if matches:
                # Someone who booked as a guest can register with the same
                # email and University ID; their past bookings carry over.
                if (len(matches) == 1 and matches[0]["is_guest"]
                        and matches[0]["email"] == email
                        and matches[0]["university_id"] == university_id):
                    guest = matches[0]
                else:
                    raise ValidationError(
                        "An account with that email or University ID already exists.")
            if not form.get("privacy"):
                raise ValidationError("Please confirm you have read how your data is used.")
        except (ValidationError, ValueError) as err:
            flash(str(err) if isinstance(err, ValidationError) else "Check the form and try again.",
                  "error")
            return render_template("register.html", form=form, departments=departments), 400

        if guest:
            user_id = guest["user_id"]
            users.upgrade_guest(user_id, full_name, generate_password_hash(password),
                                department_id, course)
        else:
            user_id = users.create(university_id, full_name, email,
                                   generate_password_hash(password),
                                   role="student", department_id=department_id,
                                   course=course)
        _start_session(users.get(user_id))
        flash("Account created. You can now book a space.", "success")
        return redirect(url_for("public.book"))

    return render_template("register.html", form=form, departments=departments)
