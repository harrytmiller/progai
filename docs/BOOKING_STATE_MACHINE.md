# Booking state machine

Source of truth: the tables in `booking_system/services/common.py` (`_ROOM_FLOW`,
`_DEVICE_FLOW`, `CORRECTIONS`, `LOAN_STEPS`, `allowed_transitions`) and
`BookingService.transition` in `services/booking.py`. Every status change in the application
goes through `BookingService.transition`, inside the caller's `BEGIN IMMEDIATE` transaction. It
validates the move, writes it, records or voids the no-show penalty, writes the audit entry
and queues notifications. Anything not listed below is refused with
`INVALID_STATUS_TRANSITION`.

## Statuses

| id | code | name | blocks the resource? |
|---|---|---|---|
| 1 | confirmed | Confirmed | yes |
| 2 | cancelled | Cancelled | no |
| 3 | completed | Completed | yes (history) |
| 4 | no_show | No-show | yes (history) |
| 5 | pending_approval | Pending approval (computers, specialist equipment, requests beyond an allowance) | yes: a request reserves its slot |
| 6 | checked_out | Checked out (device) | yes |
| 7 | returned | Returned (the device's "completed") | yes (history) |
| 8 | released | Released (device not collected, or released by an admin) | no |
| 9 | rejected | Rejected (a request declined, or not decided before it started) | no |

`Status.NON_BLOCKING = (2, 8, 9)`. The database overlap triggers use the same list.

## Rooms, labs, classrooms, in-place equipment (`standard`, `staff_private`, `staff_event`, `equipment_request`)

```
pending_approval ──► confirmed   (an admin approves an equipment or extra study-room request)
        │      ├───► rejected   (declined by an admin or undecided at the start)
        │      └───► cancelled   (the requester withdraws it)
confirmed ──► completed      (checked in and ended; or check-in switched off)
    │   └───► no_show        (no check-in by start + grace; or marked absent)
    └───────► cancelled      (user before start; admin until it ends; closure)

admin corrections:  no_show ⇄ completed   (voids / re-counts the penalty)
```

A room booking may run past midnight (for example 22:00-02:00) only where the resource is
open continuously across it: 24:00 on the first day and 00:00 on the next. It ends the next
day at or before its start time, so it is never longer than 24 hours (schema v6 CHECK).
Conflicts, availability and person-level clashes are checked on both days.
When a requester moves a confirmed equipment booking, the new slot returns to pending approval.

## Devices (`device_loan`, `computer_request`)

```
pending_approval ──► confirmed   (admin approves; every hard rule is checked again)
        │      ├───► rejected    (admin declines, with a reason; or a staff member's
        │      │                  request for a 4th device undecided at its start)
        │      ├───► cancelled   (the requester withdraws)
        │      └───► released    (computers only, if computer_request_auto_release is on
        │                          and the start passed unanswered; no penalty)
confirmed ──► checked_out ──► returned   (days late = whole days after due, derived)
    │   ├───► released   (not collected 48 h after the start, or when a hold ends:
    │   │                  one no-show; or an admin release: operational or no-show)
    └───────► cancelled

released ──► confirmed   (only by an admin's hold, within 7 days of the release and only
                          if nobody has booked the unit since; the no-show is voided)
```

**Loan length and extensions (v7).** A loan is collected at its start and returned by its
end, at most `max_loan_days` (7) days later. Longer is an extension request on the loan
(`loan_extensions`), confirmed or checked out: a new return time, or open-ended with what
will end it. An approved request moves the loan's end (open-ended: 9999-12-31, so the unit
stays blocked and no overdue reminders go out); returning an open-ended loan sets its end
to the return time, which frees the unit. Approval is refused if someone else has booked
the unit in the extra time.

**No-show rule (v7).** A new no-show on one day only sends a warning email. When the
person's counted no-shows fall on two different days, booking is suspended for
`no_show_ban_days` (14) on their university record, their upcoming bookings and event
places are cancelled (`cancel_source` system), and they can appeal. The suspension ends by
itself (the scheduled checks lift it and forgive the no-shows behind it), or when an appeal
is approved.

**Why a hold can undo a release.** The 48 h release runs whenever the scheduled checks run.
Without this rule, a hold asked for one minute after the deadline was accepted or refused
depending on whether the job had run yet. Now the answer is the same either way. A status
edit can't do it (`set_status` refuses `released → confirmed`); only the hold, which checks
for clashes and records why.

A device is never `no_show` or `completed`. A checked-out device is never released or
cancelled, only returned. Returning twice changes nothing. Old v4 rows keep whatever state
they had (for example a device `no_show`); they are terminal.

## Rules around the transitions

* **History is protected** (`_refuse_history`, called from `_cancel`, `reschedule` and the
  slot/details part of `admin_update`). A booking that has ended can't be moved, cancelled
  or edited. It can still be given its outcome (completed, no-show) or its correction.
  A booking that has started can't be deleted.
* **A cancellation is final.** The slot may have gone to someone else. To use it again,
  book again.
* **Penalties** (`no_show_events`, UNIQUE per source). A no-show, an absent event place or a
  device released as uncollected adds exactly one. A correction voids it, and marking the
  place absent again un-voids it. Only a new penalty can restrict
  (`apply_no_show_rule(..., may_restrict=True)`); corrections, forgiveness and erasure can
  only lift an automatic (`three_strike`) restriction, never an admin's.
* **Closures and hours changes** cancel with `cancel_source = 'closure'` and the reason
  "Resource Closed / Hours Changed (…)". They never add a penalty.
* **Rescheduling** bumps `sequence`, so calendar files update the same entry. Moving a staff
  event releases its places, and attendees are told to sign up again.
* **`cancel_source`** records who cancelled: `user`, `admin`, `closure` or `system`. NULL
  means a row from before v5.
