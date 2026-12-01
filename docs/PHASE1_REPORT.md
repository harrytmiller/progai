# Phase 1 report: database, verified identity, security and the central booking engine

Date: 26 Nov 2026. Baseline before Phase 1: 293 tests passing, schema version 3
(the audit and plan are in [PHASE1_PLAN.md](PHASE1_PLAN.md)). After Phase 1: **427 tests
passing, 93% line coverage, `ruff check` clean (was 35 style findings), schema version 4,
`pip-audit` found no known vulnerabilities.** Status: **complete, with the documented
deviations in section H.** Everything below was checked by running it; where something is a
deviation or not done, it says so. The registration, guest-booking (with emailed code) and
logged-in booking forms were also submitted for real in a browser against a seeded database.

## A. What was found at the start

| Area | Finding |
|---|---|
| Architecture | Flask + Jinja, SQLite with hand-written SQL in repositories, services hold the rules. Sound layering, kept. |
| Identity | No institutional directory: anyone could type any 7-digit ID and any name. Email ownership was proven with codes (kept). |
| Passwords | Werkzeug scrypt, not Argon2id. |
| Resources / bookings | 5 types, 4 statuses, no booking types, no device units, no events, no appeals. |
| Migrations | Rows that broke a new constraint were **dropped with only a log warning**: data loss on upgrade. |
| Time | "Now" was the **server's** local clock: on a UTC server every check-in and no-show would be an hour out in summer. |
| Central rules | Housekeeping wrote booking statuses directly (bypassing the rules and audit). |
| Idempotency | A missing form token skipped protection; a key was not tied to the person or the content; stored `token[:64]` but looked up the full token. |
| Audit | Booking-only, editable, and the "deleted" entry stored the person's name. |
| State machine | Allowed questionable moves (e.g. cancelled → no-show). |

## B. What was implemented

- **Schema v4** (`booking_system/schema.sql`) with the directory tables, role-specific
  identity foreign keys, resource categories and device units, booking types and 8 states,
  event attendees, appeals, an append-only audit log, a notification log with real delivery
  status, idempotency fields, migration quarantine; constraints and triggers for every
  critical invariant.
- **Safe migrations** (`db.py`): backup first; one transaction; explicit copies for renamed
  tables; backfills; rows the new rules refuse go to `migration_quarantine`; the upgrade
  **aborts** if any table has fewer rows than before (minus quarantine), if a reference
  breaks, or if overlapping/ill-typed bookings would result; newer databases are refused.
- **Verified identity** (`services/accounts.py`, `web/auth.py`, `web/public.py`): role +
  institutional ID + email must be one directory record; a code to that address proves
  ownership; name/course/department/role come from the record; same response whatever
  happened; earlier guest bookings linked on registration in one transaction.
- **Argon2id** (`passwords.py`) with configurable cost; old hashes verified and upgraded.
- **One BookingService** (`services/booking.py`) with a validation pipeline returning
  stable codes (`codes.py`), an explicit state machine (`TRANSITIONS`, `CORRECTIONS`,
  `_transition` as the single status-change point), device loans (check-out, return, days
  late, overdue blocking), computer requests (approval, holds, release), idempotent create,
  and housekeeping routed through it. Staff events (`services/events.py`) and appeals /
  restrictions (`services/appeals.py`) share its transactions and rules.
- **Institution clock** (`timeutil.py`): Europe/London from real UTC; clock-change times
  refused; UTC system timestamps shown in local time.
- **Security**: per-client code limit, HSTS over HTTPS, production configuration check,
  identity fields locked for linked accounts, every admin action audited, 503 page when the
  database is busy, refused bookings logged with their codes.
- **Pages**: registration and guest form by role + ID + email; Events; account appeal
  panel and loan states; Admin → Loans and Appeals; restriction switch; Staff → Events.
- **Tools**: `import-directory`, `link-legacy-accounts`, `create-admin` (no default admin
  password), seed that refuses production and covers every new state.

**Dependencies added:** `argon2-cffi` (Argon2id), `tzdata` (Windows has no time-zone
database). Nothing else.

**Preserved:** every page and route that existed, and every workflow except one that was
changed on purpose: registering or booking as a guest with self-declared details (any ID,
any name) is gone - it now needs a matching university record. All 293 earlier tests still
run; 21 were updated because they posted the old self-declared form, expected 4 statuses or
used short form keys, and one "ID squatting" test now checks that squatting is impossible.
Specialist equipment (GPU workstations, 3D printer, booth) still works exactly as before
(booked like a room, self check-in).

## C. Important files

| File | Change |
|---|---|
| `booking_system/schema.sql` | v4 schema, constraints, triggers |
| `booking_system/db.py` | statuses, types, migration engine (quarantine, fail closed, backfill, checks) |
| `booking_system/codes.py` (new) | error codes, HTTP statuses, `Problem` |
| `booking_system/timeutil.py` (new) | institution clock, DST rules |
| `booking_system/passwords.py` (new) | Argon2id + legacy upgrade |
| `booking_system/context.py` (new) | request id for the audit log |
| `booking_system/repositories.py` | new columns; directory, attendee, appeal, audit repositories; one definition of "blocking" |
| `booking_system/services/booking.py` | rewritten: pipeline, state machine, devices, approvals, holds, idempotency |
| `booking_system/services/events.py`, `appeals.py` (new) | events; appeals, forgiving, restrictions |
| `booking_system/services/accounts.py` | directory verification, linking, legacy linking, erasure |
| `booking_system/services/housekeeping.py`, `analytics.py`, `notifications.py` | through the service; new states counted correctly; notification types |
| `booking_system/web/*.py`, templates | new forms and pages, run_once rewrite, admin audit |
| `booking_system/__init__.py`, `errors.py` | APP_ENV, production checks, clock, HSTS, CLI, 503 |
| `seed.py` | directory, linked accounts, devices, scenarios; production refusal |
| `tests/test_phase1_*.py` (new) | 134 Phase 1 tests (db, identity, engine, pages, concurrency) |

## D. Database

**Tables (v4):** departments, institutional_students, institutional_staff, users,
resource_types, resources, booking_statuses, booking_reasons, recurring_series, bookings,
event_attendees, no_show_appeals, opening_hours, resource_hours, closures, settings,
audit_logs, notifications, notification_logs, waitlist, login_attempts, verification_codes,
form_tokens, migration_quarantine.

**Key constraints:** `users.student_number/staff_id` UNIQUE FKs + CHECKs (student number only
on student accounts, staff ID only on staff, admins neither, shown ID equals the directory
ID, verified time present exactly when linked, guests never have a password); resource
category/sub-type copied from the type by a composite FK; device number UNIQUE per sub-type
and required for devices; bookings: guest snapshot all-or-nothing, event capacity only and
always on events, device fields only on device types, returned ⇔ actual return time,
pending/released only on computer requests, hold only while pending/released, staff types
never for students, idempotency key UNIQUE; triggers: no overlap (half-open, cancelled and
released don't count), type must suit category, event capacity ≤ room and ≥ sign-ups,
attendees only on staff events and only real directory students, never above capacity;
partial unique index: one checkout per device; audit log append-only.

**Indexes:** checked with `EXPLAIN QUERY PLAN` on the seeded database; every hot query uses
an index (overlap, person clash, directory match, identity, idempotency key, holds,
outstanding checkout, event places, pending appeal, audit by target, guest history,
devices by category).

**Migration sequence:** v1 → v4 and v3 → v4 both go through `_rebuild` + `_backfill_v4`.
Tested on a synthetic v3 database, on the real seeded demo database (2,589 bookings, 163
users, 2,636 events, 51 emails: identical counts after, 0 quarantined, 0 broken references),
on a database with a row v4 refuses (quarantined), and on one where refusing would break
references (upgrade aborted, database unchanged).

**Rollback:** a backup `bookings.db.bak-v3` is written before upgrading. To roll back, stop
the server and copy it back over `bookings.db` (and run the v3 code). Irreversible by design:
the names cut out of old "deleted" audit entries.

**Seed:** deterministic; refuses `APP_ENV=production`; only creates a database that doesn't
exist (or `--reset`); directory inserts never overwrite; covers registered and unregistered
directory people, a restricted person, several courses and departments, inactive resources,
every category, every status, guest bookings ready to link, events with sign-ups (one full),
and a pending appeal. Its no-show counters equal the real no-shows (tested).

## E. Requirements traceability

Status: **PASS** = implemented and verified by tests; **DEVIATION** = the underlying need
is met and tested, but not in the form the specification describes (reasons in H);
**PARTIAL** = part done, rest listed in H.

| Requirement | Where | Verified by | Status |
|---|---|---|---|
| 3.1/3.2 Directory tables, IDs as text | schema.sql | `test_student_numbers_keep_leading_zeros`, upgrade tests | PASS |
| 3.3 Users: role-specific FKs, one account per identity, no public admin | schema.sql, accounts.py | `test_directory_link_must_match_role`, `test_one_account_per_directory_identity`, `test_role_cannot_be_chosen_as_admin` | PASS |
| 3.4 Categories, sub-types, numbered devices, JSON attributes, hours | schema.sql, db.py | `test_device_units_are_unique_and_numbered`, `test_resource_category_always_matches_its_type` | DEVIATION (two extra categories, see H; opening hours are the `resource_hours` table, not JSON) |
| 3.5 Bookings: types, states, idempotency key, guest snapshot, returns, holds, event capacity | schema.sql | `test_booking_field_rules`, `test_booking_type_must_suit_the_resource`, `test_released_bookings_do_not_hold_the_resource` | DEVIATION (guests keep a user record; see H) |
| 3.6 Event attendees, capacity under concurrency, re-registration reuses the row | schema.sql, events.py | `test_event_capacity_is_enforced_by_the_database`, `test_signing_up_again_reuses_the_record`, `test_last_event_place_goes_to_exactly_one_student` | PASS |
| 3.7 Appeals, admin-only review | appeals.py | `test_appeal_approval_…`, `test_rejected_appeal_changes_nothing`, `test_appeal_from_account_and_decision_by_admin` | PASS |
| 3.8 Append-only, privacy-conscious audit with request id | schema.sql, repositories.py | `test_audit_log_is_append_only`, `test_audit_rows_record_role_and_request`, `test_admin_actions_are_audited` | PASS |
| 3.9 Notification log with true delivery state | schema.sql, mail.py | `test_notification_status_matches_delivery`, outbox tests | PASS |
| 4 Migrations preserve data, fail closed, backups | db.py | 6 upgrade tests in `test_phase1_db.py` | PASS |
| 4 Seed: deterministic, idempotent, never production | seed.py | `test_seed_is_repeatable_and_consistent`, `test_seed_refuses_production` | PASS |
| 5.1 Log In next to Register | base.html | `test_logged_out_menu_has_a_login_link` | PASS |
| 5.2 Directory-verified registration, email proof, derived name/role, no enumeration | accounts.py, auth.py | 15 tests in `test_phase1_identity.py` | PASS |
| 5.3 Argon2id, salts, configurable cost, no truncation, legacy upgrade | passwords.py | 3 password tests | PASS |
| 5.4 Guest booking verified against the directory | public.py, accounts.py | 5 guest tests | PASS |
| 5.5 Logged-in bookings never ask for identity | public.py | `test_posted_name_and_role_fields_are_ignored`, route tests | PASS |
| 5.6 Guest history linked atomically, only matching identity | accounts.py | `test_registration_links_earlier_guest_bookings`, `test_other_peoples_guest_bookings_are_not_linked`, `test_concurrent_registrations_link_once`, `test_failed_linking_keeps_the_guest_record_and_the_code` | PASS |
| 6 Server-side roles, IDOR, CSRF, rate limits, headers, secrets, no CORS | web/, permissions.py, `__init__.py` | `test_students_cannot_call_staff_or_admin_actions`, `test_people_cannot_act_on_other_peoples_bookings`, `test_too_many_codes_from_one_client`, `test_hsts_only_over_https`, `test_production_refuses_demo_settings` | PASS |
| 7 One BookingService for every booking change | services/ | housekeeping/admin/seed use it; `test_no_show_counter_follows_every_path` | PASS |
| 8 Validation pipeline with stable codes | booking.py, codes.py | `test_every_rule_has_a_stable_code`, `test_restriction_and_policy_codes` | PASS |
| 9 Explicit state machine, no skipping steps | booking.py | 5 state-machine tests, `test_admin_edit_cannot_skip_the_loan_steps` | PASS |
| 10 Atomic transactions, rollback | db.py, services | 7 failure-injection tests | PASS |
| 10.2 Race-safe (real threads, separate connections) | db.py | 8 concurrency tests; a mutation probe with weak locking makes them fail | PASS |
| 10.3 Half-open intervals, UTC/local, DST | repositories.py, timeutil.py | `test_half_open_intervals_allow_back_to_back`, `test_clock_change_times_are_invalid`, `test_clock_uses_the_institution_time_zone_not_the_server` | DEVIATION (bookings stored as local wall-clock; see H) |
| 11 Idempotency bound to actor and payload | web/`__init__.py`, booking.py | 3 HTTP tests, 3 concurrency tests, service test | PASS |
| 12 Structured errors, codes, request id, safe pages | errors.py, codes.py | busy-database test, audit request-id test, existing error-page tests | PARTIAL (no JSON API exists, so codes are used in logs, audit and tests; pages use redirects) |
| 13 Indexes on real queries | schema.sql | `EXPLAIN QUERY PLAN` (section D) | PASS |
| 14 Tests (db, identity, linking, validation, rollback, concurrency, security, regression) | tests/ | 427 passing | PASS |
| Restriction applies as guest too | booking.py | `test_restricted_identity_cannot_book_as_a_guest`, `test_admin_restricts_a_record` | PASS |

## F. Test evidence (commands actually run)

```
python -m pytest                       427 passed, 0 failed, 0 skipped (93% coverage, ~90 s)
ruff check .                           All checks passed!
pip-audit -r requirements.txt          No known vulnerabilities found
```
Concurrency: exactly one of 8 simultaneous bookings wins (others BOOKING_CONFLICT); 6
retries with one key make one booking; 4 different payloads with one key make one booking
(others IDEMPOTENCY_CONFLICT); 8 students racing for 1 event place: 1 succeeds; two loans of
one camera collected at once: 1 succeeds (DEVICE_UNAVAILABLE); one loan checked out 4 times
at once: 1 transition audited; cancel vs reschedule: consistent final state; hold expiry vs
approval: released once; 3 parallel housekeeping runs: one no-show counted. Making
transactions deferred and dropping the overlap trigger makes the first test fail ("database
is locked" crashes), so the tests do exercise real overlap.
Rollback: failures injected in the audit write, notification, waitlist offer, no-show
counter, event sign-up, admin move and account linking all left the database unchanged.
Method note: the schema/migration stage was written before its tests (those tests confirm
it); identity, engine, events, appeals, pages and the review fixes were written test-first
(each new test was seen failing before the code existed).

## G. Security assessment

Found and fixed in the review passes (each with a test first): admins could set loan
states by hand; an approved computer request could be moved without re-approval; analytics
counted released requests as used time; erasure left the no-show count, the event sign-up
name/email and (on hard delete) appeals; staff saw attendance buttons on loans; admin
actions weren't audited (closures were audited outside their transaction); a busy database
gave a 500; staff IDs like S800001 were refused where the old 7-digit rule remained.

Also fixed: free-typed identities (directory match + email proof); ID squatting (impossible
now); role escalation through forms or admin edits of linked identities; scrypt → Argon2id;
server-clock time-zone bug; idempotency key bypass and cross-user replay; unaudited admin
actions; personal data in the audit log; restricted people booking as guests; admins
setting loan states by hand; dropped rows on upgrade.

Remaining risks: one-time codes are stored as SHA-256 of email + code (6 digits) - with
read access to the database during the 15-minute lifetime they could be brute-forced
(keyed hashing would fix it); response time differs slightly when a code is sent; the
directory is a local copy with no sync from the university's system; SQLite allows one
writer at a time. Rate limits are per client IP: behind a reverse proxy set
`TRUST_PROXY_HOPS` (tested), otherwise every visitor shares the proxy's address and the
per-client code limit becomes site-wide.

Production requirements (enforced at start-up when `APP_ENV=production`): `SECRET_KEY`,
`BASE_URL`, `MAIL_BACKEND=smtp`, `SESSION_COOKIE_SECURE=1`; serve over HTTPS behind a WSGI
server; schedule housekeeping; load the directory with `import-directory`; create admins
with `create-admin`; never run `seed.py`.

## H. Deviations, open decisions and limitations

- **Guests keep a user record** (`is_guest = 1`, no password) instead of `bookings.user_id`
  being NULL. The spec allows keeping a valid existing design; this one gives the same
  guarantees (snapshot kept on each booking, atomic linking, no orphans) without changing
  every query. Linking = the verified guest record becomes the account.
- **Bookings are stored as local date + HH:MM** in `INSTITUTION_TZ`, not UTC instants.
  Future local events should not move if clock rules change; system timestamps are UTC; the
  clock-change hours are refused.
- **Two extra categories:** `support_session` (academic support appointments) and
  `specialist_equipment` (GPU workstations, 3D printer, booth: used in place with self
  check-in). Forcing them into the spec's three categories would have changed how existing
  resources work.
- **Assumed policies, made explicit:** computers need approval and are held until the
  booking starts; days late = calendar days after the due date, recorded only; an approved
  appeal uses the existing "forgive no-shows" action and lifts a manual restriction; staff
  events are for students with a verified record. Each is one place in the code to change.
- **Not done:** a JSON API (none existed, none was invented); multi-day device loans (the
  booking model is one day); sign-ups for guests without an account; a real directory feed
  (SSO / HR / student-records integration, see FUTURE_WORK.md); email delivery credentials
  (console in development).
- **Windows path length:** in very deep folders Windows can't load Argon2's compiled module;
  keep the project in a short path.

## I. Developer handover

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
# configuration: see README "Configuration" (APP_ENV, SECRET_KEY, BASE_URL, MAIL_BACKEND ...)
python run.py                      # creates or upgrades the database (backup first)
python seed.py --reset             # development demo data only
flask --app run import-directory students.csv --role student   # real directory (production)
flask --app run create-admin --email admin@uni.example --name "Name"
python -m pytest                   # 427 tests
ruff check .                       # lint
```
Verify: log in as `student@uni.ac.uk`; register as student 1000002 /
priya.shah@uni.ac.uk (code in the console or Admin → Outbox) and see her two guest bookings;
as admin open Loans (pending laptop request, overdue camera) and Appeals.
