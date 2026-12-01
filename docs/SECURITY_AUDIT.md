# Security audit (Phases 2-4, updated in round 3)

The method follows directive section 21: assume every claim is wrong until a test shows
otherwise, attack the system from outside, and fix each defect at its root with a
regression test. The results are in `tests/test_phase4_adversarial.py` (42 tests), and the
defects found are in the register in `docs/IMPLEMENTATION_REPORT.md`. A passing audit is
evidence about the attacks tried. It does not guarantee the absence of other defects.

## Role permission matrix (verified behaviour)

Enforced server-side in `BookingService._type_problems` (what may be booked, from the
*booker's* account or verified identity, never from the form) and `permissions.py`
(which pages and actions). "Guest" means a verified guest: ID and email matched the
record, and the emailed code was confirmed.

Admin is not a stored role (round 3): an admin is a member of staff whose email is listed in
`ADMIN_EMAILS`, on an account linked to their staff record (`permissions.is_admin`). The
Admin column is therefore "staff, plus the admin pages".

| Action | Student | Student guest | Staff | Staff guest | Admin |
|---|---|---|---|---|---|
| Book a study room | ✅ | ✅ | ❌ | ❌ | ❌ (staff rules); books *for* students from the admin pages |
| Book a lab / classroom (`staff_private`, `staff_event`) | ❌ | ❌ | ✅ | ✅ private only (events need an account) | ✅ as staff |
| Choose a booking type in the form | ❌ (refused) | ❌ | ✅ | ✅ | ✅ as staff |
| Book a device; request a computer | ✅ | ✅ | ✅ | ✅ | ✅ as staff (another admin approves) |
| Decide, edit, hold, excuse or forgive **their own** booking, request, extension, appeal or account; record their own attendance | ❌ | ❌ | ❌ | ❌ | ❌ another admin must |
| Take an event place | ✅ (account with a record) | ❌ (needs an account) | ❌ | ❌ | ❌ |
| Book while restricted or suspended | ❌ | ❌ | ❌ | ❌ | ❌ on someone's behalf |
| Overlapping room booking / event place for the same identity | ❌ | ❌ | ❌ | ❌ | ❌ |
| See or cancel or move another person's booking | ❌ (404 / refused) | ❌ (token-scoped) | ❌ (own events: attendee list only) | ❌ | ✅ |
| Download another person's calendar file | ❌ 404 | ❌ | ❌ | ❌ | n/a |
| Mark event attendance | ❌ 403 | ❌ | ✅ own events, after the end | ✅ | ✅ |
| Approve / decline computer requests, hold / release devices | ❌ 403 | ❌ | ❌ 403 | ❌ | ✅ |
| Closures, hours, resources, settings, records, appeals decisions, scheduled checks | ❌ 403 | ❌ | ❌ 403 | ❌ | ✅ |
| Analytics | ❌ | ❌ | department only | ❌ | ✅ all |

**One owner per rule.** `permissions.py` holds the rules that pages and services both
need: `is_admin` (the only source of admin access), `can` / `permissions_of` (a staff
account's permissions plus the admin ones when `is_admin`), `role_can(role, "book")` (which
`BookingService._type_problems` asks), `can_record_attendance` (used by the staff
attendance page, `BookingService.mark_attendance` and `EventService.mark_attendance`; nobody
records their own) and `can_manage_resource_bookings`. The database triggers still guard
the invariants that must never break (overlaps, the append-only audit log, and a CHECK
that allows only `student` and `staff` as stored roles).

Tests: `test_phase2_permissions.py` (16), `test_phase4_adversarial.py`
(`test_students_and_staff_cannot_post_to_admin_actions` × 10 routes,
`test_a_student_cannot_choose_a_staff_booking_type`, `test_admins_book_under_staff_rules_so_not_study_rooms`,
`test_another_users_booking_id_gets_nothing`, `test_a_student_cannot_mark_event_attendance`),
`test_phase4_notifications.py::test_calendar_downloads_are_for_the_booker_only`,
`test_phase2_lifecycle.py::test_restricted_students_cannot_join_events`.

## Adversarial attempts (directive 21) and results

| Attempt | Result | Test |
|---|---|---|
| Direct POSTs to admin actions as a student and as staff | 403, nothing changed | `test_students_and_staff_cannot_post_to_admin_actions` |
| Modified role payloads (staff type, lab, `role=staff`) | refused; the booking is stored as the student's | `test_a_student_cannot_choose_a_staff_booking_type` |
| Another user's booking ID (cancel, move, check in, calendar) | 404 / refused, booking unchanged | `test_another_users_booking_id_gets_nothing` |
| Guest identity switching (someone else's ID, or a mismatched email) | refused, without revealing who exists | `test_phase1_identity.py` |
| Concurrent bookings, devices, computer requests, event places | exactly one wins | `test_phase1_concurrency.py`, `test_phase4_integrity.py` |
| Repeated idempotency keys (same or different payload) | one booking, or IDEMPOTENCY_CONFLICT | `test_phase1_concurrency.py` |
| Stale approvals (approved twice, withdrawn, time passed) | refused | `test_a_stale_approval_is_refused` |
| Duplicate event registration | BOOKING_CONFLICT | `test_phase1_engine.py` |
| Invalid state transitions (e.g. to Returned by hand, reinstating a cancellation) | INVALID_STATUS_TRANSITION | `test_refused_requests_do_not_change_status`, `test_phase2_lifecycle.py` |
| Concurrent closures; booking racing a closure | one closure; nothing confirmed on the closed day | `test_simultaneous_closures_of_one_resource_add_one`, `test_a_booking_racing_a_closure_never_survives_on_a_closed_day` |
| Repeated no-show actions | counted once | `test_phase2_lifecycle.py`, `test_phase1_concurrency.py` |
| Repeated or conflicting appeal decisions | first decision stands | `test_repeated_appeal_decisions_do_not_flip_the_outcome` |
| Malformed dates, times, durations, people, SQL-like IDs | refused cleanly (no 5xx, no row) | `test_malformed_booking_input_is_refused_cleanly` × 10 |
| Invalid capacities (event places, resources) | refused cleanly | `test_invalid_event_capacity_is_refused`, `test_invalid_resource_values_are_refused` |
| Malformed admin filter query strings | page still renders, filter ignored | `test_malformed_admin_filters_never_error` |
| Unauthorised calendar downloads | 404; pending or declined requests have no file | `test_phase4_notifications.py` |
| HTML in user text (event titles, in pages and emails) | escaped | `test_emails_have_escaped_html_and_text_parts`; Jinja autoescape |
| Reading another booking's private link from an email | found (D19), fixed: only the owner gets it | `test_an_event_place_email_never_carries_the_hosts_private_link` |

## Round 5 audit: findings and fixes

Method: the round 3 route-walking tests (they cover the new routes automatically: the
device-days form, the guest extension and appeal links), a real browser-style run over HTTP
against `python run.py` on a freshly seeded database (register the owner's admin account
with the console code, log in, lock out), and a read of every rule a request could skip.

| Finding | Risk | Fix |
|---|---|---|
| A recurring series could book devices with no loan rules (devices at a time, requests) | a member of staff could hold any number of devices | devices can't be booked as a series |
| The waiting list accepted resources the person could never book (a student waiting for a lab, a device, over an allowance) | false hope; the list filling with entries that would never be offered | joining runs the booking rules; the only problem allowed is that the time is taken |
| A requested loan extension wasn't checked against the desk hours or collection days | a loan "returned" at 22:00 on a Sunday | the return moment is checked when asked for and again when approved |
| An approved request (computer, extra study-room time, 4th device) could be moved by the person to any time | the approval bypassed for a different time | moving it is refused; a new time is a new request |
| With auto-release on, housekeeping tried to release study-room requests (a status only devices have) | the whole scheduled run failed every time | only computer requests are released; the others are declined at their start |
| Nobody was told about a lockout, a password change from the account page, or two-step sign-in being turned on or off | an attacker's change goes unnoticed | each is emailed to the account's address (lockouts at most once a day; unknown addresses get nothing, so there is no enumeration) |
| An admin's account suspension was applied outside a service, with no audit through the service and no appeal | inconsistent records; no remedy for a mistake | `AppealService.suspend` / `unsuspend` (audited, emailed, never on yourself); suspensions can be appealed |

## Round 3 audit: findings and fixes

Method: tests that walk **every route** the app has (`tests/test_security_audit.py`), so a
new route can't be added without CSRF protection or the right access check; hostile input
on every route for every kind of visitor; the demo directory people end to end
(`tests/test_demo_database.py`); and the new admin model (`tests/test_admin_access.py`).

| Finding | Fix | Test |
|---|---|---|
| Open redirect: a tab or other control character in `next` (login) or `back` (admin forms) could send the browser to another site | `safe_redirect_target` accepts only this site's own paths | `test_login_never_redirects_off_site`, `test_admin_actions_never_redirect_off_site` |
| A non-number in `request_extra` on *Book a space* gave a server error | refused cleanly | `test_hostile_input_never_causes_a_server_error` |
| A huge page number, or a number beyond SQLite's range, gave a server error | page numbers clamped; `parse_int` refuses out-of-range numbers | `test_numbers_beyond_the_database_range_are_refused` |
| "Keep at least one admin" was checked outside the write lock: two admins removing each other at once could leave none | checked inside the same transaction as the removal | `test_the_last_admin_can_never_be_removed`, `test_with_two_admins_one_may_leave` |
| The generated secret key file could be readable by other users | created with mode 0600 | `test_a_generated_secret_key_is_private` |
| A line break in an event title reached an email subject (header injection) | subjects are collapsed to one line | `test_a_line_break_in_a_title_never_reaches_an_email_header` |
| Admin access was a stored role that the admin pages could grant | admin access comes only from `ADMIN_EMAILS` (the `.env` file) for staff accounts linked to their staff record; the database refuses an `admin` role; a malformed list stops the app starting; removing an address ends access at the next request; tests never read `.env` | `test_admin_access.py` (settings, who is an admin, website) |
| Self-dealing once admins book as staff: approving their own request or extension, deciding their own appeal, editing their own booking with admin overrides, booking for themselves without limits, suspending, restricting, forgiving or exempting themselves | one guard on every admin form (`web/admin/shared.py`, `_own_target`) and the same rule in the services (`refuse_own`) | `test_admin_access.py` ("never your own things") |
| Staff could record their own attendance on their department's resources (so a no-show could be waved away) | nobody records whether they came to their own booking; the staff page says someone else records it | `test_nobody_records_whether_they_came_to_their_own_booking` |
| A page link, a social-preview image URL and two redirects were built from the request's Host header, which a client controls | they use `APP_BASE_URL` or a path on this site | `test_a_spoofed_host_header_never_reaches_links_or_redirects` |
| No way back from a forgotten password | reset by emailed code: same answer whether or not the address has an account, code tied to the browser that asked, rate-limited, ends other sessions, clears a lockout | `test_password_reset.py` (8) |

Checked and already sound: CSRF on every POST route (68), every admin route refuses
students and staff, refused admin posts change nothing, typed text is escaped in pages and
emails, CSV exports neutralise formulas, analytics ranges are capped at a year.

## Other controls checked

* **CSRF** on every POST, and a one-time form token on booking creation
  (`test_hardening.py`).
* **Content-Security-Policy**, `X-Frame-Options: DENY`, `nosniff`, a referrer policy, and
  `no-store` for signed-in pages (`booking_system/__init__.py`).
* **SQL**: parameterised throughout. User text never reaches SQL as code, and sort orders
  come from an allow-list (`BOOKING_ORDERS`).
* **Secrets**: none in code. SMTP credentials come from the environment, and production
  refuses to start with demo settings.
* **Dependencies**: `pip-audit -r requirements.txt` → *No known vulnerabilities found*
  (run 28 Nov 2026, with `python-dotenv` added).
* **Settings file**: `.env` is read only at a real start-up, never overrides the real
  environment, is in `.gitignore`, and `.env.example` holds no secrets.
* **Audit log**: append-only, enforced by triggers. It covers status changes (from, to,
  reason), holds, releases, closures and hours changes (with the bookings cancelled),
  restrictions, appeals, attendance and scheduled runs started by an admin.

* **Health endpoint** (`/healthz`): counts and timestamps only, no addresses or names
  (`test_health_shows_late_checks_and_delayed_email_without_personal_data`).
* **Exports**: formula-looking cells are neutralised (`safe_csv_cell`), files are streamed,
  and one export is capped at 50,000 rows
  (`test_exports_are_streamed_and_formulas_neutralised`,
  `test_an_export_over_the_cap_asks_for_a_narrower_range`).

## Known limitations (not defects)

* No single sign-on; identity relies on the directory match plus an email code.
* A booking's private link (manage token) works for anyone who has it, as intended for
  guests. It is 128-bit random and only emailed to the booking's owner; people with an
  event place get the login-protected event link instead (D19).
* Failed logins and wrong codes are counted in the database (`login_attempts`,
  `verification_codes`), so every worker shares the counts. Behind a proxy, set
  `TRUST_PROXY_HOPS` correctly, or every client looks like the proxy.
