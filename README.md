# Campus Atlas · Campus Learning Resource Booking System

A Python prototype that brings bookings for study rooms, labs and classrooms, specialist
equipment, loanable devices (laptops, cameras, audio kits), academic support sessions and
group-work spaces into one place: self-service booking with check-in, identities verified
against the university's records, device loans with collection and return, staff events
students can sign up to, clash detection that holds even under simultaneous requests,
no-show tracking with appeals, a waiting list, recurring bookings, staff and admin areas,
notifications and an analytics dashboard.

**Stack:** Python 3.11+, Flask, SQLite (standard `sqlite3` module, hand-written SQL),
`argon2-cffi` (password hashing), `tzdata` (time zones on Windows), `python-dotenv` (reads
the `.env` settings file), pytest.

**Phase 1** (identity, database, security and the central booking engine) is described in
**[docs/PHASE1_REPORT.md](docs/PHASE1_REPORT.md)**. **Phases 2-4** (booking workflows and the
device lifecycle, the admin suite, analytics, public and legal pages, notifications, calendar
files and the scheduler) are described in **[docs/IMPLEMENTATION_REPORT.md](docs/IMPLEMENTATION_REPORT.md)**,
with the traceability matrix, test report, security audit and deployment guide beside it.

## Run it

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt     # Windows
python seed.py              # create a new demo database and local .env on first run
python run.py               # open http://127.0.0.1:5000
python -m pytest            # automated tests with a coverage report
```

> **Windows:** keep the project in a short folder such as `C:\dev\campus_booking`.
> Windows refuses to load compiled modules (Argon2) from paths over 260 characters.

| Account | Email | Password |
|---|---|---|
| Admin: staff S800000 (Learning Resources), listed in `ADMIN_EMAILS` | admin@uni.ac.uk | Admin-demo-2026 |
| Staff (WMG, staff ID S800001) | staff@uni.ac.uk | Staff-demo-2026 |
| Student (1000001) | student@uni.ac.uk | Student-demo-2026 |

**Admin access comes only from `ADMIN_EMAILS`** in the `.env` file (see `.env.example`):
members of staff whose email is listed, on an account linked to their staff record. Nothing
in the database makes anyone an admin. Admins keep their staff access - they book labs,
devices and events as staff, under staff rules - and get the admin pages on top. They never
approve, edit or excuse their own bookings, requests, extensions, appeals or account: another
admin does. `flask --app run admins` shows where each listed address stands.

Students and staff use an emailed one-time code with their password. They can switch to an
authenticator app in My account. Admins verify an emailed code on their first sign-in, then
set up an authenticator before opening admin tools. Later admin sign-ins use the authenticator.

**Your own admin account:** the demo data gives `harrytmiller42@gmail.com` a staff record
(staff ID **S800003**, Harry Miller) and `.env.example` lists it in `ADMIN_EMAILS`. Register
as staff with that ID and email; the 6-digit code is printed in the server console (until
SMTP is set up). The account is an admin.

Directory people **without** an account, for trying identity verification:

| Role and ID | University email | Try |
|---|---|---|
| Student 1000002 | priya.shah@uni.ac.uk | Register: her 2 earlier guest bookings are linked to the new account |
| Student 1000003 | tom.reed@uni.ac.uk | Register, or book as a guest |
| Staff S800002 | dr.lena.fox@uni.ac.uk | Register as staff |
| Student 1000004 | max.cole@uni.ac.uk | Restricted by an admin: booking is refused |

Stop the server before `seed.py --reset`, and **reseed right before presenting**: demo
dates are relative to the day you seed. In development, emails (confirmations and the
one-time codes for signing in, registering, or booking as a guest) go to the **server console**.
**Admin → Outbox** shows delivery metadata.

Password recovery requires Redis 6.2 or later. Set `RESET_REDIS_URL` in `.env`, then run
`python -m flask --app run password-reset-worker` alongside the web app using the same
configuration. With console mail, the reset token appears in the worker's console.

## Booking rules at a glance

| | Students | Staff | Admins (staff listed in `ADMIN_EMAILS`) |
|---|---|---|---|
| Study rooms | yes: 1 or 2 hours a booking, at most **2 hours a day** (back to back is fine) and **7 hours a week**; more is a request an admin approves | no | no (as staff) |
| Labs and classrooms | no: they take places at staff **events** | yes, privately or as an event (set at booking, or "Host an event" later), places below the room's capacity (the host is in the room too, so a full event fills it exactly) | yes, as staff |
| Physical devices (laptops, cameras, audio kits) | yes: choose the type, then a numbered unit (specs shown); collect and return **between 09:00 and 16:00 on the device's collection days** (set by an admin), within **7 days** (Monday morning to 16:00 the next Monday is fine); **one device at a time**, meaning loans whose dates overlap (one next week and another the week after is fine), with no request for more and no exception, not even an admin booking for them; never as a recurring booking; laptops are requests an admin approves | the same, but **up to 3 devices at a time**; a 4th is a request an admin approves | yes, as staff (another admin approves their requests) |
| Longer loans | ask for an **extension** from your account (guests: from the booking's link) once the loan exists: a new return time on a collection day, or open-ended with what will end it | the same | the same for their own loans; approve or decline everyone else's on Requests |

**Availability is whatever an admin sets, and nothing by default.** Labs, classrooms and
study rooms are booked only in the **availability slots** an admin sets for each one (one
slot, or back-to-back slots), all **between 08:00 and 20:00**; a room with no slots can't be
booked. Devices are collected and returned **09:00-16:00 on the collection days** an admin
ticks for each device (a new device has none). Specialist equipment and support sessions
follow the opening hours an admin sets. A new database has no slots, no collection days and
every opening day closed; `seed.py` sets the demo's (one-hour slots for every room, devices
Monday-Friday). Closures apply to everything.

**No-shows:** the first (or several on the same day) gets a warning email; no-shows on
**two different days** suspend booking for 14 days (a setting), cancel upcoming bookings
and event places, and can be appealed (so can an admin's suspension). **Requests** go to
an admin, who is emailed: extra study-room time, a 4th device (staff), computers, specialist equipment, loan
extensions and appeals; the person is emailed the decision. **Guests** are verified against
the same university records as accounts (an emailed 6-digit code) and follow exactly the
same rules and limits for their role, including requests, extensions and appeals (from their
booking's link). A guest record holds the same details as an account, apart from a password,
so registering later turns it into the account and every guest booking shows there.

## Pages

| URL | Who | Purpose |
|---|---|---|
| `/` | Everyone | What the system does, with **Log in** and **Book a space** |
| `/book` | Everyone | Search free spaces and devices; book. Guests give role + university ID + email and confirm with an emailed code; staff can book a lab or classroom as **private** or as an **event** |
| `/events` | Everyone | Upcoming staff events; verified students take or give up a place |
| `/booking/<link>` | Guests | Private link (emailed): check in, move or cancel; ask to keep a device longer; appeal no-shows or a suspension |
| `/login`, `/register` | Everyone | Log in with a password and a one-time code, reset a forgotten password with an emailed token, or register with your university details and an emailed code |
| `/account` | Logged in | Upcoming bookings, loans and requests; check in; reschedule; cancel; missed-booking counter; **no-show appeal**; waiting list; history; password; two-step sign-in; delete account |
| `/staff` | Staff (admins are staff) | Today's department bookings with attendance; recurring bookings; **your events and who signed up**; department analytics |
| `/admin` | Admins (staff listed in `ADMIN_EMAILS`) | Bookings, **Requests & appeals** (extra study-room appointments, more devices for staff, computer and specialist equipment requests, device loan extensions, appeals), **Loans** (check devices out and back in, holds, releases), Student and staff records, Manage resources (room **availability slots**, device **collection days**), Availability, Accounts, Analytics, Settings, Audit log, Outbox |

## Architecture

```
booking_system/
  schema.sql        DDL (v12): directory, users, resources, bookings, attendees, appeals,
                    audit log, notification log... with FKs, CHECKs, indexes and triggers
  db.py             connections, transactions (BEGIN IMMEDIATE + savepoints), migrations
                    with backup, quarantine and fail-closed row counts
  codes.py          stable error codes (BOOKING_CONFLICT, BOOKER_RESTRICTED, ...)
  validation.py     every form value is parsed and checked here
  repositories.py   data access: SQL only, parameterised, never commits
  passwords.py      Argon2id hashing; old hashes upgraded at the next login
  timeutil.py       the institution's clock (Europe/London) and clock-change rules
  permissions.py    the permission table, who is an admin (ADMIN_EMAILS) and the shared
                    rules built on them (who may book, who may record attendance)
  security.py       TOTP two-step sign-in, one-time codes, login throttling
  services/
    booking.py      BookingService: the one entry point for every booking change -
                    validation pipeline, create / reschedule / cancel, status changes.
                    Its larger areas live beside it and are mixed into the class:
    common.py         the booking request, errors, state machine, shared helpers
    noshows.py        the no-show rule: warnings, suspensions, restrictions
    resource_changes.py  closures, opening hours, availability slots, deactivation
    waitlist.py / series.py   the waiting list; recurring bookings
    availability.py read-only: opening hours, closures, free slots, search (no writes)
    devices.py      device circulation: check-out, return, holds, releases, approvals,
                    extensions, moving a booking to another unit when a return is late
    events.py       staff events: sign-ups with capacity under concurrency
    appeals.py      no-show appeals, forgiving no-shows, manual restrictions
    accounts.py     directory-verified registration and guests, linking, password
                    reset, erasure
    analytics.py / housekeeping.py / scheduler.py / notifications.py / mail.py
  web/              Flask blueprints: public, auth, account, staff, admin; CLI commands
                    are in booking_system/__init__.py. reporting.py holds the analytics
                    filters, charts and CSV exports admin and staff both use
    admin/          one blueprint split by area: bookings, requests (Requests & appeals,
                    loans), resources, people (records, accounts), system (overview,
                    analytics, settings, audit, outbox, scheduled checks); shared.py has
                    the blueprint and its guard (admins only, never on their own things)
tests/              pytest: 35 test files (see docs/TESTING.md and docs/TEST_REPORT.md)
scripts/load_test.py  exam-week burst against a temporary database (docs/TEST_REPORT.md)
seed.py             development demo data (refuses APP_ENV=production)
.env.example        the settings file to copy to .env (ADMIN_EMAILS and the rest)
```

Layered design: **web → service → repository → database**. Routes parse input and check
permissions; business rules live only in services; the database enforces the invariants
that must never break, even if the Python code has a bug.

## Database (ER diagram)

```mermaid
erDiagram
    INSTITUTIONAL_STUDENTS ||--o| USERS : "student_number"
    INSTITUTIONAL_STAFF ||--o| USERS : "staff_id"
    INSTITUTIONAL_STUDENTS ||--o{ EVENT_ATTENDEES : "signs up"
    INSTITUTIONAL_STUDENTS ||--o{ NO_SHOW_APPEALS : "appeals"
    INSTITUTIONAL_STAFF ||--o{ NO_SHOW_APPEALS : "appeals"
    DEPARTMENTS ||--o{ USERS : "belongs to"
    DEPARTMENTS ||--o{ INSTITUTIONAL_STAFF : "works in"
    RESOURCES ||--o{ RESOURCE_SLOTS : "availability slots"
    BOOKINGS ||--o{ LOAN_EXTENSIONS : "extension requests"
    DEPARTMENTS ||--o{ RESOURCES : "owns"
    RESOURCE_TYPES ||--o{ RESOURCES : "type, category, sub_type"
    USERS ||--o{ BOOKINGS : "makes"
    RESOURCES ||--o{ BOOKINGS : "is booked in"
    BOOKING_STATUSES ||--o{ BOOKINGS : "has"
    BOOKINGS ||--o{ EVENT_ATTENDEES : "event places"
    RECURRING_SERIES ||--o{ BOOKINGS : "generates"
    USERS ||--o{ NOTIFICATIONS : "receives"
    USERS ||--o{ WAITLIST : "waits"

    INSTITUTIONAL_STUDENTS { text student_number PK
                             text email UK
                             text full_name
                             text course
                             int is_restricted
                             text restricted_by "no_show_rule|admin"
                             text restricted_until }
    INSTITUTIONAL_STAFF { text staff_id PK
                          text email UK
                          int department_id FK }
    USERS { int user_id PK
            text email UK
            text role "student|staff (admin access: ADMIN_EMAILS)"
            text student_number FK "UNIQUE, students only"
            text staff_id FK "UNIQUE, staff only"
            text institutional_id "generated"
            int is_guest
            text password_hash "Argon2id" }
    RESOURCES { int resource_id PK
                text category "study_room|lab_classroom|physical_device|..."
                text sub_type
                int device_number "UNIQUE per sub_type"
                text attributes "JSON"
                int capacity
                int active }
    BOOKINGS { int booking_id PK
               text idempotency_key UK
               text booking_type "standard|staff_private|staff_event|device_loan|computer_request"
               text booker_role
               int booked_as_guest
               int status_id FK "9 states"
               text end_date "9999-12-31 = open-ended loan"
               int event_capacity
               text request_note "extra study-room request"
               text actual_return_at
               text hold_until }
    RESOURCE_SLOTS { int slot_id PK
                     int resource_id FK
                     int day_of_week
                     text start_time
                     text end_time }
    LOAN_EXTENSIONS { int extension_id PK
                      int booking_id FK
                      text kind "until|open_ended"
                      text requested_until
                      text end_condition
                      text status "pending|approved|rejected|withdrawn" }
    EVENT_ATTENDEES { int attendee_id PK
                      int booking_id FK
                      text student_number FK
                      text status "confirmed|cancelled" }
    NO_SHOW_APPEALS { int appeal_id PK
                      text institutional_id
                      text status "pending|approved|rejected"
                      int reviewed_by FK }
```

No stored copies of derivable values: a person's no-show count, a device's due-back time
and days late, an event attendee's name and email, and a staff member's department name
are all worked out when read (views `student_records` and `staff_records`). The full data
dictionary is in **[docs/DATABASE.md](docs/DATABASE.md)**.

Also: `audit_logs` (append-only), `notification_logs` (email log and outbox with delivery
status), `opening_hours`, `resource_hours`, `closures`, `settings`, `login_attempts`,
`verification_codes`, `form_tokens` (idempotency keys), `migration_quarantine`.

**Integrity in the database itself:** overlap triggers (half-open intervals, cancelled and
released bookings don't count); booking type must suit the resource category; event
capacity never exceeded (trigger, also under concurrency); one checkout per device (partial
unique index); role-specific directory foreign keys with CHECKs tying them to the role;
availability slots never overlap (trigger); one pending extension per loan; pending or
declined only for computer requests, specialist equipment requests, and study-room requests that say why; a restriction
always says who set it; return fields only on returned loans; audit log refuses
UPDATE and DELETE; `ON DELETE RESTRICT` for anything with history.

## Booking types and states

| Type | Resources | Who | Starts as |
|---|---|---|---|
| `standard` | study rooms, support sessions | students, staff, guests | confirmed (an extra study-room appointment beyond the allowance: pending approval) |
| `equipment_request` | specialist equipment | eligible students, staff, guests | pending approval (reserves the slot until reviewed or until it starts) |
| `staff_private` / `staff_event` | labs and classrooms | staff (events have a number of places) | confirmed |
| `device_loan` | cameras, audio kits | students, staff, guests | confirmed |
| `computer_request` | laptops | students, staff, guests | pending approval (reserves the laptop until an admin decides) |

Since Phases 2-4, study rooms are for students and labs/classrooms for staff (students take
event places), and admins book only on someone's behalf. The full state machine is in
**[docs/BOOKING_STATE_MACHINE.md](docs/BOOKING_STATE_MACHINE.md)**: rooms go confirmed →
completed / no-show / cancelled; devices go pending → confirmed / rejected; confirmed →
checked out → returned, or released when not collected within 48 h (one no-show). A
cancellation is final, and finished bookings can only be given their outcome. No-shows on
two different days suspend booking on the university record for `no_show_ban_days` (14;
0 = never), until it ends or an appeal is approved.

## Concurrency, transactions and duplicate requests

- Every change is one `BEGIN IMMEDIATE` transaction (SQLite's write lock), so the final
  availability check and the write can't be interleaved. Writers wait one at a time on a
  blocking lock, up to 15 s; a still-busy database gets a "try again" page (503), never a
  half-done change. One database-wide lock also means no deadlocks between multi-resource
  changes. Measured at service level: no errors with 4,000 students booking at once from
  128 threads (`python scripts/load_test.py`, numbers in `docs/TEST_REPORT.md`).
- Status changes, audit entries, the directory's no-show counter, attendee changes and
  emails are written in the same transaction; failure anywhere rolls everything back
  (tested by injecting failures).
- Every create form carries a one-time key bound to the person, the action and a hash of
  the request: a retry gets the first result; reuse for anything else is refused; the key is
  also UNIQUE on the booking.
- `tests/test_phase1_concurrency.py` races real threads on separate connections: last slot,
  last event place, same device, same key, cancel vs reschedule, hold expiry vs approval.

## Security and privacy

Identities come from the institutional directory (exact role + ID + email match) and are
proven with a one-time code to the directory's email address; responses never reveal who is
in the directory or has an account; names, courses and departments come from the record and
can't be edited by the person or overwritten by admins. Argon2id passwords (old hashes
upgraded at login; long passphrases, no truncation). Lockout per email and IP; code limits
per address and per client; CSRF on every POST; strict CSP; HSTS when served over HTTPS;
role checks on the server for every action; production refuses unsafe settings. Admin
access is never stored: it comes from `ADMIN_EMAILS`, for staff accounts linked to a staff
record, and admins can't decide anything about their own bookings, requests, appeals or
account (nor record their own attendance). Redirects only ever go to this site's own pages.
Forgotten passwords are reset with a one-use emailed token tied to the browser that asked.
Redis limits requests to three per address and ten per IP in a rolling hour. A separate
worker looks up accounts and sends their tokens. Privacy:
data minimisation in the audit log (no names or contact details), erasure that also clears
guest snapshots, appeals and the directory link, and automatic retention.

## Admin commands

```bash
flask --app run import-directory students.csv --role student   # institution's export; never overwrites
flask --app run import-directory students.csv --role student --update   # also correct changed emails/names
flask --app run link-legacy-accounts     # link pre-Phase-1 accounts whose role+ID+email match
flask --app run admins                   # who ADMIN_EMAILS makes an admin, and their account status
flask --app run create-admin --email you@uni.ac.uk   # first admin: a listed member of staff (asks for a password)
flask --app run housekeeping             # no-shows, completions, reminders, holds, retention
```

## Configuration (environment variables or the `.env` file)

Settings come from environment variables, or from a `.env` file next to `run.py` (copy
`.env.example`; never commit `.env`). A real environment variable wins over the file.

| Variable | Default | Meaning |
|---|---|---|
| `ADMIN_EMAILS` | empty (nobody) | **who can open the admin pages**: staff email addresses, comma-separated; each needs a staff account linked to their staff record. Restart after changing it |
| `APP_ENV` | `development` | `development`, `test` or `production` (production refuses demo settings) |
| `SECRET_KEY` | generated into `instance/secret_key` | session signing key (required in production) |
| `APP_BASE_URL` (or `BASE_URL`) | `http://127.0.0.1:5000` | public address used in email links and calendar files (required in production) |
| `BOOKING_DB` | `bookings.db` | database file; a relative path is inside the project folder, and `seed.py` uses the same file |
| `APP_TIMEZONE` (or `INSTITUTION_TZ`) | `Europe/London` | the institution's time zone (bookings are local times) |
| `ARGON2_TIME_COST` / `ARGON2_MEMORY_KIB` / `ARGON2_PARALLELISM` | 3 / 65536 / 4 | password hashing cost |
| `MAIL_BACKEND` | `console` | `smtp` (required in production) with `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_SECURE` (`starttls` or `ssl`), `SMTP_FROM` |
| `RESET_REDIS_URL` | unset | Redis URL for password recovery and rate limits. Required in production. |
| `SUPPORT_CONTACT`, `DATA_CONTROLLER`, `DPO_CONTACT` | unset | shown on the public and legal pages only when set (see docs/DEPLOYMENT_GUIDE.md) |
| `SESSION_COOKIE_SECURE` | off | `1` when served over HTTPS (required in production) |
| `FLASK_DEBUG` | off | `1` turns on the debugger (never on a shared server) |
| `BOOKING_LOG` | `logs/app.log` | log file, relative to the project folder (empty = console only) |
| `TRUST_PROXY_HOPS` | 0 | behind a reverse proxy: how many proxies to trust for the client address (rate limits) |

For a shared server use a WSGI server, e.g. `waitress-serve --port 8000 wsgi:app`, and
schedule `flask --app run housekeeping`.

## Documentation

- **docs/IMPLEMENTATION_REPORT.md**: Phases 2-4 report, defect register, readiness
- **docs/REQUIREMENTS_TRACEABILITY.md**, **docs/TEST_REPORT.md**, **docs/SECURITY_AUDIT.md**
- **docs/DATABASE.md**: the data dictionary, version history and the duplicates kept on purpose
- **docs/BOOKING_STATE_MACHINE.md**, **docs/DEPLOYMENT_GUIDE.md**, **docs/ADMIN_USER_GUIDE.md**,
  **docs/DATA_PROTECTION_REVIEW.md**
- **docs/PHASE2_4_PLAN.md**: Phases 2-4 decisions and stage-by-stage working log
- **docs/PHASE1_REPORT.md**: Phase 1 report, traceability matrix, test evidence, handover
- **docs/PHASE1_PLAN.md**: the audit and plan written before Phase 1 started
- **docs/USER_GUIDE.md**: how students, staff and admins use the system
- **docs/CHANGES.md**: what changed and why
- **docs/TESTING.md**: test strategy and traceability
- **docs/FUTURE_WORK.md**: limitations and next steps
- **docs/AI_USE.md**: the AI-use disclosure the brief requires (fill in)
- **docs/DESIGN.md**: the visual design system
