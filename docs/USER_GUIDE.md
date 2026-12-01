# User guide

## What's new (round 5)
* **Devices** are collected and returned between 09:00 and 16:00 on each device's
  **collection days** (the booking page lists them; in the demo, Monday to Friday).
* **Devices at a time**: students can have **one** device at a time (a device that is out and
  overdue counts until it is back). Staff can have **three**; for a fourth, the booking page
  offers to send a request, and an administrator decides. *At a time* means loans whose
  dates overlap: one loan next week and another the week after is fine. Students can't ask
  for a second device (nor can staff at the desk give one), and devices can't be booked as
  recurring bookings.
* **Guests** can ask to keep a device longer, and appeal no-shows or a suspension, from the
  link in their booking email.
* **Emails** now also confirm when you collect and return a device, when your account is
  ready, and any change to your password or two-step sign-in; if sign-in is paused after
  failed attempts, you're told. Running the app locally without email set up? Codes and
  emails appear in the server window and on Admin › Outbox.

## What's new (round 4)
* **When things can be booked** is set by the Learning Resources team: study rooms, labs and
  classrooms in their slots, between 08:00 and 20:00. **Devices** are collected and returned
  between 09:00 and 16:00 (round 5: on their collection days).
* **Guests** follow exactly the same rules as accounts, and can ask for an extra study-room
  appointment too: if a booking would go over the allowance, the code page offers to send
  it as a request. Register later and every guest booking is in your account.
* **Admins** see a quiet *Admin* button next to the others at the top of the page.

## What's new (round 3)
* **Forgotten your password?** On the login page, ask for a code by email, then choose a
  new password. It works in the same browser that asked, and signs out your other devices.
* **Admins are staff.** The Learning Resources team's admins are members of staff listed
  by the server's administrator; they book as staff, and another admin handles anything
  about their own bookings.

## What's new (round 2)
* **Booking**: guests first say whether they are a student or a member of staff; everyone
  then sees only what they can book. Labs, classrooms and study rooms are booked in set
  slots. **Devices**: choose the kind, then a numbered unit (its specs are shown), and the
  day and time you'll collect it and bring it back (up to 7 days later).
* **Study rooms** (students): 1 or 2 hours a booking, up to 2 hours a day (back to back is
  fine) and 7 hours a week. Need more? The booking page offers to send a request.
* **Keep a device longer**: on your account, "Keep it longer" asks for a new return time or
  an open-ended loan.
* **Staff**: "Host an event" on a private lab or classroom booking opens it to students.
* **No-shows**: a warning email for the first (or several on one day); no-shows on two
  different days suspend booking for 14 days and cancel your upcoming bookings. You can
  appeal from your account.

## Students and guests

**Book a space.** Open *Book a space*. Choose a date, start time, length, number of people
and (optionally) a type or step-free access, then *Find free spaces*. Pick a space, give a
reason and *Confirm booking*.
A room open round the clock (the Library 24-hour Study Room) can be booked past midnight,
for example 23:00 for 2 hours (ending 01:00): the results heading shows "(next day, ...)".
- **Logged in:** the booking is made straight away and appears under *Your upcoming bookings*.
- **Without an account:** enter your details. We email a 6-digit code to your university
  address; enter it to confirm. The confirmation email contains your private link for
  checking in, changing or cancelling. Keep it.

**Nothing free?** You'll see other start times that day. Logged-in users can *Join the
waiting list*: if the space frees up and you're still eligible, it's booked for you
automatically and you're notified.

**Check in.** From 15 minutes before to 15 minutes after the start, press *Check in* on
*My account* (or on your guest link). If you don't, the booking becomes a **no-show**.

**No-shows.** *My account* shows how many recent no-shows count against you, e.g. "1 of 3
missed bookings in the last 30 days". At 3, new bookings are paused until the oldest one is
30 days old. Cancel bookings you don't need: cancelling is never penalised. If you had a
good reason (illness, an accessibility need), contact the Learning Resources team; they
can forgive no-shows or exempt you.

**Change or cancel.** *My account → Reschedule* offers only times that pass every rule.
*Cancel* frees the space immediately (and may give it to someone on the waiting list).
Bookings can't be changed once they've started.

**Limits for students:** up to 14 days ahead, 3 hours per booking, 5 upcoming bookings at
once, on 30-minute boundaries.

**Notifications.** Confirmations, reminders (24 hours before), changes made by staff,
waiting-list bookings and no-show warnings appear under *Notifications* and by email.

**Your account.** Update your name, department and course; change your password (this
signs out your other devices); turn on **two-step sign-in** with an authenticator app;
or delete your account (personal details are erased; anonymous booking history is kept
for statistics).

**Registering.** *Register*, then enter the code emailed to you. If you booked as a guest
before with the same email, those bookings move into your account.

**Forgotten your password.** *Log in › Forgotten your password?*, enter your university
email, then the 6-digit code from the email and a new password (in the same browser). The
page says the same whether or not the address has an account. Codes expire, and only a few
can be sent every 15 minutes.

## Staff

*Staff* in the menu opens your department's area:
- **Today's bookings** for resources your department owns (pick another date at the top).
  Once a booking has started, mark *Attended* or *No-show*.
- **Recurring booking**: book a shared or departmental space every week or fortnight
  (e.g. a weekly clinic). Dates that clash or are closed are skipped and listed.
- **Analytics** for your department's resources, with CSV downloads.

Staff bookings follow staff limits (90 days ahead, 8 hours, 30 upcoming by default).

## Admins (Learning Resources team)

Admins are members of staff whose email the server's administrator lists in
`ADMIN_EMAILS`. They keep everything above for staff, and book for themselves as staff.
Anything about their own bookings, requests, appeals or account is done by another admin.

- **Bookings:** search and filter, create for anyone else (fair-use limits don't apply, the
  hard rules do), edit (slot, details and status are saved together or not at all), cancel
  with a reason (the person is notified), delete (recorded in the activity log), export CSV
  (up to 50,000 rows per file).
  Each booking shows its full history.
- **Resources:** add, edit, deactivate; set a room's availability slots (between 08:00 and
  20:00; a room without slots can't be booked) or, for equipment and support sessions, its
  own weekly opening hours. Devices need nothing set (collected and returned 09:00-16:00).
- **Availability:** campus opening hours (for equipment and support sessions; a new system
  starts closed); closures for a whole day or part of a day, for the campus or one
  resource, which apply to everything. Tick *Cancel bookings it affects* to cancel and notify
  everyone affected in one step.
- **Users:** search, filter by role (including *admin*), switch an older unlinked account
  between student and staff. Open a person for their **record**:
  booking statistics, history, waiting list, no-show status (*Forgive past no-shows*,
  *Exempt*), *Suspend* until a date with a reason, edit details, and
  *Delete / anonymise*.
- **Analytics:** headline numbers, insights, utilisation, busiest times, weekly trend,
  no-show rates, breakdowns, booking lead time. Filter by period, department and type;
  every chart has a table view and a CSV download.
- **Settings:** registration, check-in, waiting list, admin two-step sign-in, and every
  limit and timing (student and staff limits, no-show rule, reminders, data retention,
  login lockout).
- **Activity:** every change to every booking, who made it and when.
- **Outbox:** every email the system has sent or queued (with the console backend, this
  is where codes appear during a demo).

## Housekeeping

The system runs its scheduled jobs (no-shows, completions, reminders, waiting-list expiry,
data retention, clean-up) by itself at most every 5 minutes while people use it. On a
server, schedule `flask --app run housekeeping` instead (e.g. every 5 minutes).

## New in Phase 1

- **Registering / booking as a guest:** choose student or staff, give your student number
  or staff ID and your university email exactly as on your record, then enter the code we
  email you. Your name comes from your record. If you booked as a guest before, those
  bookings appear in your account once you register.
- **Devices:** cameras and audio kits are collected from the desk at the start time and
  checked back in by the team. Laptops are requested and approved by the team before the
  start; an unanswered request is released when its time comes.
- **Events:** staff book a lab or classroom as an *event* with a number of places (choose
  "Event" on the booking page). Students take or give up a place on the Events page; staff
  see who is coming under Staff → Events.
- **Appeals:** if you have recorded no-shows or a restriction, appeal from My account. An
  admin decides under Admin → Appeals; approving forgives the no-shows and lifts a
  restriction.
- **Admins:** Admin → Loans (approve requests, check devices out and in, see overdue
  devices); restrict a person from their record page (applies to guest bookings too).
