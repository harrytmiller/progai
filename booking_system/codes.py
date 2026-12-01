"""Stable, machine-readable error codes.

Every rule the booking engine can refuse with has one code. The text shown to
people can change; the codes never do, so tests, logs and the audit trail can
rely on them. ``HTTP_STATUS`` says which status a JSON client (or a page that
re-renders instead of redirecting) should get for each one.
"""

IDENTITY_VERIFICATION_FAILED = "IDENTITY_VERIFICATION_FAILED"
EMAIL_VERIFICATION_REQUIRED = "EMAIL_VERIFICATION_REQUIRED"
ACCOUNT_ALREADY_EXISTS = "ACCOUNT_ALREADY_EXISTS"
BOOKER_RESTRICTED = "BOOKER_RESTRICTED"
UNAUTHORISED_BOOKING_TYPE = "UNAUTHORISED_BOOKING_TYPE"
RESOURCE_NOT_FOUND = "RESOURCE_NOT_FOUND"
RESOURCE_INACTIVE = "RESOURCE_INACTIVE"
INVALID_TIME_RANGE = "INVALID_TIME_RANGE"
OUTSIDE_OPENING_HOURS = "OUTSIDE_OPENING_HOURS"
BOOKING_CONFLICT = "BOOKING_CONFLICT"
CAPACITY_EXCEEDED = "CAPACITY_EXCEEDED"
DEVICE_UNAVAILABLE = "DEVICE_UNAVAILABLE"
INVALID_STATUS_TRANSITION = "INVALID_STATUS_TRANSITION"
IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
HOLD_EXPIRED = "HOLD_EXPIRED"
# A resource with a booking in progress or a device out can't be changed or closed
RESOURCE_IN_USE = "RESOURCE_IN_USE"
# Existing fair-use rules (days ahead, length, number of bookings, slot grid)
POLICY_LIMIT = "POLICY_LIMIT"
# Over a student's daily / weekly study-room allowance: they can request it instead
STUDY_ROOM_ALLOWANCE = "STUDY_ROOM_ALLOWANCE"
# Staff over the number of devices they can have at once: they can request more
DEVICE_ALLOWANCE = "DEVICE_ALLOWANCE"
# Refusals that can be sent to an admin as a request instead
ALLOWANCE = frozenset({STUDY_ROOM_ALLOWANCE, DEVICE_ALLOWANCE})
PERMISSION_DENIED = "PERMISSION_DENIED"
NOT_FOUND = "NOT_FOUND"
VALIDATION_FAILED = "VALIDATION_FAILED"

HTTP_STATUS = {
    VALIDATION_FAILED: 422, INVALID_TIME_RANGE: 422, OUTSIDE_OPENING_HOURS: 422,
    POLICY_LIMIT: 422, STUDY_ROOM_ALLOWANCE: 422, DEVICE_ALLOWANCE: 422, IDENTITY_VERIFICATION_FAILED: 422,
    EMAIL_VERIFICATION_REQUIRED: 401,
    PERMISSION_DENIED: 403, BOOKER_RESTRICTED: 403, UNAUTHORISED_BOOKING_TYPE: 403,
    NOT_FOUND: 404, RESOURCE_NOT_FOUND: 404,
    RESOURCE_INACTIVE: 409, BOOKING_CONFLICT: 409, CAPACITY_EXCEEDED: 409,
    DEVICE_UNAVAILABLE: 409, INVALID_STATUS_TRANSITION: 409, IDEMPOTENCY_CONFLICT: 409,
    HOLD_EXPIRED: 409, ACCOUNT_ALREADY_EXISTS: 409, RESOURCE_IN_USE: 409,
}


def http_status(code):
    return HTTP_STATUS.get(code, 400)


class Problem(str):
    """One broken rule: behaves exactly like its message (a str), and also
    carries ``.code``. Existing code that treats problems as text keeps working."""

    def __new__(cls, code, message):
        obj = super().__new__(cls, message)
        obj.code = code
        return obj

    def __reduce__(self):
        return (Problem, (self.code, str(self)))
