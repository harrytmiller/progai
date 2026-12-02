"""Device circulation: computer requests (approve / decline), collection,
returns, holds and releases, and the scheduled collection and return checks.

It runs on the same BookingService (``core``) as everything else, so every
status change still goes through ``core.transition`` (state machine, no-show
penalty, audit, notifications) inside one transaction. BookingService keeps
one-line delegates for these methods, so existing callers are unchanged.
"""

from datetime import datetime, timedelta

from .. import codes
from ..db import Status, transaction
from ..repositories import ExtensionRepository
from ..timeutil import elapsed, shift, utc_stamp
from ..validation import iso, parse_int
from .common import (
    DESK_HOURS,
    DEVICE_TYPES,
    OPEN_END_DATE,
    BookingError,
    _ends_at,
    _local_text,
    _required_reason,
    _starts_at,
    db_errors_as_booking_errors,
    refuse_own,
    short_slot,
)

# How long after a release an admin's hold can still restore the booking
RESTORE_DAYS = 7


class DeviceService:
    def __init__(self, core):
        self.core = core
        self.conn, self.clock = core.conn, core.clock
        self.bookings, self.users, self.settings = core.bookings, core.users, core.settings
        self.events, self.notifier = core.events, core.notifier
        self.extensions = ExtensionRepository(core.conn)

    def check_out(self, booking_id, actor_id):
        """Staff hand a device over: from check-in opening until the loan ends,
        or until an admin's hold ends if that is later."""
        with transaction(self.conn), db_errors_as_booking_errors():
            booking = self.core.get_or_fail(booking_id)
            if booking["booking_type"] not in DEVICE_TYPES:
                raise BookingError("Only device loans are checked out.",
                                   codes.INVALID_STATUS_TRANSITION)
            if booking["status_id"] != Status.CONFIRMED:
                raise BookingError(f"This loan is {booking['status']}, so it can't be checked "
                                   "out.", codes.INVALID_STATUS_TRANSITION)
            opens, _ = self.core.checkin_window(booking)
            closes = _ends_at(booking)
            if booking["hold_until"]:
                closes = max(closes, datetime.fromisoformat(booking["hold_until"]))
            now = self.clock()
            if now < opens or now >= closes:
                raise BookingError(f"This loan can be collected from {opens:%a %d %b %H:%M} "
                                   f"until {closes:%a %d %b %H:%M}.",
                                   codes.INVALID_STATUS_TRANSITION)
            out = self.bookings.outstanding_checkout(booking["resource_id"], booking_id)
            if out is not None:
                raise BookingError(f"{booking['resource_name']} is still out on loan "
                                   f"#{out['booking_id']}.", codes.DEVICE_UNAVAILABLE)
            at = _local_text(now)
            fields = {"checked_in_at": at, "collected_at": at}
            if booking["hold_until"] and booking["expected_return_at"] \
                    and booking["hold_until"] > booking["expected_return_at"]:
                # the device was kept for them until then, so it isn't due back sooner:
                # the loan now ends when the hold did
                fields["end_date"], fields["end_time"] = booking["hold_until"].split("T")
            loan = self.core.transition(booking, Status.CHECKED_OUT, actor_id, "collected",
                                        admin=True, fields=fields)
            due = ("It's an open-ended loan: bring it back when it is no longer needed"
                   if loan["open_ended"] else "Bring it back to the desk by "
                   f"{datetime.fromisoformat(loan['expected_return_at']):%A %d %B %H:%M}")
            self.notifier.notify(loan["user_id"], f"Collected: {loan['resource_name']}",
                                 f"You collected {loan['resource_name']} (loan #{booking_id}). "
                                 f"{due} (the desk takes returns {DESK_HOURS[0]}-"
                                 f"{DESK_HOURS[1]}). Need it longer? Ask for an extension "
                                 "before it is due.", self.core.manage_link(loan),
                                 kind="device_collected", booking_id=booking_id)

    def return_device(self, booking_id, actor_id):
        """The device came back. days_late = whole 24-hour periods after it was
        due (real time, so a clock change doesn't add or lose one); recorded, not
        penalised. Recording a return twice changes nothing."""
        with transaction(self.conn), db_errors_as_booking_errors():
            booking = self.core.get_or_fail(booking_id)
            if booking["status_id"] == Status.RETURNED:
                return
            if booking["status_id"] != Status.CHECKED_OUT:
                raise BookingError("Only a device that was checked out can be returned.",
                                   codes.INVALID_STATUS_TRANSITION)
            now = self.clock()
            fields = {"actual_return_at": _local_text(now)}
            if booking["open_ended"]:      # an open-ended loan ends when it comes back
                minutes_late = 0
                fields["end_date"], fields["end_time"] = _local_text(now).split("T")
                if fields["end_date"] == booking["booking_date"] and \
                        fields["end_time"] <= booking["start_time"]:
                    fields["end_time"] = booking["start_time"][:3] + "59"
            else:      # days late is derived from the two times, never stored
                late = elapsed(datetime.fromisoformat(booking["expected_return_at"]), now)
                minutes_late = max(0, int(late.total_seconds() // 60))
            self.core.transition(booking, Status.RETURNED, actor_id,
                             f"returned {minutes_late} min late" if minutes_late else "returned",
                             admin=True, fields=fields)
            late = (f" It came back {minutes_late // 60}h {minutes_late % 60:02d}m after it was "
                    "due." if minutes_late else "")
            self.notifier.notify(booking["user_id"], f"Returned: {booking['resource_name']}",
                                 f"Thank you - {booking['resource_name']} (loan #{booking_id}) "
                                 f"has been returned and the loan is closed.{late}",
                                 self.core.manage_link(booking), kind="device_returned",
                                 booking_id=booking_id)

    def _notify_blocked_booking(self, loan, now):
        """A late device and the next booking of that unit: tell every admin once
        (they decide - nothing is cancelled automatically)."""
        upcoming = self.bookings.upcoming_on_resource(loan["resource_id"], _local_text(now),
                                                      loan["booking_id"])
        if not upcoming:
            return 0
        nxt = upcoming[0]
        return self.notifier.notify_admins(
            f"Overdue {loan['resource_name']} affects booking #{nxt['booking_id']}",
            f"{loan['resource_name']} (loan #{loan['booking_id']}) was due back "
            f"{datetime.fromisoformat(loan['expected_return_at']):%A %d %B %H:%M} and is "
            f"still out. The next booking of it is #{nxt['booking_id']} "
            f"({short_slot(nxt)}). Move it to another free unit from Admin > Loans, or "
            "contact the person.", "/admin/loans", kind="overdue_conflict",
            dedup_key=f"overdue_conflict:{loan['booking_id']}:{nxt['booking_id']}",
            booking_id=nxt["booking_id"], optional=False)

    def hold_device(self, booking_id, days, reason, actor_id):
        """Admin: keep an uncollected device for its booker for `days` more days
        from now; the automatic release waits until the hold ends. A hold blocks
        the device like a booking, so it can't run into someone else's.

        The rule doesn't depend on when the 48 h job ran: a booking released in
        the last RESTORE_DAYS days is restored by the hold (its no-show voided),
        as long as nobody has booked the unit since."""
        days = parse_int(days, "Days to hold", 1, 30)
        reason = _required_reason(reason, "the hold")
        with transaction(self.conn), db_errors_as_booking_errors():
            booking = self.core.get_or_fail(booking_id)
            now = self.clock().replace(second=0, microsecond=0)
            restore = booking["status_id"] == Status.RELEASED and booking["released_at"] and \
                datetime.fromisoformat(booking["released_at"]) >= now - timedelta(
                    days=RESTORE_DAYS)
            if booking["booking_type"] not in DEVICE_TYPES or not (
                    restore or booking["status_id"] == Status.CONFIRMED):
                raise BookingError(
                    "Only a device booking that hasn't been collected (or was released in the "
                    f"last {RESTORE_DAYS} days) can be held.", codes.INVALID_STATUS_TRANSITION)
            until = now + timedelta(days=days)
            clash = self.bookings.overlapping(booking["resource_id"], booking["booking_date"],
                                              booking["start_time"], until.strftime("%H:%M"),
                                              booking_id, until.date().isoformat())
            if clash:
                raise BookingError(f"{booking['resource_name']} is booked by someone else from "
                                   f"{short_slot(clash[0])}, so it can't be held that long"
                                   + (". Make a new booking instead." if restore else "."),
                                   codes.BOOKING_CONFLICT)
            if restore:
                booking = self.core.transition(
                    booking, Status.CONFIRMED, actor_id, f"restored by a hold ({reason})",
                    admin=True, fields={"released_at": None, "release_reason": None})
            self.bookings.update(booking_id, hold_until=_local_text(until))
            self.events.add(booking_id, actor_id, "held",
                            f"held until {until:%a %d %b %H:%M} ({reason})",
                            until=_local_text(until), days=days, reason=reason)
            self.notifier.notify(booking["user_id"], f"We're keeping {booking['resource_name']} "
                                 "for you", f"{booking['resource_name']} (booking "
                                 f"#{booking_id}) will be kept for you to collect until "
                                 f"{until:%A %d %B %H:%M}.", self.core.manage_link(booking),
                                 kind="device_held", booking_id=booking_id)

    def free_units_for(self, booking):
        """Other units of the same device type that pass every booking rule for
        this booking's whole period (the same check a new booking gets)."""
        units = []
        for unit in self.core.resources.list(type_id=booking["type_id"], active_only=True):
            if unit["resource_id"] == booking["resource_id"]:
                continue
            request = self.core.request_for(booking)
            request.resource_id = unit["resource_id"]
            if not self.core.check(booking["user_id"], request, enforce_policy=False,
                                   exclude_id=booking["booking_id"]):
                units.append(unit)
        return units

    def move_to_unit(self, booking_id, resource_id, actor_id):
        """A late return holds up this booking: move it to another free unit of
        the same type (an admin reschedule: re-checked, audited, the person told)."""
        booking = self.core.get_or_fail(booking_id)
        unit = self.core.resources.get(resource_id)
        if booking["booking_type"] not in DEVICE_TYPES or unit is None \
                or unit["type_id"] != booking["type_id"]:
            raise BookingError("Choose another unit of the same device type.",
                               codes.VALIDATION_FAILED)
        request = self.core.request_for(booking)
        request.resource_id = resource_id
        self.core.reschedule(booking_id, request, enforce_policy=False, actor_id=actor_id,
                             is_admin=True)

    def release_device(self, booking_id, actor_id, reason, counts_as_no_show=False):
        """Admin: free a device booking that hasn't been collected - for an
        operational reason (no penalty) or as a no-show (counts towards the
        no-show rule). A device that is out can only be returned."""
        reason = _required_reason(reason, "the release")
        with transaction(self.conn):
            booking = self.core.get_or_fail(booking_id)
            if booking["booking_type"] not in DEVICE_TYPES \
                    or booking["status_id"] != Status.CONFIRMED:
                raise BookingError("Only a confirmed device booking that hasn't been collected "
                                   "can be released" + (" - record the return instead."
                                                        if booking["status_id"] ==
                                                        Status.CHECKED_OUT else "."),
                                   codes.INVALID_STATUS_TRANSITION)
            if counts_as_no_show and _starts_at(booking) > self.clock():
                raise BookingError("This booking hasn't started, so it can't be a no-show. "
                                   "Release it for an operational reason, or cancel it.",
                                   codes.INVALID_STATUS_TRANSITION)
            self._release(booking, actor_id, reason, counts_as_no_show)

    def _release(self, booking, actor_id, reason, no_show):
        self.core.transition(booking, Status.RELEASED, actor_id, reason, admin=True,
                         penalty=no_show,
                         fields={"released_at": _local_text(self.clock()),
                                 "release_reason": reason, "hold_until": None})
        body = (f"Your booking #{booking['booking_id']} for {booking['resource_name']} "
                f"({short_slot(booking)}) was released: {reason}.")
        if no_show:
            body += " It was recorded as a no-show because the device wasn't collected."
        self.notifier.notify(booking["user_id"], f"Booking released: {booking['resource_name']}",
                             body, "/book", kind="device_released",
                             dedup_key=f"released:{booking['booking_id']}",
                             booking_id=booking["booking_id"])

    def collection_checks(self):
        """Housekeeping for devices not collected: one reminder
        `collection_reminder_hours` (24) after the start; released as a no-show
        after `collection_release_hours` (48), or when an admin's hold ends if
        later. Real elapsed hours, so a clock change doesn't move them."""
        now = self.clock()
        remind = self.settings.get_int("collection_reminder_hours", 24)
        release = self.settings.get_int("collection_release_hours", 48)
        rows = self.bookings.uncollected_devices(iso(now.date()))
        done = {"collection_reminders": 0, "devices_released": 0,
                "collection_evaluated": len(rows)}
        for b in rows:
            starts = _starts_at(b)
            release_at = shift(starts, hours=release)
            held = b["hold_until"] and datetime.fromisoformat(b["hold_until"]) > release_at
            if held:
                release_at = datetime.fromisoformat(b["hold_until"])
            if now >= release_at:
                self._release(b, None, "not collected by the end of the hold" if held
                              else f"not collected within {release} hours", True)
                done["devices_released"] += 1
            elif now >= shift(starts, hours=remind) and self.notifier.notify(
                    b["user_id"], f"You haven't collected {b['resource_name']}",
                    self._collection_message(b, now, release_at), self.core.manage_link(b),
                    kind="collection_reminder", dedup_key=f"collect:{b['booking_id']}",
                    booking_id=b["booking_id"]):
                done["collection_reminders"] += 1
        return done

    def _collection_message(self, b, now, release_at):
        """The Day-1 reminder says what is still possible: collecting (until the
        loan ends, or an admin's hold), or only telling the team why."""
        closes = _ends_at(b)
        if b["hold_until"]:
            closes = max(closes, datetime.fromisoformat(b["hold_until"]))
        text = f"{b['resource_name']} (booking #{b['booking_id']}, {short_slot(b)}) "
        if now < closes:
            text += f"is waiting for you at the desk until {closes:%A %d %B %H:%M}."
        else:
            text += "wasn't collected while it was booked for you."
        return text + (f" Unless it is collected or you contact the Learning Resources team "
                       f"by {release_at:%A %d %B %H:%M}, the booking is released and counted "
                       "as a no-show.")

    def return_checks(self):
        """Housekeeping for devices that are out: one reminder on the calendar day
        before the due date, then one overdue reminder each day after it until
        the device comes back. Lateness itself is recorded, not penalised."""
        now = self.clock()
        today = now.date()
        rows = [b for b in self.bookings.checked_out() if b["expected_return_at"]]
        done = {"return_reminders": 0, "overdue_reminders": 0, "overdue_conflicts": 0,
                "loans_evaluated": len(rows)}
        for b in rows:          # (open-ended loans have no due date to remind about)
            due = datetime.fromisoformat(b["expected_return_at"])
            if now > due:
                done["overdue_conflicts"] += self._notify_blocked_booking(b, now)
            if today == due.date() - timedelta(days=1):
                kind, key = "return_reminder", f"return:{b['booking_id']}"
                subject = f"{b['resource_name']} is due back tomorrow"
                body = (f"Please return {b['resource_name']} (loan #{b['booking_id']}) by "
                        f"{due:%A %d %B %H:%M}.")
            elif today > due.date():
                kind, key = "overdue_reminder", f"overdue:{b['booking_id']}:{iso(today)}"
                subject = f"{b['resource_name']} is overdue"
                body = (f"{b['resource_name']} (loan #{b['booking_id']}) was due back "
                        f"{due:%A %d %B %H:%M}. Please return it to the desk as soon as you "
                        "can: someone else may have booked it.")
            else:
                continue
            if self.notifier.notify(b["user_id"], subject, body, self.core.manage_link(b),
                                    kind=kind, dedup_key=key, booking_id=b["booking_id"]):
                done[kind + "s"] += 1
        return done

    # ------------------------------------------------ computer requests
    def approve(self, booking_id, actor_id):
        """Approve a pending booking request, rechecking hard rules and restrictions."""
        with transaction(self.conn), db_errors_as_booking_errors():
            booking = self.core.get_or_fail(booking_id)
            refuse_own(booking["user_id"], actor_id, "request")
            if booking["status_id"] != Status.PENDING_APPROVAL:
                raise BookingError(f"This request is {booking['status']}, not pending.",
                                   codes.INVALID_STATUS_TRANSITION)
            now = self.clock()
            if _ends_at(booking) <= now:
                raise BookingError("This request's time has passed; decline it instead.",
                                   codes.INVALID_STATUS_TRANSITION)
            if booking["booking_type"] == "equipment_request" and _starts_at(booking) <= now:
                raise BookingError("This equipment request has started. Decline it instead.",
                                   codes.INVALID_STATUS_TRANSITION)
            late = (booking["booking_type"] == "computer_request"
                    and self.settings.get_bool("computer_request_auto_release")
                    and _starts_at(booking) <= now)
            if not late:
                problems = self.core.check(booking["user_id"], self.core.request_for(booking),
                                      enforce_policy=False, exclude_id=booking_id)
                if problems:
                    raise BookingError(problems)
                approved = self.core.transition(booking, Status.CONFIRMED, actor_id, "approved",
                                            admin=True)
                self.core.notify_confirmed(approved, kind="request_approved")
                return
            # auto-release is on and it started unanswered: release it (this commits)
            self._release_request(booking)
        raise BookingError("This request wasn't approved before it started, so the computer "
                           "was released.", codes.HOLD_EXPIRED)

    def reject(self, booking_id, actor_id, reason=""):
        """Decline a pending request, with the reason the person is told."""
        reason = _required_reason(reason, "declining the request")
        with transaction(self.conn):
            booking = self.core.get_or_fail(booking_id)
            refuse_own(booking["user_id"], actor_id, "request")
            if booking["status_id"] != Status.PENDING_APPROVAL:
                raise BookingError(f"This request is {booking['status']}, not pending.",
                                   codes.INVALID_STATUS_TRANSITION)
            self.core.transition(booking, Status.REJECTED, actor_id, reason, admin=True)
            self.notifier.notify(booking["user_id"], f"Request declined: {booking['resource_name']}",
                                 f"Your request #{booking_id} for {booking['resource_name']} "
                                 f"({short_slot(booking)}) was declined. Reason: {reason}.",
                                 "/book", kind="request_rejected", booking_id=booking_id)

    def release_expired_holds(self):
        """Housekeeping, only when `computer_request_auto_release` is on: requests
        nobody answered before they started are released (no penalty - the delay
        was ours). Off by default: a request waits for a decision."""
        if not self.settings.get_bool("computer_request_auto_release"):
            return 0
        released = 0
        for booking in self.bookings.unanswered_requests(_local_text(self.clock())):
            if booking["booking_type"] == "computer_request":   # others: expire_requests
                self._release_request(booking)
                released += 1
        return released

    def _release_request(self, booking):
        self.core.transition(booking, Status.RELEASED, None, "not approved in time", system=True,
                         fields={"released_at": _local_text(self.clock()),
                                 "release_reason": "not approved before it started"})
        self.notifier.notify(booking["user_id"], "Request not approved in time",
                             f"Your request #{booking['booking_id']} for "
                             f"{booking['resource_name']} ({short_slot(booking)}) wasn't "
                             "approved before it started, so the computer was released.",
                             "/book", kind="request_released",
                             dedup_key=f"released:{booking['booking_id']}",
                             booking_id=booking["booking_id"])

    # ------------------------------------------------ loan extensions
    def request_extension(self, booking_id, user_id, kind, reason, until=None,
                          end_condition=None):
        """The borrower asks to keep a device longer: until a later date and time,
        or open-ended (saying what will end the loan). The normal loan must exist
        first - confirmed or already collected - and not be over yet."""
        reason = (reason or "").strip()
        if not 10 <= len(reason) <= 1000:
            raise BookingError("Say why you need the device for longer (10 to 1000 "
                               "characters).", codes.VALIDATION_FAILED)
        if kind not in ("until", "open_ended"):
            raise BookingError("Choose a new return time or an open-ended loan.",
                               codes.VALIDATION_FAILED)
        with transaction(self.conn), db_errors_as_booking_errors():
            booking = self.core.get_or_fail(booking_id)
            if booking["user_id"] != user_id:
                raise BookingError("You can only extend your own loans.",
                                   codes.PERMISSION_DENIED)
            if booking["booking_type"] not in DEVICE_TYPES or booking["status_id"] not in (
                    Status.CONFIRMED, Status.CHECKED_OUT):
                raise BookingError("Only a confirmed or collected device loan can be "
                                   "extended.", codes.INVALID_STATUS_TRANSITION)
            if booking["open_ended"]:
                raise BookingError("This loan is already open-ended.",
                                   codes.INVALID_STATUS_TRANSITION)
            due = datetime.fromisoformat(booking["expected_return_at"])
            if self.extensions.pending_for(booking_id):
                raise BookingError("You already have an extension request waiting for this "
                                   "loan.", codes.INVALID_STATUS_TRANSITION)
            requested = None
            if kind == "until":
                try:
                    requested = datetime.fromisoformat(until or "").replace(second=0,
                                                                            microsecond=0)
                except ValueError:
                    raise BookingError("Give the new return date and time.",
                                       codes.VALIDATION_FAILED) from None
                if requested <= due:
                    raise BookingError(f"The new return time must be after the current one "
                                       f"({due:%a %d %b %H:%M}).", codes.INVALID_TIME_RANGE)
                if requested > due + timedelta(days=366):
                    raise BookingError("For more than a year, ask for an open-ended loan.",
                                       codes.INVALID_TIME_RANGE)
                problems = self.core.device_moment_problems(
                    self.core.resources.get(booking["resource_id"]), requested.date(),
                    f"{requested:%H:%M}", "returned")
                if problems:
                    raise BookingError(problems)
                end_condition = None
            else:
                end_condition = (end_condition or "").strip()
                if not 5 <= len(end_condition) <= 500:
                    raise BookingError("Say what will end the loan (for example: when my "
                                       "project is handed in).", codes.VALIDATION_FAILED)
            self._refuse_second_device(booking, requested)
            extension_id = self.extensions.add(
                booking_id, user_id, kind, _local_text(requested) if requested else None,
                end_condition, reason, booking["expected_return_at"])
            self.events.add(booking_id, user_id, "extension_requested",
                            "open-ended" if kind == "open_ended"
                            else f"until {requested:%a %d %b %H:%M}", extension=extension_id)
            self.notifier.notify(user_id, f"Extension requested: {booking['resource_name']}",
                                 f"We've received your request to keep "
                                 f"{booking['resource_name']} (loan #{booking_id}) "
                                 + ("with no fixed return date" if kind == "open_ended"
                                    else f"until {requested:%A %d %B %H:%M}")
                                 + ". Keep to the current return time "
                                 f"({due:%A %d %B %H:%M}) unless it is approved.",
                                 self.core.manage_link(booking), kind="extension_requested",
                                 booking_id=booking_id)
            self.notifier.notify_admins(
                f"Extension request: {booking['resource_name']}",
                f"{booking['full_name']} asked to keep {booking['resource_name']} (loan "
                f"#{booking_id}) " + ("with no fixed return date" if kind == "open_ended"
                                       else f"until {requested:%A %d %B %H:%M}")
                + f". Why: {reason}", "/admin/requests", kind="admin_request",
                booking_id=booking_id, exclude_user=user_id)
        return extension_id

    def _refuse_second_device(self, booking, until, deciding=False):
        """Students have one device at a time (firm), so a loan can't be extended
        into another device booking of theirs - checked when they ask and again
        when an admin approves (staff: an admin weighs it up)."""
        if booking["user_role"] == "staff":
            return
        end_at = _local_text(until) if until else f"{OPEN_END_DATE}T23:59"
        clash = self.bookings.devices_held(booking["user_id"], booking["expected_return_at"],
                                           end_at, _local_text(self.clock()),
                                           booking["booking_id"])
        if clash:
            other = (f"{clash[0]['resource_name']} booked from {short_slot(clash[0])} "
                     f"(#{clash[0]['booking_id']})")
            raise BookingError(
                f"{booking['full_name']} now has {other}, and students have one device at a "
                "time. Decline this, or have them cancel or move that booking first."
                if deciding else f"You have {other}, and students have one device at a "
                "time. Cancel or move that booking first.", codes.POLICY_LIMIT)

    def decide_extension(self, extension_id, actor_id, approve, notes=""):
        """Admin: approve (the loan's return time moves, or it becomes open-ended)
        or decline (with a reason the person is told). Approving checks the unit
        isn't booked by someone else in the extra time."""
        notes = (notes or "").strip()
        if not approve and not notes:
            raise BookingError("Say why the extension is declined.", codes.VALIDATION_FAILED)
        with transaction(self.conn), db_errors_as_booking_errors():
            ext = self.extensions.get(extension_id)
            if ext is None or ext["status"] != "pending":
                raise BookingError("That request isn't waiting for a decision.",
                                   codes.INVALID_STATUS_TRANSITION)
            booking = self.core.get_or_fail(ext["booking_id"])
            refuse_own(booking["user_id"], actor_id, "extension request")
            if approve:
                if booking["status_id"] not in (Status.CONFIRMED, Status.CHECKED_OUT):
                    raise BookingError(f"The loan is {booking['status']}, so it can't be "
                                       "extended.", codes.INVALID_STATUS_TRANSITION)
                # a student may have booked another device since asking: never two at once
                self._refuse_second_device(booking, datetime.fromisoformat(
                    ext["requested_until"]) if ext["kind"] == "until" else None, deciding=True)
                if ext["kind"] == "until":
                    end_date, end_time = ext["requested_until"].split("T")
                    problems = self.core.device_moment_problems(
                        self.core.resources.get(booking["resource_id"]),
                        datetime.fromisoformat(ext["requested_until"]).date(), end_time,
                        "returned")
                    if problems:     # availability changed since it was asked for
                        raise BookingError([*problems, ("Decline it, saying when it can be "
                                                        "returned instead.")])
                else:
                    end_date, end_time = OPEN_END_DATE, "23:59"
                clash = self.bookings.overlapping(booking["resource_id"], booking["end_date"],
                                                  booking["end_time"], end_time,
                                                  booking["booking_id"], end_date)
                if clash:
                    raise BookingError(f"{booking['resource_name']} is booked by someone else "
                                       f"from {short_slot(clash[0])} (#{clash[0]['booking_id']}). "
                                       "Move that booking to another unit first.",
                                       codes.BOOKING_CONFLICT)
                self.bookings.update(booking["booking_id"], end_date=end_date,
                                     end_time=end_time,
                                     sequence=(booking["sequence"] or 0) + 1)
            self.extensions.decide(extension_id, "approved" if approve else "rejected",
                                   actor_id, notes or None, utc_stamp(self.clock()))
            self.events.add(booking["booking_id"], actor_id,
                            "extension_approved" if approve else "extension_declined",
                            notes or "", extension=extension_id)
            if approve:
                body = (f"Your loan of {booking['resource_name']} (#{booking['booking_id']}) "
                        + ("is now open-ended: return it when "
                           f"{ext['end_condition'].rstrip('.')}." if ext["kind"] == "open_ended"
                           else "is extended: return it by "
                           f"{datetime.fromisoformat(ext['requested_until']):%A %d %B %H:%M}.")
                        + (f" Note: {notes}" if notes else ""))
            else:
                body = (f"Your request to keep {booking['resource_name']} "
                        f"(#{booking['booking_id']}) longer was declined: {notes}. Please return "
                        "it by "
                        f"{datetime.fromisoformat(booking['expected_return_at']):%A %d %B %H:%M}.")
            self.notifier.notify(booking["user_id"],
                                 f"Extension {'approved' if approve else 'declined'}: "
                                 f"{booking['resource_name']}", body,
                                 self.core.manage_link(booking),
                                 kind="extension_approved" if approve else "extension_declined",
                                 booking_id=booking["booking_id"])
