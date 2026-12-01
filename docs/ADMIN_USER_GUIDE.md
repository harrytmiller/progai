# Admin user guide (Learning Resources team)

Open **Admin** in the top bar. Every admin page checks your access on the server. Every
change is written to the **Audit log**.

## Who is an admin
Admins are members of staff. You get the admin pages when your university email is listed
in `ADMIN_EMAILS` on the server (the `.env` file) and your account is linked to your staff
record - so you keep everything staff have, and book as staff. Nothing on these pages can
make someone an admin or stop them being one: the server's administrator edits the list and
restarts the app (`flask --app run admins` shows where each listed address stands).

**Your own things go to another admin.** You can't approve or decline your own requests or
loan extensions, decide your own appeal, edit, hold or release your own bookings, record
whether you came, or suspend, restrict, forgive or excuse yourself. The page says *another
admin needs to do this*. Use your own pages (**My bookings**, **Account**) like any member
of staff; this is why the list should have at least two people on it.

## Overview
What needs you now: computer requests waiting, devices not collected, devices out (and
overdue), appeals to decide, today's bookings, restricted records and upcoming closures.
Each number links to the page where you deal with it.

Two warnings appear at the top when something behind the scenes has stopped:

* **Scheduled checks are late**: no run has finished for 15 minutes. Reminders, the 48 h
  release and no-shows wait until one does. Check the cron job, or press *Run them now*.
* **Email is delayed**: emails are waiting more than 5 minutes, being retried, or failed in
  the last day. People waiting for a code are told on the code page that it may be slow.
  Open the Outbox.

To book for yourself, use **Book a space** like any member of staff (staff limits apply).
To book for someone else, use **Bookings › New booking** with their university ID.

## Bookings
* **Search** by name, email, student number or staff ID, or `#reference`.
* **Filter** by category (Labs and Classrooms, Study Rooms, Physical Devices), lab or device
  type, resource, status, booker role, mode (a booking type, or "made as a guest"),
  department and dates. Sort by date or by when the booking was made. **Reset filters**
  clears them all. **Export CSV** exports what you filtered.
* **New booking** books for someone, using their university ID. The fair-use limits are
  skipped, but the role rules, restrictions, clashes and availability still apply, and so
  does the students' **one device at a time** (firm: no request, no exception; raise
  *Students: devices at a time* in Settings if the policy changes). Staff can be given more
  than 3 devices here.
  It refuses your own university ID: book for yourself from **Book a space**.
* **Edit**: change the slot, details or status. A booking that has finished can only be
  given its outcome (Completed / No-show) or corrected. A cancellation is final. A booking
  that has started can't be deleted.
* **Device bookings** have a *Device* panel:
  * **Hold device**: keep an uncollected device for 1-30 days from now, with a reason. The
    automatic 48-hour release waits until the hold ends. A hold that would run into
    someone else's booking is refused. A device collected during a hold is due back when
    the hold ends.
  * **Release device**: free it now, with a reason. Tick "didn't collect it" to count it
    as a no-show (only once the booking has started). Leave it unticked for an
    operational release, which carries no penalty.

## Requests & appeals
Everything waiting for a decision, in one place (the tab shows how many):
* **Extra study-room appointments**: a student over their allowance (2 hours a day, 7 a
  week) asks for more and says why. The row shows how much they already have that day and
  week. The room is held while you decide. Approve, or decline with a reason.
* **More devices for staff**: staff can have 3 devices at a time (students 1, with no
  requests); this is a request for one more, with the reason and the devices they already
  have then. The unit is held while you decide.
* **Computer requests**: as on Loans (a note shows when it is also over the device limit).
* **Device loan extensions**: a borrower asks to keep a device until a new time (on one of
  its collection days, 09:00-16:00), or open-ended (saying what will end the loan).
  Approving moves the loan's return time; it is refused if someone else has booked that unit
  in the extra time (move their booking to another unit from Loans first). Declining needs
  a note.
* **Appeals**: no-shows, a restriction or a suspension, as on the Appeals page (still
  linked from here, with decided ones).

Every decision emails the person and is in the audit log. Admins are emailed when something
new arrives here (Settings › *Email admins when a request...*; an admin's own requests go to
the other admins). Requests nobody decided are declined when they start (computer requests
wait, unless auto-release is on).

## Computer requests and loans
* **Requests waiting**: approve, or decline with a reason (the person is told). Approval
  checks everything again: restrictions, closures, clashes. A request whose time has passed
  can only be declined. Requests stay pending until you decide, unless
  *Release computer requests still unanswered when they start* is switched on in Settings.
* **Collections today**: check the device out when it is handed over.
* **Not collected yet**: started device bookings, with a link to hold or release each one.
* **Out on loan**: mark returned. Days late are recorded (whole 24-hour periods). When a
  late device holds up the next booking of that unit, every admin is emailed once and the
  row is marked **At risk**. If another unit of the same type is free for the whole
  booking, choose it and press **Move to this unit**: the booking is checked again like a
  new one, the person is told, and the change is audited. Nothing is cancelled
  automatically; if no unit is free, contact the person.
* **Hold** (from *Not collected yet*): keep the device for the person for 1-30 more days.
  A hold also works on a booking that was **released in the last 7 days**, as long as
  nobody has booked the unit since: the booking is restored and its no-show is voided.

## Student records and Staff records
Everyone on the university record, including people who have never registered. The table
shows registration status, total, completed and upcoming bookings, no-shows and
restriction. Search by name, email or ID; filter by course or department, account and
restriction. Open a record to see its bookings (account and guest), event places, no-show
history (with corrections and forgiveness), restriction and appeals. From there you can
**Restrict booking** (a reason is required and the person is told), **Lift restriction**
or **Forgive no-shows**.

**Move to another university record** (on an account's page): for someone whose record
changed, for example a student who became a member of staff. Enter the new record's staff
ID or student number. The account keeps its bookings and history and from then on signs in
with the new record's email; no-shows count on the new record. It is refused if that
record already belongs to another account or its email is already in use.

## Appeals
The tabs are Pending, Approved, Rejected and All. Each appeal shows the person, their
current no-show count, earlier appeals and the reason.
* **Approve**: every counted no-show stops counting (the history is kept) and any
  restriction or account suspension is lifted.
* **Reject**: a note to the person is required. Nothing else changes.

Only one admin can decide an appeal.

## Manage resources
Three tables: Labs and Classrooms, Study Rooms and Physical Devices. Add or edit a name,
type, description, specifications (one "Name: value" per line), capacity, unit number
(devices: unique within the type), opening hours and active state.
* A resource **in use** can't be changed: a booking in progress (start ≤ now ≤ end) or a
  device out on loan.
* A change that would break upcoming bookings first shows an **impact page**, with the
  number of bookings, dates, resources, staff events and their attendees. This applies to
  deactivating, reducing capacity, changing the type, a closure, or shorter hours. Only
  **Confirm** cancels them, with the reason "Resource Closed / Hours Changed". Event places
  go with their events, everyone is told, and nobody gets a no-show. The impact is worked
  out again when you confirm, and if anything fails, nothing changes.
* A resource with booking history can't be deleted: make it inactive instead.

**Availability slots** (labs, classrooms and study rooms). These are the only times a room
can be booked, and they must be **between 08:00 and 20:00**. On a resource's page, choose
days and set them to slots from a start to an end in a slot length (with an optional gap),
add one slot, or clear the chosen days; remove a single slot with its ×. People then book
one slot or back-to-back slots. **A room with no slots can't be booked.** Closures still
apply. A change that would break upcoming bookings shows the impact page first, like any
availability change.

**Devices**: tick the **collection days** on the device's page; people collect and return it
at any time **between 09:00 and 16:00** on those days. A new device has none, so it can't be
booked until you tick some; *Give every ... unit these days* sets all units of that kind at
once. Removing a day that upcoming loans use shows them first, then cancels them (with the
people told) when you confirm. The Resources list shows each device's days. Closures still
apply.

## Availability
Nothing is available until you set it. Here: the campus opening hours (they start closed in
a new database), which apply to specialist equipment and support sessions (each can also
have its own hours on its page), and closures for a whole day or part of one, for one
resource or the whole campus - closures apply to rooms and devices too. Changes go through
the same impact preview and confirmation.

## Analytics
Key figures for the period you choose, plus live figures. Charts: most booked resources;
when bookings start (demand); busiest times (occupancy); utilisation; outcomes. The table
*Cancellations and no-shows by category* uses resolved bookings only and separates user,
admin and closure cancellations, no-shows and uncollected device releases. *Underused
resources* covers the last 30 days. Every chart has a table view and a CSV export.
Definitions are on the page.

## Scheduled checks
**Run Scheduled Checks Now** runs the same checks as the timer. It never sends anything
twice, and a second run while one is going is skipped. The page shows the last run: checks
executed, bookings evaluated, reminders queued, devices released, appointments completed,
no-shows, restrictions applied and errors. Recent runs are listed below.

## Settings, Accounts, Audit log, Outbox
* **Settings**: limits, check-in window, the study-room allowance (minutes a day and a
  week, longest booking), how long a suspension lasts after no-shows on two different days
  (0 = never suspend), loan length, devices at a time (students, staff), collection
  reminder and release hours, auto-release of requests, emails to admins about new
  requests, retention.
* **Accounts**: suspend (the person is emailed and can appeal), change an older (unlinked) account between student and staff,
  two-step sign-in, delete or anonymise. *Role: admin* in the search lists the accounts
  `ADMIN_EMAILS` makes admins; their record shows "admin (listed in ADMIN_EMAILS)". The last
  admin account can't be deleted.
* **Audit log**: who did what, and when.
* **Outbox**: every email, with its type and status (Queued, Sending, Sent, Will retry,
  Failed). After a mail outage, **Retry failed emails** gives the last 24 hours' failures
  a fresh set of attempts. Code emails older than 24 hours are never sent (the person has
  asked for another by then); a code that goes out late stays valid for its full lifetime
  from the moment it is sent.
* **Bookings › Export CSV** exports what the filters match, up to 50,000 rows per file.
  For more, narrow the dates and export in parts.
