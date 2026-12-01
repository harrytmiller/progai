# Phase 1: audit findings and implementation plan

Written before any Phase 1 change. Baseline on 25 Nov 2026: `pytest` 293 passed;
`ruff check` 35 style findings (import order, `dict()` calls), none of them errors.
The project is not a Git repository; a full backup was taken
(`../campus_booking_before_phase1.zip`).

## 1. What exists (evidence from the code)

| Area | Current implementation |
|---|---|
| Stack | Flask 3 + Jinja, SQLite via `sqlite3` with hand-written SQL, pytest. No ORM. |
| Layers | `web/*` routes -> `services/*` (BookingService, AccountService, Housekeeping) -> `repositories.py` (SQL only) -> `schema.sql` (constraints, triggers) |
| Migrations | `PRAGMA user_version` (v3); `_rebuild` copies every shared table into the new schema after a backup |
| Users | One `users` table holds students, staff, admins **and guests** (`is_guest=1`, no password). Self-registration creates students only, with a name/ID/email the applicant types in |
| Identity | Email ownership is proven by an emailed one-time code (hashed, 15 min, 5 guesses, 3 sends per 15 min, bound to the browser by a nonce). There is **no institutional directory**: any 7-digit ID and any name are accepted |
| Passwords | Werkzeug `generate_password_hash` (scrypt by default) |
| Resources | 5 types (Study room, Computer lab, Specialist equipment, Academic support session, Group-work space); campus hours + per-resource hours + closures |
| Bookings | `booking_date` + local `HH:MM` start/end; statuses Confirmed, Cancelled, Completed, No-show; trigger refuses overlapping active bookings; waiting list; recurring series (staff) |
| Concurrency | Every write is `BEGIN IMMEDIATE` (SQLite's single writer lock), so the final check and the insert are atomic; DB trigger as last line of defence; a thread-based race test exists |
| Idempotency | `form_tokens` (one-time token per rendered form -> result URL), recorded in the same transaction as the booking |
| Audit | `booking_events` (booking-only, free-text details) |
| Email | `emails` table used as a transactional outbox; delivered after the request commits |
| No-shows | Housekeeping marks no-shows after start + grace; 3 in 30 days pauses booking (computed per user); admin reset / exemption / suspension |

## 2. Requirement classification

| Spec | Requirement | Status before Phase 1 |
|---|---|---|
| 3.1/3.2 | Institutional student and staff directories | Missing |
| 3.3 | Users with verified institutional identity, role-specific FKs | Missing (free-typed University ID, no directory link) |
| 3.4 | Resource categories, sub-types, numbered devices, attributes JSON | Partially (types exist; no category, no device units) |
| 3.5 | Booking types, extended statuses, idempotency key, guest snapshot, device return fields, holds, event capacity | Partially (4 statuses, no types) |
| 3.6 | Event attendees with capacity under concurrency | Missing |
| 3.7 | No-show appeals | Missing (admins can reset or exempt manually) |
| 3.8 | General append-only audit log with JSON metadata | Partially (`booking_events`, booking-only, mutable) |
| 3.9 | Notification log with true delivery state | Implemented (outbox with `sent_at`); needs type + status columns |
| 4 | Forward migrations preserving data | Implemented, but rows that break new constraints are **dropped with only a log warning** -> Incorrect (must quarantine, not delete) |
| 4 | Idempotent, environment-separated seed | Partially (seed is deterministic but `--reset` only; no directory) |
| 5.1 | Log In + Register in navigation | Implemented and verified (tests) |
| 5.2 | Registration verified against directory, role chosen, name derived from directory | Missing (email code exists, directory check missing) |
| 5.3 | Argon2id / bcrypt | Implemented but should be improved (scrypt via Werkzeug; spec asks Argon2id) |
| 5.4 | Guest booking verified against directory | Partially (email code yes, directory no; guests type their own name) |
| 5.5 | Authenticated booking derives identity from session | Implemented and verified |
| 5.6 | Guest history linked on registration, atomically | Implemented (guest record upgraded in place, one transaction); must now be keyed on the verified identity |
| 6 | CSRF, headers, rate limits, IDOR checks, parameterised SQL | Implemented; gaps: no per-IP limit on code sends, no HSTS when served over HTTPS, server clock assumed to be UK time |
| 7 | One BookingService for every mutation | Partially (housekeeping updates booking status directly; waitlist leave bypasses a transaction) |
| 8 | Validation pipeline with machine-readable error codes | Partially (rules exist; errors are text only) |
| 9 | Explicit state machine | Partially (matrix exists but allows Cancelled -> Completed/No-show and other questionable moves) |
| 10 | Atomic transactions, race safety | Implemented for bookings; missing for new entities |
| 11 | Idempotency key unique in DB, bound to actor and payload | Partially (token not bound to actor or payload) |
| 12 | Structured errors, request id, safe messages | Implemented for pages (request id, no tracebacks); codes missing |
| 13 | Indexes on real query patterns | Implemented for existing tables |
| 14 | Tests incl. real concurrency and injected rollback | Partially |

## 3. Design decisions (and why)

1. **Guests stay as identity records in `users` (is_guest = 1, no password).**
   The spec suggests `bookings.user_id NULL` plus guest columns. The existing design
   already gives the guarantees the spec is after (history kept, atomic linking,
   no orphan bookings), and every query, report and template depends on it. The spec
   itself says to keep a valid existing design. What changes: a guest record can now
   only be created for a **verified directory identity** (role-specific FK), and each
   guest booking stores a snapshot (`guest_name`, `guest_email`,
   `guest_institutional_id`, `booker_role`) that is never changed when the guest later
   registers. "Linking" = the guest identity record becomes an account in the same
   transaction that creates it, so bookings of another identity can never move.
2. **Role-specific foreign keys, no polymorphic FK.** `users.student_number ->
   institutional_students`, `users.staff_id -> institutional_staff`, each UNIQUE, plus
   CHECKs tying them to the role (admins: neither). `institutional_id` is a generated
   column (`COALESCE(student_number, staff_id)`). Accounts created before Phase 1 have
   neither (legacy, flagged in the admin UI); a CLI command links them when their exact
   ID + email pair is in the directory. Registration never writes the directory.
3. **Times stay local wall-clock (Europe/London) with an explicit time zone.**
   Bookings are local events ("Room 2, Thursday 10:00"); storing UTC for future local
   events breaks when the clock changes. The real bug found is that "now" was the
   *server's* local time: on a UTC server every check-in and no-show would be an hour
   out in summer. The clock now always converts to `INSTITUTION_TZ`. System timestamps
   (`created_at`, audit, outbox) are UTC. DST is tested.
4. **Categories:** `study_room`, `lab_classroom`, `physical_device` from the spec, plus
   `support_session` for the existing academic-support appointments (no spec category
   fits them; removing them would delete working functionality).
5. **Devices are individual resources** (`category = physical_device`, `sub_type`,
   `device_number`), UNIQUE (sub_type, device_number). Seed: 10 Computers, 10 Cameras,
   8 Audio Kits. Loans are same-day slots (the booking model is one day); overnight
   loans are listed as a limitation.
6. **Booking types and who may use them** (configurable where it is policy):
   `standard` (study rooms, labs, support sessions; students and staff),
   `staff_private` and `staff_event` (labs/classrooms; staff), `device_loan`
   (devices except Computers), `computer_request` (Computers; needs admin approval,
   so it starts `pending_approval`).
7. **States:** confirmed, cancelled, completed, no_show (existing) + pending_approval,
   checked_out, returned, released. Holds: a `pending_approval` booking may carry
   `hold_until`; when it passes without approval the booking becomes `released`.
   Pending and checked-out bookings block availability; an overdue checked-out device
   stays blocked until it is returned. Admin corrections that the app already supports
   (no-show <-> completed, re-confirming a cancellation) stay, but only through the
   admin path and always audited with a reason.
8. **Audit:** `audit_logs` replaces `booking_events` (rows copied across), with JSON
   metadata, actor role, request id; UPDATE and DELETE are refused by triggers.
9. **Notifications:** the `emails` outbox becomes `notification_logs` with
   `notification_type` and `status` (pending/sent/failed), set only after delivery.
10. **Passwords:** Argon2id (`argon2-cffi`); old hashes still verify and are re-hashed
    on the next successful login. Max length raised to 256, no truncation.
11. **Idempotency:** `form_tokens` gains actor, operation and request fingerprint; reuse
    by another actor or with a different payload is refused (`IDEMPOTENCY_CONFLICT`);
    created bookings store the key in `bookings.idempotency_key` (UNIQUE).
12. **Errors:** `BookingError` problems carry stable codes (`BOOKING_CONFLICT`,
    `BOOKER_RESTRICTED`, ...). Pages keep showing friendly text; codes go to logs,
    audit and tests. There is no JSON API, so none is invented.
13. **No-show counter / restriction on the directory record:** `no_show_count` is kept
    in step in the same transaction as each no-show (and its reversal);
    `is_restricted` is an admin's manual restriction that applies to the person
    whether they book as a guest or with an account. The existing 3-in-30-days pause
    stays the automatic rule. An approved appeal uses the existing "forgive no-shows"
    action and lifts the manual restriction; no new thresholds.

## 4. Order of work

1. Schema v4 + migration (quarantine instead of dropping invalid rows) + tests
2. Directory-verified registration and guest booking; Argon2id; seed directory
3. BookingService: codes, state machine, types/categories, devices, holds, approvals,
   events, appeals, idempotency; housekeeping through the service
4. Tests: rollback injection, threads on separate connections, security probes
5. Review passes, docs, final report

## Changed during implementation

- In-place specialist equipment (GPU workstations, 3D printer, booth) got its own category,
  `specialist_equipment`, instead of `physical_device`: treating it as a loan would have
  stopped students checking in and turned normal use into no-shows. Only computers, cameras
  and audio kits are lent.
- Review passes found and fixed: admins could set loan states by hand; analytics counted
  released requests as used time; erasure left the no-show count on the record; staff saw
  attendance buttons for loans; admin actions weren't audited; a busy database gave a 500.
