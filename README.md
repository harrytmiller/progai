# Campus Learning Resource Booking System

A Python prototype that brings bookings for study rooms, computer labs, specialist
equipment, academic support sessions and group-work spaces into one place: student
self-service booking, clash detection, admin CRUD on bookings, a relational database,
and a test-driven pytest suite.

**Stack:** Python 3.11+, Flask (web interface), SQLite (relational database, via the
standard-library `sqlite3` module with hand-written SQL), pytest (tests).

## Run it

```bash
pip install -r requirements.txt
python seed.py --reset      # creates bookings.db with ~2,500 realistic demo bookings
python run.py               # open http://127.0.0.1:5000
python -m pytest -v         # 85 automated tests
```

| Account | Email | Password |
|---|---|---|
| Admin | admin@uni.ac.uk | admin1234 |
| Student | student@uni.ac.uk | student1234 |

## Pages

| URL | Who | Purpose |
|---|---|---|
| `/` | Everyone | Plain explanation of the system. No footer, no login link |
| `/book` | Everyone | Find free spaces by date, time, length, group size, type and step-free access, then book with a reason. **Logged out:** the confirm step also asks for name, University ID, email, department and course, and books as a guest. **Logged in:** shows "Booking as…" and your upcoming bookings with Reschedule and Cancel |
| `/booking/<link>` | Guests | Private link shown after a guest booking: see the booking, move it to another date/time, or cancel it |
| `/account` | Logged-in users | Upcoming bookings (Reschedule, Cancel), full booking history, edit name/department/course, change password, delete account (password-confirmed) |
| `/account/bookings/<id>/change` | Logged-in users | Reschedule one of your bookings. Only start times that pass every rule are offered |
| `/login` | Everyone | Not linked from the menu: you visit it directly or get sent there from `/book` |
| `/register` | Everyone | Self-registration, linked in the menu while it's open. Admins can switch it off in **Settings**, and then the link disappears and the page shows "Registration is closed" |
| `/admin` | Admins | Bookings (search, filter, create, edit/reschedule, cancel, delete, CSV export), Resources, Availability (opening hours and closures), Users (roles, erasure), Settings |

## Architecture

```
booking_system/
  schema.sql        DDL: 9 tables, foreign keys, CHECK constraints, indexes
  db.py             connection + initialisation + reference data
  validation.py     input validation (every form value passes through here)
  repositories.py   data-access layer: one class per table group, SQL only
  services.py       BookingService: all booking rules (clashes, hours, fair-use limits)
  web/              Flask blueprints: public.py, auth.py, account.py, admin.py
  templates/, static/
tests/              pytest: validation, repositories (CRUD), services, routes
seed.py             demo data generator (uses BookingService so data obeys the rules)
```

It uses a layered design: **web → service → repository → database**. Business rules live
only in `BookingService`, so the student page, the admin page, the seed script and the
tests all follow the same rules. Repositories use `?` placeholders only, so user input is
never run as SQL (there is a test for an injection attempt).

## Database (ER diagram)

```mermaid
erDiagram
    DEPARTMENTS ||--o{ USERS : "belongs to"
    DEPARTMENTS ||--o{ RESOURCES : "owns"
    RESOURCE_TYPES ||--o{ RESOURCES : "categorises"
    USERS ||--o{ BOOKINGS : "makes"
    RESOURCES ||--o{ BOOKINGS : "is booked in"
    BOOKING_STATUSES ||--o{ BOOKINGS : "has"
    RESOURCES ||--o{ CLOSURES : "may be closed"

    USERS { int user_id PK
            text university_id UK
            text full_name
            text email UK
            text password_hash
            text role "student|staff|admin"
            int department_id FK
            text course }
    RESOURCES { int resource_id PK
                text name UK
                int type_id FK
                int department_id FK
                text location
                int capacity
                bool accessible
                bool active }
    BOOKINGS { int booking_id PK
               int user_id FK
               int resource_id FK
               text booking_date
               text start_time
               text end_time
               int status_id FK
               text reason
               int attendees
               text created_at
               text updated_at }
    DEPARTMENTS { int department_id PK
                  text name UK }
    RESOURCE_TYPES { int type_id PK
                     text name UK }
    BOOKING_STATUSES { int status_id PK
                       text name "Confirmed|Cancelled|Completed|No-show" }
    CLOSURES { int closure_id PK
               text closure_date
               int resource_id FK "NULL = whole campus" }
```

`opening_hours` (weekly hours per weekday) and `settings` (key/value) are standalone tables.

## From stakeholder needs to features

| Stakeholder need | Feature |
|---|---|
| Booking conflict detection (Manager) | Same-resource overlap and same-person overlap blocked in `BookingService` for students and admins alike |
| Reliable records staff can manage (Manager) | Admin search/filter by name, ID, resource, type, status, department and date; edit, reschedule, cancel, delete; CSV export |
| Control over what can be booked and when (Manager) | Resources (capacity, step-free, active), weekly opening hours, one-off closures that report affected bookings |
| Students can easily find spaces (Student Services) | Search by time/length/size/type returns everything free; suggests other start times when nothing is. Booking works without an account |
| Students can change plans (Student Services) | Reschedule or cancel from My account, or from the guest booking link. Rescheduling offers only valid times |
| Fair access (Student Services) | Per-student limits: days ahead, maximum length, number of upcoming bookings (all adjustable in Settings) |
| Protection of student data (Student Services) | Hashed passwords, role-based access, students only ever see their own bookings, self-service details update and account deletion, CSRF protection |
| Accessibility | Step-free filter, labelled form controls, keyboard focus styles, skip link |

## Guest bookings

- A guest gives their name, University ID, email, department and course. They're stored as a
  `users` row with `is_guest = 1` and no password, so the record can't be used to log in.
- If the email or University ID belongs to a registered account, the booking is refused
  ("log in to that account"), so nobody can book in someone else's name.
- A returning guest must give the same email *and* University ID, and the same fair-use
  limits apply to them as to registered students.
- The rules are checked *before* the guest record is created, so a rejected booking stores
  no personal data.
- Each booking has a random `manage_token`. A guest's private link `/booking/<token>` lets
  them reschedule or cancel. In production this link would be emailed to them.
- Registering later with the same email and University ID turns the guest record into a full
  account, and the guest's bookings move with it.

## Booking rules

*Hard rules (everyone):* the resource exists and is active, the booking is within opening
hours and not on a closure date, the group fits the capacity, the resource isn't already
booked, and the person has no other overlapping booking.
*Student policy (admins can override):* the booking isn't in the past, is within the
advance-booking window, is no longer than the maximum length, sits on 30-minute
boundaries, and the student is under the upcoming-booking limit. All limits can be
changed in **Settings**.

## Testing (TDD evidence)

`python -m pytest -v` runs 71 tests against a fresh temporary database with a fixed
clock, so results never depend on today's date:

- `test_validation.py`: input validation
- `test_repositories.py`: create/read/update/delete for bookings, resources, users and
  settings; search filters; SQL-injection safety; database constraints
- `test_services.py`: clashes, back-to-back bookings, opening hours, closures, capacity,
  each fair-use rule, admin override, reschedule, cancel, re-activation
- `test_routes.py`: end-to-end flows, booking page for guests vs logged-in users, guest
  booking (validation, identity checks, no data kept on rejection, manage link, upgrade on
  registration), rescheduling from the account page, registration toggle, access control,
  account page (details, password change, deletion), CSRF

## Design decisions and limitations

- **No payment processing.** University learning resources are free to students, and the
  scenario does not mention charging. A payment provider would add an external dependency
  (and a failure point in a live demo) without meeting any stakeholder need.
- **SQLite** keeps the prototype self-contained. For production, use PostgreSQL. The SQL
  is standard apart from a few date functions.
- **Single opening hours for the whole campus.** Per-resource hours would be a natural
  next step.
- **No analytics or charts** in this version. The brief asks for simple analytics and
  visualisation, so the version with a reporting dashboard is kept separately.
- **Guest links aren't emailed** in the prototype. They're shown on screen after booking.
- **Future work:** email confirmations and reminders, waiting lists for high-demand
  resources, automatic no-show release, single sign-on with university accounts, a data
  retention job that anonymises old bookings, and recurring bookings for teaching sessions.
