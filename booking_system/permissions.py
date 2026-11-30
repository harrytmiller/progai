"""Who may do what. Every route checks permissions through ``can()`` or the
``permission_required`` decorator, so this table is the single source of truth.

| Permission               | Student | Staff | Admin |
|--------------------------|:-------:|:-----:|:-----:|
| book                     |   yes   |  yes  |  yes  |
| join_waitlist            |   yes   |  yes  |  yes  |
| view_department_bookings |         |  yes  |  yes  |
| mark_attendance          |         |  yes  |  yes  |
| create_recurring         |         |  yes  |  yes  |
| view_department_analytics|         |  yes  |  yes  |
| manage_bookings          |         |       |  yes  |
| manage_resources         |         |       |  yes  |
| manage_users             |         |       |  yes  |
| manage_settings          |         |       |  yes  |
| view_analytics           |         |       |  yes  |
| view_audit_log           |         |       |  yes  |

Staff see and act on bookings only for resources owned by their own
department; admins see everything. Students only ever see their own bookings.
"""

STUDENT = frozenset({"book", "join_waitlist"})
STAFF = STUDENT | {"view_department_bookings", "mark_attendance", "create_recurring",
                   "view_department_analytics"}
ADMIN = STAFF | {"manage_bookings", "manage_resources", "manage_users", "manage_settings",
                 "view_analytics", "view_audit_log"}

ROLE_PERMISSIONS = {"student": STUDENT, "staff": STAFF, "admin": ADMIN}


def can(user, permission):
    if not user:
        return False
    return permission in ROLE_PERMISSIONS.get(user["role"], frozenset())


def policy_role(user):
    """Which fair-use limits apply: 'student', 'staff', or None (admins: no limits)."""
    if user is None:
        return "student"          # guests follow the student rules
    return {"admin": None, "staff": "staff"}.get(user["role"], "student")


def can_manage_resource_bookings(user, resource_department_id):
    """Admins: any resource. Staff: only resources owned by their department."""
    if can(user, "manage_bookings"):
        return True
    return (can(user, "view_department_bookings") and user["department_id"] is not None
            and user["department_id"] == resource_department_id)
