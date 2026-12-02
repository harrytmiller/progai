# Testing

## How to run

```bash
python -m pytest                 # everything, with a coverage report (pytest.ini)
python -m pytest tests/test_db.py -v
python -m pytest -k no_show      # just the tests whose names mention no_show
```

Each test gets a **fresh SQLite file** and a **movable fixed clock** (`clock` fixture:
Wednesday 18 Nov 2026 09:00, `clock.advance(minutes=16)`), so results never depend on the
real date or on other tests. CSRF is switched off in the test app except in the test that
checks CSRF itself. Email uses the console backend; tests read codes from the `emails`
table (`code_from_email`).

## Strategy (test pyramid)

| Level | Files | What they prove |
|---|---|---|
| Unit | `test_validation.py`, parts of `test_hardening.py`, `test_auth.py` (TOTP vectors), `test_analytics.py` (charts) | pure functions: parsing, password policy, RFC 6238 TOTP, SVG output |
| Data | `test_db.py`, `test_repositories.py` | CRUD, constraints, triggers, migrations from the old schema, indexes used, transactions and savepoints, a real two-thread race |
| Service | `test_services.py`, `test_attendance.py`, `test_features.py`, `test_analytics.py` | every booking rule, status transitions, no-show logic, waitlist, series, closures, housekeeping, analytics numbers checked against a hand-worked dataset |
| End to end | `test_routes.py`, `test_auth.py`, `test_staff_admin.py`, `test_admin_pages.py`, `test_hardening.py`, `test_review_fixes.py` | real HTTP requests through Flask: permissions, flows, error pages, headers, CSV, no inline JS |
| Whole-app sweeps | `test_security_audit.py`, `test_demo_database.py` | every route for every kind of visitor; the seeded demo data used end to end |

## Test-driven development: evidence

1. The review wrote **16 probe tests** (kept with the review, not in this package) that *passed while each bug existed* (race,
   XSS, CSV injection, time bug, 500 error, half-applied edit, missing checks, no-show
   gaps, guest takeover, no lockout, enumeration, GET side effect, no login link, no
   analytics, history deletion).
2. For each area, new tests were written first and run to see them **fail** (red), then
   the code was written until they **passed** (green). For example `test_db.py` failed with
   `ImportError: SCHEMA_VERSION` before `db.py` was rewritten; the chart tests failed with
   `[0, 62, 124, 187, 249] != [0, 100, 200, 300]` before round axis steps were added.
3. After the fixes, all 16 probes **fail**, meaning every bug is gone, and each has a
   positive regression test listed in `docs/CHANGES.md`.

Be precise about this in the presentation: the red-then-green cycle above was followed
for the review fixes and new features added on 24 Nov 2026 with AI assistance (see
`docs/AI_USE.md`). `tests/test_admin_pages.py` was written *after* the code, to raise
coverage of the admin and staff pages; describe it as such. Only claim test-first for your
own earlier work if your Git history shows the tests landing before the code.

## Requirements traceability

| ID | Requirement | Tests (file::name) |
|---|---|---|
| FR1 | Find free spaces by date, time, length, size, type, step-free | `test_services::test_find_available_*`, `test_routes::test_student_books_and_cancels` |
| FR2 | No double booking of a space or a person | `test_services::test_clash_*`, `test_person_cannot_be_in_two_places_at_once`, `test_db::test_overlap_trigger_*`, `test_simultaneous_bookings_*` |
| FR3 | Respect opening hours, resource hours, closures (whole/part day) | `test_services::test_outside_opening_hours`, `test_closed_day_is_rejected`, `test_features::test_part_day_closure`, `test_resource_hours_override_campus_hours` |
| FR4 | Fair-use limits by role | `test_services::test_advance_booking_window`, `test_maximum_duration`, `test_fair_use_limit_*`, `test_staff_admin::test_staff_have_their_own_limits` |
| FR5 | Reschedule and cancel own bookings | `test_routes::test_user_reschedules_from_account`, `test_cancel_from_account_*`, `test_services::test_students_can_only_cancel_their_own` |
| FR6 | Book without an account, safely | `test_routes::test_guest_*`, `test_auth::test_first_guest_booking_*`, `test_returning_guest_must_confirm_their_email`, `test_impersonating_a_guest_*` |
| FR7 | Check-in and no-show tracking | `test_attendance::test_check_in_*`, `test_housekeeping_marks_no_shows_and_completions`, `test_staff_mark_attendance` |
| FR8 | Restrict repeat no-shows, fairly | `test_attendance::test_three_no_shows_*`, `test_old_no_shows_*`, `test_admin_can_forgive_*`, `test_suspended_people_cannot_book` |
| FR9 | Admin CRUD, search, filter, export | `test_routes::test_admin_booking_crud`, `test_repositories::test_search_filters`, `test_hardening::test_csv_*` |
| FR10 | Analytics and visualisation | `test_analytics.py` (all) |
| FR11 | Staff area scoped to department | `test_staff_admin::test_staff_see_*`, `test_staff_mark_attendance_only_*`, `test_staff_analytics_*`, `test_role_access` |
| FR12 | Student records, suspension, anonymisation | `test_staff_admin::test_student_record_page`, `test_admin_suspends_*`, `test_deleting_*` |
| FR13 | Notifications and email | `test_features::test_booking_sends_*`, `test_a_refused_booking_sends_nothing`, `test_smtp_delivery_and_retry` |
| Attack | Booking as many as possible (student and guest) | `test_booking_attack.py` |
| FR14 | Waiting list (removed in v15) | `test_waitlist_removed.py` (table dropped on upgrade, routes gone, no text left) |
| FR15 | Recurring bookings | `test_features::test_staff_create_a_weekly_series_*`, `test_cancel_the_rest_of_a_series` |
| FR16 | Audit trail | `test_attendance::test_every_change_is_recorded`, `test_deleting_a_booking_leaves_an_audit_record` |
| NFR1 | Security: auth, sessions, CSRF, XSS, injection | `test_auth.py`, `test_hardening::test_security_headers`, `test_no_inline_javascript_anywhere`, `test_routes::test_csrf_protection`, `test_repositories::test_search_text_is_parameterised` |
| NFR2 | Reliability: atomic changes, no duplicates, safe errors | `test_db::test_transaction_*`, `test_features::test_double_submit_*`, `test_hardening::test_unexpected_error_*` |
| NFR3 | Data integrity in the database | `test_db::test_database_rejects_bad_booking_values`, `test_users_with_bookings_cannot_be_hard_deleted` |
| NFR4 | Privacy and retention | `test_attendance::test_retention_*`, `test_repositories::test_anonymise_*` |
| NFR5 | Maintainability: upgrades keep data | `test_db::test_legacy_database_is_upgraded_without_losing_data` |
| NFR6 | Observability | `test_hardening::test_failed_login_is_logged`, `test_booking_is_logged` |
| NFR7 | Accessibility of charts | `test_analytics::test_bar_chart_is_accessible_svg`, `test_chart_labels_are_escaped` |

## Independent review round

After the build, two independent reviews (security, and Python correctness) read the whole
code base. They found 9 security weaknesses (the most serious: code brute force through
unlimited resends, guest-record squatting, lockout bypass with parallel requests) and 5
correctness bugs (the most serious: the migration silently dropped 7 tables). Each finding
became a failing test in `tests/test_review_fixes.py` first (20 of 22 failed), then was
fixed. That is the TDD loop applied to review findings, and good material for the
"critical evaluation" part of the presentation.

## Manual checks done

- Booked as a guest in the browser: code arrived in the server log, entering it showed
  the confirmation page with the private link.
- Seeded demo database; logged in as admin; checked Analytics (stat tiles, insights,
  charts, tables), Staff page, a student record; browser console showed **no CSP errors**.
- Restarted the server: the admin session survived (persistent secret key).
- Code linted with `ruff check --select E,F,W,B` (no findings).

## Round 6 (29 Nov 2026): database review, schema v12

`python -m pytest` runs **904 tests** in 36 files. New file (and
`test_the_demo_data_stores_every_record_keeping_time_in_utc` in `test_demo_database.py`):

| File | What it proves |
|---|---|
| `test_v12_schema.py` (22) | each v12 rule holds at the database itself: guests always linked to a record (older unlinked guests and accounts still work and still link), a booking's role is never empty and is its account's, guest bookings only by guests, a course only on students, lower-case emails, real suspension dates, cancelled event places with a time and no outcome, no-shows as foreign keys on the account's own record; the code paths that broke rules (erasure, an admin's role change, moving to another record) now keep them; student records have departments (registration, moving records, CSV import); record-keeping timestamps are UTC `...Z` in any time zone (the sign-in lockout checked in Asia/Dubai); a v11 database upgrades with every row kept or quarantined, never lost |

Existing tests changed only where they built data the new rules refuse (a raw insert
without a role, a guest without a record, no-shows for bookings that didn't exist,
timestamps written in the old formats); what each test checks is unchanged. The suite
was also run with `APP_TIMEZONE=Asia/Dubai`, so a UTC/local mix-up can't hide behind
London's zero offset in winter: the only failures there are the five tests written for
London's clock changes, as before this round.

## Rounds 4 and 5 (28-29 Nov 2026)

`python -m pytest` runs **881 tests** in 35 files (94% line coverage). New files:

| File | What it proves |
|---|---|
| `test_availability_rules.py` (16) | nothing is available until an admin sets it; rooms only in slots inside 08:00-20:00 (form and database); devices only on their collection days, 09:00-16:00; each resource page shows how its availability is set; guests follow account rules; the owner's staff record makes an admin; the quiet Admin button |
| `test_round5.py` (39) | device collection days (default none, bulk by kind, preview then cancel, database triggers, the booking page, the v11 upgrade); devices at a time (students one, overdue counts; staff three then a request; settings; approved requests can't move; undecided ones withdrawn; auto-release only for computers); extensions on collection days and never into a student's next loan; guests extend and appeal from their link and request a 4th device; suspensions appealable; welcome, lockout, password and two-step emails; admin alerts and their setting; the demo data follows every rule on every weekday; series and the waiting list can't get round the rules; the three confirmed rules (students' firm one-device limit with no request offered, *at a time* = overlapping dates, no device series) |

Tests that create devices give them every day as collection days (an autouse fixture in
`conftest.py`, the same as what the upgrade gives existing devices); tests of the "no days
until an admin sets them" rule use `@pytest.mark.no_device_days`.

## Round 3 (28 Nov 2026)

`python -m pytest` runs **825 tests** in 33 files (94% line coverage). New files:

| File | What it proves |
|---|---|
| `test_security_audit.py` (40) | walks **every route**: each of the 68 POST routes refuses a missing CSRF token for visitors, students, staff and admins; private pages send visitors to log in; admin and staff pages refuse lower roles; refused admin posts change nothing; no redirect ever leaves the site; typed text is escaped in pages and emails; CSV exports can't carry formulas; hostile input on every route never gives a server error |
| `test_demo_database.py` (35) | the seeded demo database used as it is: registration and guest booking by the directory's people, every page for every demo role, who can book what, the study-room allowance, the Requests page cleared, events hosted, open-ended loans returned, scheduled checks |
| `test_password_reset.py` (8) | forgotten-password reset: same answer for unknown addresses, code tied to the browser, rate limits, other sessions ended, lockout cleared |
| `test_admin_access.py` (43) | admin access from `ADMIN_EMAILS` only: how the list is read (and a typo stops start-up), `.env` read only at a real start-up and never over the real environment, who is an admin (linked staff only), admins keep staff access and book as staff, admins never decide their own things (service and every admin form), the last admin, alerts and retention, `flask admins`, the v9 upgrade of former admin accounts |

The `admin_emails` fixture in `conftest.py` lists Ada Admin (a linked member of staff) in
`ADMIN_EMAILS` for every test, the way `.env` does for the running app.

## Phase 1 (26 Nov 2026)

`python -m pytest` now runs **427 tests** (was 293), 93% line coverage. New files:

| File | What it proves |
|---|---|
| `test_phase1_db.py` | v3 → v4 upgrade keeps every row (synthetic and real demo database), quarantine instead of loss, fail-closed upgrade, every new constraint and trigger, append-only audit, notification status, seed repeatability, CLI tools |
| `test_phase1_identity.py` | directory-verified registration (student, staff), mismatches get nothing, no enumeration, no admin self-registration, codes expire / single use / bound to the browser, per-client limit, guest verification, linking (and not linking others), concurrent linking, legacy linking, Argon2id, clock time zone, locked identity fields |
| `test_phase1_engine.py` | error codes, restriction and policy codes, clock-change times, booking types and roles, state machine and audit, no-show counter on every path, device loans, overdue blocking, computer requests and holds, idempotent create, events, appeals, restrictions, review fixes |
| `test_phase1_pages.py` | the new pages over HTTP, server-side role checks, IDOR, idempotency keys over HTTP, HSTS, production refusal, admin audit, busy database |
| `test_phase1_concurrency.py` | real threads on separate connections (last slot, last event place, same device, same key, competing changes) and failure injection with full rollback |

Method: identity, engine, events, appeals, pages and the review fixes were written
test-first (each test seen failing first). The schema and migration were written before
their tests, which confirm them. The concurrency tests were checked by a mutation probe:
with deferred transactions and no overlap trigger they fail.

Updated earlier tests (21): they posted the old self-declared identity forms, expected 4
statuses / 5 resource types, or used 9-character form keys; one test of the old "ID
squatting" defence now checks that squatting is impossible. Full traceability:
`docs/PHASE1_REPORT.md`, section E.
