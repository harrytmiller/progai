# What changed after the code review, and why

This maps each finding from the review (`review/REVIEW.md`) to the change, the files, and
the tests that prove it. Every bug was first reproduced by a failing "probe" test; each
probe now has a permanent regression test. Read this before Q&A: for every change you should
be able to say **what the problem was, why it mattered, and how you know it's fixed**.

## Summary

| Area | Before | After | Tests |
|---|---|---|---|
| Analytics | none in this version | dashboard: 5 headline numbers, insights, 7 charts with tables and CSV | `test_analytics.py` (20) |
| Login | no login link anywhere | "Log in" in the menu and home page | `test_auth.py::test_logged_out_menu_has_a_login_link` |
| No-shows | never recorded; viewing admin pages marked everyone "Completed" | check-in, automatic no-shows, 3-in-30-days pause, forgive/exempt | `test_attendance.py` (26) |
| Concurrency | two people could book the last slot | `BEGIN IMMEDIATE` + DB trigger; race test: one wins | `test_db.py::test_simultaneous_bookings_...` |
| Transactions | each SQL statement committed alone; admin edit half-applied | services own transactions; nested savepoints | `test_db.py`, `test_attendance.py::test_admin_edit_is_all_or_nothing` |
| Duplicate submits | only caught by luck | one-time form tokens + button disabling | `test_features.py::test_double_submit_...` |
| Validation | times compared as text ("10:00-120:00" accepted) | `BookingRequest` validates itself; times compared in minutes | `test_hardening.py` |
| DB constraints | text CHECKs only; cascading deletes wiped history | format/date CHECKs, overlap triggers, RESTRICT, unique closures, new indexes, migrations | `test_db.py` (23) |
| Errors and logging | no logging; DB errors gave 500 + debugger | rotating log with request reference; friendly 400-500 pages; debug off | `test_hardening.py` |
| XSS | names inside `onclick="confirm('...')"` ran as code | no inline JS at all; strict CSP | `test_hardening.py::test_no_inline_javascript_anywhere` |
| CSV injection | `=HYPERLINK(...)` exported raw | cells neutralised | `test_hardening.py::test_csv_*` |
| Guests | anyone with an email + ID could book as or take over a guest | returning guests and registration confirmed by emailed code | `test_auth.py` |
| Enumeration | "an account already uses that email" | same response for every case; the email tells the owner | `test_auth.py::test_*reveals_nothing`, `*_same_response` |
| Brute force | unlimited attempts | lockout per email and per IP (DB-backed) | `test_auth.py::test_account_locks_*` |
| Sessions | random key each start; password change kept others logged in | persistent key; `session_version`; 8 h lifetime | `test_auth.py`, `test_hardening.py` |
| MFA | none | optional TOTP, can be required for admins | `test_auth.py::test_totp_*`, `test_mfa_*` |
| Staff role | only meant "skip all limits" | own limits, department attendance, recurring bookings, department analytics | `test_staff_admin.py` |
| Student records | role dropdown + hard delete | record page: stats, history, suspend, forgive, exempt, edit, anonymise | `test_staff_admin.py` |
| Booking changes | no status rules; re-activation skipped checks | transition table; full re-check; changes notified | `test_attendance.py` |
| Events / audit | none | `booking_events` for every change (survives deletion); Activity page | `test_attendance.py::test_every_change_is_recorded` |
| Notifications | none; guest link only on screen | in-app notifications + email outbox (console/SMTP, retries) | `test_features.py` |
| Closures | count only; duplicates; past dates; bad id = 500 | part-day closures; cancel + notify affected; validated | `test_features.py` |
| Resource hours | campus hours only | per-resource weekly hours override | `test_features.py::test_resource_hours_*` |
| Waiting list | none | join when full; auto-booked for the first eligible person | `test_features.py::test_waitlist*` |
| Recurring | none | weekly/fortnightly series; clashes skipped and reported; cancel rest | `test_features.py::test_*series*` |
| Data retention | none | anonymise people inactive for 2 years; purge old security data | `test_attendance.py::test_retention_*` |
| Housekeeping | marked Completed on a GET | idempotent job: CLI command + at most every 5 min | `test_attendance.py::test_housekeeping_*` |
| Seed | 61 s; weak demo passwords | ~5 s (one transaction); policy-compliant passwords; staff account; demo data for every feature | manual |

## The important ideas (for the presentation)

**1. The check-then-insert race.** Before, the service ran `SELECT` (is it free?) then
`INSERT` as separate statements. Two requests could both see "free" and both insert. Now
`db.transaction()` starts `BEGIN IMMEDIATE`, which takes SQLite's write lock *before*
checking, so the second request waits and then sees the first booking. A trigger in
`schema.sql` refuses overlapping rows as a last line of defence. Proof: a test runs two
threads that both pass the check before inserting; exactly one booking exists afterwards.

**2. Unit of work.** Repositories no longer commit. A service method opens one transaction,
does every step (check, insert, audit event, notification, outbox email) and commits once,
or rolls everything back. Nested calls become `SAVEPOINT`s, so services can call each other.

**3. Defence in depth for data quality.** Input is validated in `validation.py`,
re-validated when a `BookingRequest` is built, checked against business rules in the
service, and finally constrained by the database (CHECKs, triggers, foreign keys). The old
"10:00-120:00" bug passed the first three layers' predecessors because times were compared
as text ("120:00" < "21:00").

**4. No-shows and fairness.** Check-in proves attendance. Housekeeping turns "no check-in
by start + 15 min" into a No-show and notifies the person. 3 no-shows in 30 days pauses
booking until the oldest falls out of the window. Admins can forgive past no-shows or
exempt someone (e.g. an agreed accessibility need): an ethical safeguard against an
automated rule.

**5. Privacy by design.** Deleting an account anonymises it: personal data is erased but
anonymous history remains, so analytics don't change retrospectively. Analytics show counts
only. Inactive accounts are anonymised after two years. Guests prove they own an email
before their record is reused.

**6. Transactional outbox.** Emails are rows in `emails`, written in the same transaction
as the change. They are delivered after the request (or by housekeeping), with retries.
So a failed booking never sends a "confirmed" email, and a mail-server outage never loses
or blocks a booking.

## Second round: independent review of the new code

| Finding | Fix | Test (`test_review_fixes.py`) |
|---|---|---|
| Migration dropped 7 tables (events, notifications, waitlist...) | copy every shared table, parents first; version bump in the same transaction | `test_migration_keeps_rows_in_every_table` |
| Finished / no-show bookings could be moved | only confirmed, not-started bookings can be rescheduled | `test_started_or_finished_bookings_cannot_be_moved` |
| Erasure could re-book the person from their own waiting list | anonymise first (leaves the list), then cancel | `test_erasure_does_not_rebook_*` |
| A finished cancelled booking could be reinstated | must not have ended | `test_finished_cancelled_booking_cannot_be_reinstated` |
| Emails kept personal data after erasure | erasure deletes them; sent emails purged after 90 days | `test_erasure_removes_their_emails` |
| Overlapping closures subtracted twice | merge intervals | `test_overlapping_part_day_closures_are_counted_once` |
| N+1 queries (analytics ~70k queries for a year; booking search) | load hours, closures, bookings once | `test_analytics_queries_do_not_grow_*` |
| Check-in allowed at 09:00 but marked no-show at 09:00 | same boundary in both | `test_checking_in_at_the_last_allowed_minute_*` |
| Code used up even when the booking then failed | used in the same transaction as the action | `test_a_code_is_only_used_up_*` |
| Unlimited resends allowed brute-forcing codes | 3 per address per 15 min (same for registered addresses) | `test_codes_are_rate_limited_*`, `test_resend_limit_*` |
| Parallel guesses could exceed 5 | atomic `UPDATE ... WHERE attempts < 5` before checking | `test_attempt_reservation_is_atomic`, `test_every_guess_counts_*` |
| Unverified guest records could block someone's registration | every guest booking needs a code; a verified owner takes back a squatted ID | `test_every_guest_booking_needs_*`, `test_a_verified_owner_wins_*` |
| Parallel logins bypassed the lockout | lockout check + failure recorded in one transaction | `test_lockout_holds_under_parallel_requests` |
| Host header could poison email links | `BASE_URL` setting | `test_email_links_use_the_configured_address_*` |
| Login timing revealed unknown emails | dummy hash check | `test_unknown_email_still_runs_a_password_check` |
| Logout didn't end copied sessions | logout bumps `session_version` | `test_logging_out_ends_every_session` |
| MFA could be set up from a hijacked session | password required | `test_setting_up_mfa_needs_the_password` |
| Password hash stored in the cookie while registering | kept in the database with the code | `test_pending_registration_keeps_*` |
| A code could complete a *different* browser's pending registration/booking for the same email | a random nonce in both the session and the stored details must match | `test_a_code_only_completes_*`, `test_a_guest_code_only_confirms_*` |
| A correct password reset the lockout before the two-step code | success only after the code | `test_the_two_step_code_is_rate_limited_too` |
| Demo data seeded days early aged into a lock-out for the demo student | seed keeps the demo student below the limit; "reseed before presenting" | manual simulation |

## Files

New: `security.py`, `permissions.py`, `charts.py`, `errors.py`, `services/` (package:
`booking.py`, `accounts.py`, `analytics.py`, `housekeeping.py`, `notifications.py`, `mail.py`),
`web/staff.py`, `static/app.js`, 13 templates, `wsgi.py`, `pytest.ini`, 7 test files,
`tests/fixtures/legacy_schema_v1.sql` (to test the migration).

Rewritten: `schema.sql`, `db.py`, `repositories.py`, `validation.py`, `__init__.py`, all of
`web/`, most templates, `seed.py`, `README.md`.

Old databases are upgraded automatically on start (a backup `bookings.db.bak-v0` is made
first), but the simplest path is `python seed.py --reset`.
