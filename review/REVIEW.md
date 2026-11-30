# Campus Booking System: review against the WM9QF-15 brief

> **Status (24 Nov 2026):** everything below has been implemented, plus the review's
> "future work" list where possible. See [CHANGES.md](../docs/CHANGES.md) for what changed
> and the test that proves each fix, and [FUTURE_WORK.md](../docs/FUTURE_WORK.md) for what's left.

Reviewed on 24 Nov 2026 from `campus_booking.zip` and `PAI WM9QF-15 Presentation Brief.docx`.

**What I did**
- Read every Python file, template and the schema.
- Ran the group's test suite: **85/85 pass, 85% line coverage**.
- Seeded the demo database with `seed.py` (2,599 bookings, **61 s**) and walked every admin page.
- Wrote **16 probe tests** (`test_zz_review_probes.py`). Each one *passes* while the weakness it describes is still there, so they double as regression tests: once a fix is in, flip the assertion.

## 1. Overall verdict

The engineering base is good, better than most prototypes at this level. It has:
- a clean layered design (web → service → repository → SQL);
- parameterised SQL everywhere;
- one place for business rules (`BookingService`);
- a fixed clock in tests;
- CSRF protection and hashed passwords;
- thoughtful details: reschedule offers only valid times, there is an open-redirect guard, and deleting an account needs the password.

The biggest risk to the mark is not code quality. It is that **the brief's required analytics and visualisation are not in this version**. The README says so itself: "No analytics or charts in this version… the version with a reporting dashboard is kept separately". After that come a handful of correctness and security bugs that an examiner could hit in Q&A, plus missing features you already suspected (login button, no-show tracking).

## 2. Brief compliance check

| Brief requirement | Status in this zip | Action |
|---|---|---|
| Requirements, stakeholder interviews | README has a stakeholder → feature table. No interview notes in the zip | Put interview evidence (questions, answers, the requirements that came out of them) in slides or an appendix |
| Functional and non-functional requirements | Implied, not listed | Add an FR/NFR table with IDs (FR1…, NFR1…) and link the tests to them |
| Architecture | ✅ Layered, well explained | Make one architecture diagram slide |
| Relational schema and ER diagram | ✅ 9 tables, Mermaid ER diagram, includes users, resources, bookings, departments and booking statuses | Fix the constraint gaps in §3.11 |
| **Simple analytics and visualisation** | ❌ **Not in this version** | **Top priority.** Merge the dashboard version (§3.1) |
| Demo: add, view, update, delete, search | ✅ Admin bookings CRUD, search and filters, CSV export | — |
| Demo: **analyse, visualise** | ❌ | Same as above |
| TDD: tests for CRUD, functions, **analytics outputs** | CRUD ✅, functions ✅, analytics ❌. `admin.py` coverage only 59% | §3.15 |
| Evidence of test-first | Can't verify (no `.git` in the zip) | Show red → green commit pairs in the Git history |
| Git, PM tool, contribution log | Can't verify from the zip | Show a GitHub contributors graph, the board, and a "who did what" table |
| User and technical documentation | README is good technical docs. No user guide | Write a one-to-two-page user guide (student / admin) |
| SDLC choice and critical evaluation | Not in the zip (slides) | Explain why you chose it and what you would change |
| Ethics, privacy, usability | Partly covered (privacy checkbox, account deletion, hashed passwords, step-free filter) | Add data retention, guest data, analytics on personal data, and accessibility |
| Limitations and future work | ✅ Section exists | Move the "present as limitation" items from §4 here |
| **AI disclosure** | — | The brief ticks **AI Collaboration**: AI-assisted code is allowed but must be critically evaluated and **disclosed**. Disclose this review too |

Also: the README says both "85 automated tests" and "71 tests". Fix that before an examiner spots it.

## 3. Findings by topic

Severity: 🔴 high (likely to cost marks or break the demo) · 🟠 medium · 🟢 low.
Effort: S (under 1 hour) · M (half a day) · L (1 to 2 days).
"Probe #n" means a test in `test_zz_review_probes.py` proves the issue.

### 3.1 Analytics and charts 🔴 L
- **Now:** nothing. No route, no query, no chart (probe 14).
- **The data is already there:** the seed produces 1,707 Completed, 435 Confirmed, 301 Cancelled and 156 No-show bookings across 21 resources and 6 departments.
- **Do:** add an `AnalyticsRepository` (pure SQL aggregates) and an `/admin/analytics` page. Good, simple charts for this scenario:
  1. utilisation % by resource and by type (booked hours ÷ open hours);
  2. a peak-times heatmap (weekday × hour);
  3. bookings per week (trend);
  4. cancellation rate and **no-show rate** by resource and by department;
  5. top resources and under-used resources (a decision-support angle: "convert room X");
  6. booking lead time (how far ahead people book).
- **Charts:** use Chart.js from a static file, or matplotlib PNGs. Add date-range and department filters, plus CSV export of each table.
- **Tests:** use a small fixture with known numbers and assert each aggregate exactly (for example "3 bookings, 1 no-show → 33%"). This directly meets "test analytics outputs".

### 3.2 Login button 🔴 S
- **Now:** a logged-out visitor's menu shows only **Register**. When registration is switched off it shows nothing, so the only way to log in is typing `/login` (probe 13).
- **Why:** this is deliberate. `test_home_page_has_no_login_link` asserts it.
- **Do:** add "Log in" to the nav, change that test, and add one asserting the link exists. Examiners will try to log in during the demo.

### 3.3 No-show and missed-appointment tracker, with restriction 🔴 M
- **Now:** the `No-show` status exists, but:
  - nothing ever sets it automatically, and there is no check-in;
  - **every GET of `/admin/bookings` silently turns every past Confirmed booking into Completed** (`admin.py:62`), so people who didn't turn up are recorded as attended (probe 12);
  - no-shows have no consequence: five no-shows and you can still book (probe 8);
  - a future booking can be marked No-show or Completed (probe 7).
- **Do:**
  1. Add a check-in: the student clicks "I'm here" from 10 minutes before to 15 minutes after the start, or staff/admin mark attendance.
  2. Add housekeeping that marks a booking **No-show** if there is no check-in by start + 15 min, and **Completed** if checked in. Run it from a function, not on a GET request.
  3. Add settings `max_no_shows` (e.g. 3) and `no_show_window_days` (e.g. 30). In `_policy_problems`, block new bookings with a clear message ("3 missed bookings in 30 days; booking paused until DD/MM") and offer an automatic or admin unblock.
  4. Show the count on the student's account page and on the admin user record.
  5. Feed the numbers into analytics (no-show rate).
  6. Tests: threshold exactly at the limit, outside the window, admin override, a cancellation doesn't count, and status transitions.

### 3.4 Student and staff permissions 🟠 M
- **Now:** the roles are `student / staff / admin`, but `staff` only means **skip every fair-use rule**:
  - staff can book the past, any length, and unlimited bookings (`public.py:176`, `account.py:37`);
  - staff have no pages of their own.
- **Do:** write a permission matrix (a slide in itself) and check it in one place, e.g. a `can(user, action)` helper.
- **Suggested staff powers:** view bookings for their department's resources, mark attendance, and run academic support sessions. Keep a (looser) policy for staff instead of none.

### 3.5 Admin student records 🟠 M
- **Now:** the Users page offers search, a role dropdown and a hard **Delete**. Delete cascades to every booking, so history and analytics change after the fact (probe 15).
- **Missing:**
  - a per-student page showing booking history, no-show count, cancellations and restriction status;
  - editing details;
  - suspend and unsuspend.
- **Do:** add that page. Replace hard delete with **anonymise**: blank the name, email and ID and keep the bookings for statistics. That is a strong privacy/ethics slide ("right to erasure without losing aggregate data").

### 3.6 Booking changes (reschedule, edit, status) 🔴 M
- **Strengths:** reschedule pre-checks every offered time, and it works for both accounts and guests.
- **Bugs:**
  - **Admin edit is not atomic.** It runs `set_status`, then `reschedule`, then `set_status`, and each step commits. When moving a cancelled booking into a clash, the admin sees an error, but the booking has already been re-confirmed (probe 5).
  - **Re-activating a cancelled booking** only checks the resource clash. It skips person-overlap, capacity, closures and policy, so a student can end up in two places at once (probe 6). Make it reuse `check()`.
  - **No status transition rules** (probe 7). Define them, e.g. Confirmed → Cancelled / Completed / No-show, with Completed and No-show allowed only after the start time.
  - **No change history:** you can't see who changed what. See §3.8.

### 3.7 Authentication and account security 🔴 M
- **Strengths:** werkzeug password hashing, one message for unknown email and wrong password, safe `next=` redirect, CSRF, HttpOnly and SameSite cookies, password-confirmed deletion.
- **Guest impersonation and takeover 🔴.** Anyone who knows a guest's email and 7-digit ID can:
  1. book in their name and **overwrite their stored name and department**;
  2. then **register with those details and inherit all their bookings and manage access** (probe 9).

  Fix: email a one-time code or link before upgrading or reusing a guest record (a console/fake mailer is fine for a prototype). At minimum, don't overwrite the profile.
- **Account enumeration.** The guest form and register say "An account already uses that email or University ID" (probe 11). That undoes the careful login message.
- **No brute-force protection.** 30 wrong passwords, then the right one still works (probe 10). Add a per-account and per-IP failure counter with a temporary lockout.
- **Sessions:**
  - there is no session lifetime (`PERMANENT_SESSION_LIFETIME`);
  - changing a password doesn't log out other sessions;
  - `SECRET_KEY` is random on every start, so every debug-reloader restart logs everyone out and gives "form expired" 400s mid-demo. Set a fixed key from an env var or a `.env` that is not committed.
- **Passwords:** the policy is 8 characters with letters and digits, and the demo admin uses `admin1234`. Fine for a demo; mention it as a limitation.

### 3.8 Events (audit trail and campus events) 🟠 M
I read "events" in two ways:
- **Audit or event log:** none exists. Add `booking_events(event_id, booking_id, actor_id, action, old_value, new_value, at)` and write a row on every create, reschedule, cancel, status change and delete. It gives you:
  - change history on the booking page;
  - the source for notifications;
  - accountability ("who cancelled my booking?");
  - extra analytics (reschedule rate).
- **Campus events and recurring bookings** (e.g. weekly teaching sessions, workshops with many attendees): not built; the README lists it as future work. Keep it as a limitation unless you have time.

### 3.9 Database transactions 🔴 M
- **Now:** every repository method calls `commit()` itself, so a multi-step operation can't be all-or-nothing. Concrete consequences:
  - the admin edit half-applies (probe 5);
  - on a guest booking, the guest `users` row is created first and the booking inserted after. If the insert fails (race, constraint), the personal data stays behind. That contradicts the README's "a rejected booking stores no personal data";
  - guest upgrade during registration is not atomic either.
- **Do:** remove `commit()` from repositories and let the service own the transaction:

  ```python
  with conn:                       # commits on success, rolls back on exception
      conn.execute("BEGIN IMMEDIATE")
      problems = self.check(...)
      ...insert...
  ```

  A context manager that runs `BEGIN IMMEDIATE`, then `COMMIT` or `ROLLBACK`, is a nice reusable unit-of-work to show in the architecture slide.

### 3.10 Concurrency and duplicate requests 🔴 M
- **Race condition (probe 1).** `check()` (SELECT) and `create()` (INSERT) are separate statements with no lock. Two people booking the last slot at the same moment can both succeed: the GPU workstation (capacity 1) gets booked twice. I forced the interleaving with a barrier to make the test deterministic. The window exists in production because Flask's server is threaded.
- **Fix, in layers:**
  1. `BEGIN IMMEDIATE` around check + insert (SQLite then serialises writers);
  2. `PRAGMA busy_timeout = 5000` and `journal_mode = WAL` in `connect()`;
  3. a database-level safety net: a `BEFORE INSERT/UPDATE` trigger on `bookings` that `RAISE(ABORT, 'overlap')` when an active overlapping row exists.
  4. Add a real two-thread test like probe 1 that asserts exactly one booking wins.
- **Duplicate requests.** A double-clicked "Confirm booking" is only caught by luck: the second POST hits the "person already has a booking" rule, so a user whose booking *succeeded* sees an error. Under concurrency both can pass. Fix:
  - a one-time form token (hidden field, stored and consumed once; if it's reused, redirect to the existing booking);
  - disable the button on submit;
  - Post/Redirect/Get, which is already used. Keep it.

### 3.11 Centralised validation 🟠 S–M
- **Strengths:** `validation.py` is clear and consistently used for form fields.
- **Gaps:**
  - **Times are compared as text.** The service never validates the *computed* end time. A staff or admin user posting `duration=6600` gets a booking "10:00–120:00": `"120:00" < "21:00"` as text, so it passes opening hours. Worse, a later 19:00 booking in the same room isn't seen as a clash (probe 4). With `duration=5400`, the DB CHECK fires instead and the user gets a **500 error** (probe 4b).

    Fix: validate in `BookingRequest.__post_init__` (or in `check()`) that `0 ≤ start < end ≤ 24:00` in minutes, and compare minutes, not strings, everywhere.
  - Ad-hoc `int(form.get(...))` appears in several routes. Admin date filters (`from`, `to`) are not validated. The closure `resource_id` is not checked, so a bad ID gives a **500** (seen in the demo walk).
  - **Do:** one small form class or schema per form, so routes never parse raw input themselves.

### 3.12 Database constraints and indexing 🟠 S
- **Strengths:** FKs enforced, UNIQUE on email, ID, resource name and token, CHECKs on role, booleans, capacity, attendees and end > start, plus 3 sensible indexes.
- **Add constraints:**
  - format CHECKs, e.g. `start_time GLOB '[0-2][0-9]:[0-5][0-9]'` and `date(booking_date) IS NOT NULL`. The existing `end_time > start_time` CHECK is a text comparison and is fooled by "120:00";
  - `UNIQUE(closure_date, resource_id)`: today the same closure can be added twice (seen in the walk);
  - `CHECK (close_time > open_time OR is_closed = 1)` on opening hours;
  - the overlap trigger from §3.10;
  - a `booking_reasons` lookup table (reasons are free text in the DB today).
- **Rethink deletes:** `ON DELETE CASCADE` from users and resources deletes history. Prefer `RESTRICT` plus soft-delete or anonymise.
- **Indexes:**
  - `(user_id, booking_date, status_id)` for the per-person overlap and fair-use queries;
  - `(status_id, booking_date)` for housekeeping and analytics;
  - `closures(closure_date)`.
- **Evidence:** show `EXPLAIN QUERY PLAN` before and after on one slide.

### 3.13 Exception handling and logging 🔴 S–M
- **Now:**
  - **there is no `logging` anywhere** in the project;
  - there is no 500 error page, and database errors leak as raw 500s (probe 4b, bad closure resource);
  - `run.py` runs with `debug=True`. A 500 shows the Werkzeug debugger, which allows code execution if the server is ever reachable from the network;
  - the resource form catches bare `Exception` and string-matches "UNIQUE".
- **Do:**
  - configure `logging` (a rotating file plus the console);
  - log failed logins, every booking change (or use the events table), admin actions, and unexpected errors;
  - add `@app.errorhandler(500)` and `@app.errorhandler(sqlite3.IntegrityError)` returning friendly pages;
  - set `debug` from an env var.

### 3.14 Resource closures 🟢 / 🟠 S
- **Connection cleanup:** mostly good. There is one connection per request, closed in `teardown_request`. But:
  - `seed.py` and `create_app()` open connections without `try/finally` or `with closing(...)`;
  - a DB connection is opened for every static-file request.
- **The closures feature:**
  - adding one reports "N bookings affected" but doesn't cancel or notify them;
  - past dates are accepted;
  - duplicates are accepted;
  - a bad resource gives a 500;
  - closures are whole-day only.

  Offer "cancel affected bookings and notify" in one transaction.

### 3.15 Notifications 🟠 M
- **Now:** none. The guest manage link is shown **only on screen**; if the guest loses it, they can't manage their booking.
- **Do (prototype-friendly):** add a `notifications` table with a "bell" on the account page, and a mailer that writes to the console or to `python -m aiosmtpd -n` locally. Trigger it on:
  - booking confirmation (with the guest link);
  - a reminder 24 h before;
  - an admin change or cancel;
  - a closure affecting the booking;
  - a no-show warning, and the restriction being applied or lifted.

### 3.16 Other security issues 🔴 S (quick wins)
- **Stored XSS (probe 2).** Names go inside a JavaScript string: `onsubmit="return confirm('Delete {{ u.full_name }}…')"`. Jinja's escaping produces `&#39;`, which the browser turns back into `'` *before* running the JS. So a name like `x');alert(document.cookie);('` runs code when an admin clicks Delete. A **guest can plant this without an account.** The same pattern is used with resource names.

  Fix: never put data in inline JS. Use `data-name="{{ u.full_name }}"` and read it in a script, or use `{{ u.full_name|tojson }}`.
- **CSV/formula injection (probe 3).** A name such as `=HYPERLINK(…)` is exported raw, and Excel will run it. Fix: prefix any cell starting with `= + - @` (or a tab or CR) with `'`.

### 3.17 Automated testing 🟠 M
- **Strengths:** 85 tests, a fixed clock, a fresh DB per test, good names, behaviour-focused assertions, CSRF and SQL-injection tests.
- **Gaps:**
  - `admin.py` is only **59%** covered. Untested: admin edit booking, the resource form, opening hours, settings and delete user;
  - no concurrency, analytics, XSS/CSV, error-handling or status-transition tests.
- **Do:**
  - add `pytest-cov` to `requirements.txt`;
  - add a GitHub Actions workflow that runs the tests on every push (instant TDD evidence: a green-tick history);
  - put a coverage screenshot in the slides;
  - tag tests by requirement ID.

## 4. Priority plan

Effort is for one person; split it across the group and record who did what (that is LO4 evidence).

**Do before the presentation (biggest mark impact):**

1. Merge the analytics dashboard, with 4–6 charts and exact-number tests (§3.1). L
2. Add the "Log in" link and update its test (§3.2). S
3. Add the no-show tracker, check-in and booking restriction, shown in analytics (§3.3). M
4. Fix the XSS and the CSV injection (§3.16). S
5. Add transactions and the race fix with `BEGIN IMMEDIATE`, plus a passing concurrency test (§3.9, §3.10). This makes a great Q&A answer. M
6. Validate times in minutes in the service, and handle IntegrityError (§3.11, §3.13). S
7. Add logging, a 500 page, and run without debug using a fixed `SECRET_KEY` (§3.13, §3.7). S
8. Fix the README test count, and run `seed.py --reset` **before** the session (it takes about 1 minute). S

**Do if time allows:**

- an admin student record page and anonymise-instead-of-delete (§3.5);
- status transition rules, and re-activation reusing `check()` (§3.6);
- a `booking_events` audit table (§3.8);
- the closure → cancel and notify flow (§3.14);
- in-app notifications (§3.15);
- guest email verification, login lockout and generic "already exists" messages (§3.7);
- the extra constraints and indexes, with an EXPLAIN slide (§3.12);
- tests for the rest of `admin.py`, and CI (§3.17).

**Present honestly as limitations and future work:**

- university SSO;
- real email delivery;
- PostgreSQL and multi-server deployment;
- recurring and teaching-event bookings;
- waiting lists;
- per-resource opening hours;
- a stronger password policy and MFA;
- a data-retention job.

## 5. Presentation suggestions (15 min + 5 Q&A)

- Demo order: logged-out visitor → **Log in** → search and book → clash refused → reschedule → admin CRUD and search → **analytics dashboard** → no-show restriction in action.
- Have a backup screen recording in case the live demo fails.
- One slide of "bugs our tests caught", using the race condition and the time-comparison bug. That is excellent TDD and critical-evaluation material (LO5).
- An ethics slide covering:
  - guest data;
  - anonymised analytics;
  - restriction fairness (appeals, exemptions for accessibility needs);
  - accessibility features.
- An AI disclosure slide: what AI was used for, and how outputs were checked and changed.

## 6. Reproducing the probes (historical)

The probes in `test_zz_review_probes.py` assert that each bug **exists**. They all passed
against the original code. Against the improved code they all **fail**, which is the
evidence that every bug is fixed; each has a positive regression test in the project's own
suite (see [CHANGES.md](../docs/CHANGES.md)). To see this, run them against each version:

```powershell
copy test_zz_review_probes.py <project>	estscd <project>
python -m pytest tests/test_zz_review_probes.py -v --no-cov
```
