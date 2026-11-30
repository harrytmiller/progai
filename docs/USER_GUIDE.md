# User guide

## Students and guests

**Book a space.** Open *Book a space*. Choose a date, start time, length, number of people
and (optionally) a type or step-free access, then *Find free spaces*. Pick a space, give a
reason and *Confirm booking*.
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

## Staff

*Staff* in the menu opens your department's area:
- **Today's bookings** for resources your department owns (pick another date at the top).
  Once a booking has started, mark *Attended* or *No-show*.
- **Recurring booking**: book a shared or departmental space every week or fortnight
  (e.g. a weekly clinic). Dates that clash or are closed are skipped and listed.
- **Analytics** for your department's resources, with CSV downloads.

Staff bookings follow staff limits (90 days ahead, 8 hours, 30 upcoming by default).

## Admins (Learning Resources team)

- **Bookings:** search and filter, create for anyone (fair-use limits don't apply, the
  hard rules do), edit (slot, details and status are saved together or not at all), cancel
  with a reason (the person is notified), delete (recorded in the activity log), export CSV.
  Each booking shows its full history.
- **Resources:** add, edit, deactivate; set a resource's own weekly opening hours.
- **Availability:** campus opening hours; closures for a whole day or part of a day, for
  the campus or one resource. Tick *Cancel bookings it affects* to cancel and notify
  everyone affected in one step.
- **Users:** search, filter by role, change role. Open a person for their **record**:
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
