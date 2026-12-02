# Database (schema version 14)

SQLite, created and upgraded by `booking_system/db.py` from `booking_system/schema.sql`.
`PRAGMA user_version` holds the version; an upgrade takes a backup (`bookings.db.bak-vN`),
rebuilds every table in one transaction, quarantines any row the new rules refuse
(`migration_quarantine`) and refuses to commit if a row would be lost.

## Design rules

- **Third normal form.** Lookup tables for departments, resource types, booking statuses
  and booking reasons; everything else refers to them by key.
- **No stored copies of values that can be worked out.** Versions 7-9 removed every one
  the application kept:

  | Was stored | Now |
  |---|---|
  | `institutional_*.no_show_count` | counted from `no_show_events` in the views `student_records` / `staff_records` |
  | `bookings.expected_return_at` | the booking's end (`end_date` + `end_time`); `NULL` for an open-ended loan |
  | `bookings.days_late` | whole days between the end and `actual_return_at` |
  | `bookings.guest_name / guest_email / guest_institutional_id` | `booked_as_guest` (0/1); who it was is the `users` row, which stays the same if the guest registers |
  | `event_attendees.student_email / student_name` | joined from `institutional_students` |
  | `institutional_staff.department` (free text) | `department_id`, a key into `departments` |
  | `users.no_show_reset_at` | forgiveness is `no_show_events.forgiven_at` on each no-show |
  | `event_attendees.manage_token` | removed: never used (event places are managed from the account) |
  | `users.university_id` (v8) | **generated**: the record's student number or staff ID, else `local_id` (stored only for an account with no record) |
  | `event_attendees.user_id` (v8) | worked out from `student_number` (the student's account, if any) |
  | role + ID pairs on `no_show_events` and `no_show_appeals` (v8) | role-specific foreign keys `student_number` / `staff_id`; `role` / `applicant_role` and `institutional_id` are **generated** from them, so they can never point at nobody |
  | `no_show_appeals.applicant_email` (v8) | removed: the person's email is on their record |
  | `users.role = 'admin'` (v9) | removed: admin access is **not stored**. It comes from the `ADMIN_EMAILS` setting, for staff accounts linked to their staff record (`permissions.is_admin`); the CHECK allows only `student` and `staff` |

- **Kept on purpose** (each guarded so the copies can never disagree):

  | Column | Why it stays | Guard |
  |---|---|---|
  | `resources.category`, `sub_type` | CHECK constraints and triggers need them on the row (SQLite can't check across tables in a CHECK) | composite foreign key to `resource_types (type_id, category, sub_type)` with `ON UPDATE CASCADE` |
  | `users.full_name`, `email`, `course`, `department_id` | the directory tables stand for the university's own system of record; the account keeps the copy it signs in with, refreshed from the record at registration and every guest booking | `follow_directory` when the record changes |
  | `users.role` | an older account with no record still needs one | CHECK: `student` when linked to a student record, `staff` when linked to a staff record |
  | `users.local_id` | the ID of an older account with no record | CHECK: set exactly when the account has no record |
  | `bookings.booker_role` | the role the booking was made under; it must not change if the person later moves to another record (history and analytics) | CHECK: `student` or `staff` |
  | `no_show_events.user_id` | the account, for older accounts with no record | erasure removes the person's events |
  | `bookings.attendees` on an event | the room-capacity rule reads one column for every booking type | the booking service always writes the two together |

- **The database enforces what must never break**, even with a bug in the Python code:
  overlap triggers, type-suits-resource triggers, event capacity, one checkout per device,
  slot overlap, one pending extension per loan, append-only audit log, `ON DELETE
  RESTRICT` for anything with history. Version 12 added:

  | Rule | How |
  |---|---|
  | a new guest is a verified student or staff record | triggers on `users` (insert, and turning an account into a guest); older unlinked guests are kept |
  | a booking records the role of the account it is for; only a guest holds a guest booking | `booker_role NOT NULL`; triggers on insert and when `user_id` changes |
  | a course belongs to students | CHECK on `users` |
  | emails lower case; a suspension is a real date, its reason only with one | CHECKs on `users` |
  | a cancelled event place says when; attendance only on a kept place | CHECKs on `event_attendees` |
  | a no-show is for a real booking or event place, on the account's own record | foreign keys `booking_id` / `attendee_id` (exactly one, `ON DELETE RESTRICT`); trigger on insert |

- **Two kinds of time.** Booking dates and times, and times on a booking's own timeline
  (`checked_in_at`, `collected_at`, `released_at`, `actual_return_at`, `hold_until`, a loan
  extension's `requested_until` / `previous_until`) are the institution's **local** time,
  because they are compared with the booking. Every other timestamp - when the system
  recorded or did something (`created_at`, `updated_at`, reviews, sign-ins, codes, emails,
  the audit log) - is **UTC `YYYY-MM-DDTHH:MM:SSZ`** (version 12: one format, which sorts in
  time order). SQL writes it with `strftime('%Y-%m-%dT%H:%M:%SZ', 'now')`, Python with
  `timeutil.utc_stamp`; pages show it in local time (`local_time` filter).

## Tables

`*` primary key, `→` foreign key.

### People
| Table | Columns | Notes |
|---|---|---|
| `departments` | department_id*, name | |
| `institutional_students` | student_number*, email, full_name, course, department_id→departments, is_restricted, restricted_by (`no_show_rule`/`admin`), restricted_until, created_at | the university's student records; IDs are text (leading zeros kept). A restriction always says who set it; the no-show rule's has an end date. The department (v12) is copied to the account like a staff record's |
| `institutional_staff` | staff_id*, email, full_name, department_id→departments, is_restricted, restricted_by, restricted_until, created_at | the university's staff records |
| `users` | user_id*, local_id, university_id (generated), full_name, email, password_hash (Argon2id), is_guest, role (`student`/`staff`; admin access is not stored, see above), student_number→institutional_students, staff_id→institutional_staff, institutional_id (generated), identity_verified_at, department_id→departments, course, session_version, mfa_secret, mfa_enabled, suspended_until, suspension_reason, no_show_exempt, last_login_at, anonymised_at, created_at | an account (`is_guest` 0) or a verified guest identity (`is_guest` 1, no password). **Whether someone has created an account** is `is_guest`. Both kinds of person - students and staff - can be either. A new guest is always linked to their record (v12); an older account with no record keeps `local_id` |

### Resources and availability
| Table | Columns | Notes |
|---|---|---|
| `resource_types` | type_id*, name, category, sub_type | category: `study_room`, `lab_classroom` (sub_type `Lab`/`Classroom`), `physical_device`, `support_session`, `specialist_equipment` |
| `resources` | resource_id*, name, type_id→resource_types, category, sub_type, device_number, attributes (JSON specs), department_id→departments, location, description, capacity, accessible, active | devices have a unit number, unique within the device type and starting at 1 |
| `opening_hours` | day_of_week*, open_time, close_time, is_closed | campus hours, for specialist equipment and support sessions (rooms use their slots; devices their collection days). A new database starts with every day closed |
| `resource_hours` | resource_id*→resources, day_of_week*, open_time, close_time, is_closed | a resource's own hours (equipment and support sessions only) |
| `resource_slots` | slot_id*, resource_id→resources, day_of_week, start_time, end_time | **availability slots** for labs, classrooms and study rooms, the only times they can be booked; within 08:00-20:00 (CHECK); a booking is one slot or back-to-back slots; never overlap, rooms only (triggers) |
| `device_days` | resource_id*→resources, day_of_week* | a device's **collection days** (version 11): collected and returned at any time 09:00-16:00 on them; none = not bookable; devices only (trigger) |
| `closures` | closure_id*, closure_date, resource_id→resources (NULL = campus), start_time, end_time, reason, created_at | whole or part day |

### Bookings
| Table | Columns | Notes |
|---|---|---|
| `booking_statuses` | status_id*, name, code | 1 confirmed, 2 cancelled, 3 completed, 4 no-show, 5 pending approval, 6 checked out, 7 returned, 8 released, 9 rejected |
| `booking_reasons` | name* | |
| `recurring_series` | series_id*, user_id→users, resource_id→resources, created_by→users, first_date, start_time, end_time, occurrences, interval_weeks, reason→booking_reasons, created_at | staff weekly/fortnightly bookings |
| `bookings` | booking_id*, idempotency_key, user_id→users, resource_id→resources, booking_type, booker_role (never empty, the account's role when booked), booked_as_guest (only a guest's), booking_date, end_date, start_time, end_time, status_id→booking_statuses, reason→booking_reasons, attendees, event_capacity, actual_return_at, hold_until, collected_at, released_at, release_reason, cancel_source, sequence, event_title, event_description, request_note, manage_token, series_id→recurring_series, checked_in_at, reminder_sent_at, created_by→users, created_at, updated_at | type: `standard`, `staff_private`, `staff_event`, `device_loan`, `computer_request`. Device loans run up to 7 days; `end_date` 9999-12-31 is an open-ended loan (an approved extension). `request_note`: why a request beyond an allowance is needed - an extra study-room appointment, or a staff member's 4th device (pending until an admin decides) |
| `event_attendees` | attendee_id*, booking_id→bookings, student_number→institutional_students (NULL after erasure), status, outcome, cancelled_at, created_at, updated_at | one place per student per event; the student's account is found through `student_number`. Cancelled exactly when `cancelled_at` is set; an outcome only on a confirmed place |
| `loan_extensions` | extension_id*, booking_id→bookings, requested_by→users, kind (`until`/`open_ended`), requested_until, end_condition, reason, previous_until, status (`pending`/`approved`/`rejected`/`withdrawn`), admin_notes, reviewed_by→users, reviewed_at, created_at | requests to keep a device longer; one pending per loan |
| `waitlist` | waitlist_id*, user_id→users, resource_id→resources, booking_date, start_time, end_time, reason, attendees, status, booking_id→bookings, created_at | |

### No-shows
| Table | Columns | Notes |
|---|---|---|
| `no_show_events` | no_show_id*, user_id→users, student_number→institutional_students, staff_id→institutional_staff, role (generated), institutional_id (generated), booking_id→bookings, attendee_id→event_attendees, source_type (generated), source_id (generated), reason, created_at, voided_at, forgiven_at | one per missed booking or event place: exactly one of `booking_id` / `attendee_id`, each UNIQUE (v12; before, an unchecked type + id). Counted = not voided and not forgiven. The rule uses how many **different days** they fell on |
| `no_show_appeals` | appeal_id*, student_number→institutional_students, staff_id→institutional_staff (exactly one), applicant_role (generated), institutional_id (generated), reason, status, admin_notes, reviewed_by→users, created_at, reviewed_at | one pending per person (partial unique index on the generated pair) |

### Records, messages and housekeeping
| Table | Notes |
|---|---|
| `audit_logs` | append-only (triggers refuse UPDATE/DELETE): actor, role (`admin` when the actor had admin access), action, target, JSON metadata, request id |
| `notifications` | in-app messages |
| `notification_logs` | email log and outbox, written in the same transaction as the change |
| `settings` | key/value; see Admin → Settings |
| `login_attempts`, `verification_codes`, `form_tokens` | lockout, emailed codes, idempotency keys |
| `scheduler_runs` | one row per scheduled-checks run (also the lock) |
| `migration_quarantine` | rows an upgrade couldn't carry, kept as JSON for review |

## Indexes
Every foreign key that is searched or joined on has an index (v8 added the missing ones:
bookings by creator, closures by resource, the waiting list by person and booking, series
by person and resource, extensions by loan and requester, no-shows and appeals by record).
Keys into small lookup tables (departments, statuses, reasons, types) are left unindexed
on purpose: those tables are a few rows and are never searched from the child side.

## Views
- `student_records`, `staff_records`: a directory record as the application reads it, with
  `institutional_id`, `extra` (course or department name), `department` (the department's
  name, for students too since v12) and the counted `no_show_count`.

## Version history
| Version | Change |
|---|---|
| 14 | Adds `login` verification codes and the `equipment_request` booking type. Existing specialist equipment bookings are reclassified and keep their status. New requests reserve their slot while awaiting review. |
| 13 | Password recovery has its own indexed token table. It stores keyed digests and an expiry. Changing a password or email revokes the account's tokens and scrubs the corresponding queued email. The upgrade retires the older reset codes and redacts legacy verification email bodies. Users also track the last accepted MFA time step. |
| 12 | the database review: new guests always linked to a record; `bookings.booker_role` never empty and checked against the account, guest bookings only by guests; a course on students only; lower-case emails and real suspension dates; cancelled event places with a time and no outcome; no-shows as foreign keys (`booking_id` / `attendee_id`) on the account's own record; student records have a department; every record-keeping timestamp UTC `...Z`. The upgrade fills empty roles from the account, gives linked student records their account's department, converts older timestamps, tidies older rows to the new checks and quarantines a no-show whose booking is gone |
| 11 | `device_days` (collection days an admin sets per device; the upgrade gives existing devices all seven days, as before); a pending or declined request may now be a device loan with its `request_note` (staff asking for a 4th device); triggers keep slots to rooms and collection days to devices |
| 10 | availability is only what an admin sets: a new database starts with every opening day closed and no slots; a room's slots must lie within 08:00-20:00 (CHECK). Upgrading keeps any slot outside that in `migration_quarantine` |
| 9 | no account is stored as an admin: admin access comes from `ADMIN_EMAILS` for linked staff accounts. Upgrading turns a former admin account into staff, linked to the staff record with the same email when there is one |
| 8 | "role + ID" pairs become role-specific foreign keys with the pair generated; `university_id` generated from the record (`local_id` only without one); `event_attendees.user_id` and `no_show_appeals.applicant_email` removed; foreign-key indexes added; slot-overlap trigger on update; password reset codes |
| 7 | availability slots; loan extensions; study-room requests (`request_note`); no-show rule restrictions with an end date; derivable copies removed (table above); staff departments as keys |
| 6 | a room booking may run past midnight into the next morning (where the room is open throughout) |
| 5 | multi-day loans (`end_date`), collection and release fields, no-show events, scheduler runs, outbox statuses, status 9 rejected |
| 4 | directory identities, device loans and unit numbers, staff events, audit log, notification log |
