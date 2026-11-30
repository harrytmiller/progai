# Campus Learning Resource Booking System

A Python prototype that brings bookings for study rooms, computer labs, specialist
equipment, academic support sessions and group-work spaces into one place: self-service
booking with check-in, clash detection that holds even under simultaneous requests,
no-show tracking with fair restrictions, a waiting list, recurring bookings, staff and admin
areas, notifications, and an analytics dashboard for decisions, all built test-first.

**Stack:** Python 3.11+, Flask (web), SQLite (relational database, via the standard
`sqlite3` module with hand-written SQL), pytest. No other runtime dependencies: charts are
SVG drawn on the server, two-step sign-in (TOTP) and email use the standard library.

## Run it

```bash
pip install -r requirements.txt
python seed.py --reset      # ~2,600 realistic demo bookings in about 5 seconds
python run.py               # open http://127.0.0.1:5000
python -m pytest            # 293 automated tests with a coverage report (~94%)
flask --app run housekeeping   # optional: run the scheduled jobs by hand
```

| Account | Email | Password |
|---|---|---|
| Admin | admin@uni.ac.uk | Admin-demo-2026 |
| Staff (WMG) | staff@uni.ac.uk | Staff-demo-2026 |
| Student | student@uni.ac.uk | Student-demo-2026 |

Stop the server before `seed.py --reset`. **Reseed right before presenting:** demo dates
are relative to the day you seed, and bookings that pass without a check-in become no-shows. Emails (booking confirmations, and the codes
needed to register or to book as a guest) go to the **server console** and to
**Admin → Outbox** by default; see *Configuration* to send real email. For a live demo,
keep the server window (or the Outbox in another tab) visible to read the codes.

## Pages

| URL | Who | Purpose |
|---|---|---|
| `/` | Everyone | What the system does, with **Log in** and **Book a space** |
| `/book` | Everyone | Search free spaces by date, time, length, group size, type, step-free access; book. Guests give their details and confirm with a code emailed to them. If nothing is free: other start times and the **waiting list** |
| `/booking/<link>` | Guests | Private link (emailed): check in, move or cancel the booking |
| `/login`, `/login/mfa` | Everyone | Log in, with lockout after repeated failures and optional two-step sign-in |
| `/register` | Everyone | Register (while open); the email address is confirmed with a 6-digit code |
| `/account` | Logged in | Upcoming bookings (**Check in**, reschedule, cancel), missed-booking counter, waiting list, history, details, password, two-step sign-in, delete account |
| `/account/notifications` | Logged in | Confirmations, reminders, changes, no-show warnings |
| `/staff` | Staff, admins | Today's bookings for your department's resources with **Attended / No-show**; recurring bookings; department analytics |
| `/admin` | Admins | Bookings (search, CRUD, CSV, history), Resources (and their own opening hours), Availability (hours, whole/part-day closures that can cancel and notify), Users (student records, suspend, forgive no-shows, exemptions, anonymise), **Analytics**, Settings, Activity log, Email outbox |

## Architecture

```
booking_system/
  schema.sql        DDL: 19 tables, foreign keys, CHECK constraints, indexes, overlap triggers
  db.py             connections, transactions (BEGIN IMMEDIATE + savepoints), migrations
  validation.py     every form value is parsed and checked here
  repositories.py   data access: SQL only, parameterised, never commits
  permissions.py    the role/permission matrix (single source of truth)
  security.py       TOTP two-step sign-in, one-time codes, login throttling
  charts.py         accessible SVG bar/line/heatmap charts
  errors.py         logging (request reference on every line) and error pages
  services/
    booking.py      BookingService: all booking rules, atomic actions, audit, waitlist, series, closures
    accounts.py     email codes, registration, guest verification, anonymisation
    analytics.py    utilisation, peak times, no-show rates, trends, insights, CSV datasets
    housekeeping.py no-shows, completions, reminders, waitlist expiry, data retention, clean-up
    notifications.py / mail.py   in-app notifications and the email outbox (console or SMTP)
  web/              Flask blueprints: public, auth, account, staff, admin
  templates/, static/   (all JavaScript in static/app.js, none inline)
tests/              pytest: 13 files, one per area (see docs/TESTING.md)
seed.py             demo data generator (goes through BookingService, so data obeys the rules)
```

Layered design: **web → service → repository → database**. Routes only parse input
(`validation`), check permissions (`permissions`) and call a service. Business rules live
only in services, so the student pages, the admin pages, housekeeping, the seed script and
the tests all follow the same rules.

## Database (ER diagram)

```mermaid
erDiagram
    DEPARTMENTS ||--o{ USERS : "belongs to"
    DEPARTMENTS ||--o{ RESOURCES : "owns"
    RESOURCE_TYPES ||--o{ RESOURCES : "categorises"
    USERS ||--o{ BOOKINGS : "makes"
    RESOURCES ||--o{ BOOKINGS : "is booked in"
    BOOKING_STATUSES ||--o{ BOOKINGS : "has"
    BOOKING_REASONS ||--o{ BOOKINGS : "explains"
    RECURRING_SERIES ||--o{ BOOKINGS : "generates"
    USERS ||--o{ RECURRING_SERIES : "owns"
    RESOURCES ||--o{ CLOSURES : "may be closed"
    RESOURCES ||--o{ RESOURCE_HOURS : "may have own hours"
    BOOKINGS ||--o{ BOOKING_EVENTS : "audited by"
    USERS ||--o{ BOOKING_EVENTS : "acts in"
    USERS ||--o{ NOTIFICATIONS : "receives"
    USERS ||--o{ WAITLIST : "waits"
    RESOURCES ||--o{ WAITLIST : "is waited for"

    USERS { int user_id PK
            text university_id UK
            text email UK
            text role "student|staff|admin"
            int department_id FK
            int session_version
            int mfa_enabled
            text suspended_until
            text no_show_reset_at
            int no_show_exempt
            text anonymised_at }
    BOOKINGS { int booking_id PK
               int user_id FK
               int resource_id FK
               text booking_date "CHECK real date"
               text start_time "CHECK HH:MM"
               text end_time "CHECK <= 24:00, > start"
               int status_id FK
               text reason FK
               int series_id FK
               text checked_in_at
               text manage_token UK }
    BOOKING_EVENTS { int event_id PK
                     int booking_id "kept after delete"
                     int actor_id FK
                     text action
                     text details }
    WAITLIST { int waitlist_id PK
               int user_id FK
               int resource_id FK
               text status "waiting|booked|expired|left" }
```

Also: `opening_hours`, `settings`, `emails` (outbox), `login_attempts`,
`verification_codes`, `form_tokens` (duplicate-submit protection).

**Integrity in the database itself** (not only in Python):
- `BEFORE INSERT/UPDATE` triggers refuse two active bookings that overlap on a resource,
  so double booking is impossible even if application code has a bug;
- CHECKs on time format, `end > start`, `end <= 24:00`, real dates, opening hours, booleans;
- `ON DELETE RESTRICT` stops people and resources with history from being hard-deleted
  (they are anonymised / deactivated instead);
- a unique index stops duplicate closures;
- indexes are chosen for the hot queries (checked with `EXPLAIN QUERY PLAN` in
  `tests/test_db.py`).

## Booking rules

*Hard rules (everyone, including admins):* the resource exists and is active; it is open
then (campus hours, or the resource's own hours, minus whole- and part-day closures); the
group fits; the resource isn't already booked; the person has no other overlapping booking.

*Fair-use policy (students and guests / staff; admins exempt):*

| | Students | Staff |
|---|---|---|
| Book ahead | 14 days | 90 days |
| Longest booking | 3 h | 8 h |
| Upcoming bookings at once | 5 | 30 |
| Past times, 30-minute boundaries | refused | refused |

Also refused under the policy: **suspended** accounts, and anyone with **3 no-shows in
30 days** (booking pauses until the oldest counted no-show is 30 days old; admins can
forgive or exempt). Every number is editable in **Admin → Settings**.

*Attendance:* check in from 15 minutes before to 15 minutes after the start (own page or
guest link), or staff mark attendance. No check-in by start + 15 minutes = **No-show**.

*Status changes* follow a fixed table (e.g. Completed / No-show only once a booking has
started; re-confirming a cancelled booking re-checks every rule).

## Concurrency, transactions and duplicate requests

- Every action that writes runs in one transaction that starts with `BEGIN IMMEDIATE`,
  so "check the slot is free" and "insert the booking" can't be interleaved by another
  request. `tests/test_db.py` forces two threads to race for the last slot: exactly one wins.
- Multi-step actions (admin edit, guest record + booking, closure + cancellations + emails,
  recurring series) are all-or-nothing.
- Emails are written to an outbox table in the same transaction and delivered afterwards,
  so a rolled-back change never sends an email.
- Each booking form carries a one-time token; submitting twice (double click, browser
  retry) shows the first result instead of booking twice.

## Security and privacy

Hashed passwords (Werkzeug PBKDF2); password policy (10+ characters, letters and digits,
not common, not your name or email); lockout after 5 failures (per email and per IP, stored
in the database); optional TOTP two-step sign-in, which admins can be required to use;
changing a password ends other sessions; 8-hour sessions; CSRF tokens on every POST;
strict Content-Security-Policy (no inline scripts) and other security headers; email
codes (rate-limited, 5 guesses each, counted atomically) so nobody can book as, or take
over, someone else's guest record; responses that don't reveal who has an account; email
links built from `BASE_URL`, never the request's Host header; logout ends every copy of
the session; CSV exports neutralise spreadsheet formulas; debug mode
off unless `FLASK_DEBUG=1`; a persistent secret key; friendly error pages with a reference
number that matches `logs/app.log`.

Privacy: students see only their own bookings; staff only their department's resources;
analytics show counts, not names; deleting an account erases personal data but keeps an
anonymous booking history so statistics don't change; people inactive for two years are
anonymised automatically (`retention_days`).

## Analytics (Admin → Analytics, Staff → Analytics)

Filter by date range, department and resource type. Shows headline numbers; plain-language
insights (busiest and least-used resource, peak time, no-show and cancellation levels);
utilisation by resource; a weekday × hour heatmap of demand; bookings per week; no-show rate
by resource; breakdowns by type and department; how far ahead people book. Every chart has
a hover value for each mark, a "Show as a table" view and a CSV download. Definitions are
on the page and in `services/analytics.py`.

## Testing

`python -m pytest` runs 293 tests (about a minute) against a fresh temporary database with a
movable fixed clock, and prints coverage (around 90%). See **docs/TESTING.md** for the
test strategy, the requirement-to-test map and how the review findings became tests.

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `SECRET_KEY` | generated once into `instance/secret_key` | session signing key |
| `BASE_URL` | `http://127.0.0.1:5000` | the site's public address, used in email links |
| `BOOKING_DB` | `bookings.db` | database file |
| `FLASK_DEBUG` | off | `1` turns on the debugger (never on a shared server) |
| `MAIL_BACKEND` | `console` | `smtp` to send real email via `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_STARTTLS=1`, `MAIL_SENDER` |
| `SESSION_COOKIE_SECURE` | off | `1` when served over HTTPS |
| `BOOKING_LOG` | `logs/app.log` | log file (empty = console only) |

For a shared server use a WSGI server, e.g. `pip install waitress` then
`waitress-serve --port 8000 wsgi:app`, and schedule `flask --app run housekeeping`.

## Documentation

- **docs/USER_GUIDE.md**: how students, staff and admins use the system
- **docs/CHANGES.md**: what changed after the code review and why (useful for Q&A)
- **docs/TESTING.md**: test strategy and traceability
- **docs/FUTURE_WORK.md**: limitations and designs for SSO, PostgreSQL, multi-server
- **docs/AI_USE.md**: the AI-use disclosure the brief requires (fill in)
- **docs/DESIGN.md**: the visual design system and why
