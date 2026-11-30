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

## Test-driven development: evidence

1. The review wrote **16 probe tests** (kept in `review/test_zz_review_probes.py`) that *passed while each bug existed* (race,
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
| FR14 | Waiting list | `test_features::test_waitlist*`, `test_cannot_join_waitlist_*` |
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
