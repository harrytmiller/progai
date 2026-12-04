# What changed after the code review, and why

This maps each finding from the review (`review/REVIEW.md`) to the change, the files, and
the tests that prove it. Every bug was first reproduced by a failing "probe" test; each
probe now has a permanent regression test. Read this before Q&A: for every change you should
be able to say **what the problem was, why it mattered, and how you know it's fixed**.

## 4 December 2026: specialist equipment that can be lent out

| What | Change | Proof |
|---|---|---|
| Loanable specialist equipment | New device type **Phone recording kit** (`db.py` `RESOURCE_TYPES`, `SPECIALIST_DEVICE_TYPES`): a numbered device the admin sets up like a camera (type + unit number, collection days). Same rules as every device: loans up to `max_loan_days` (7), collected and returned 09:00-16:00 on its collection days, no approval. Shown as "Specialist equipment · Phone recording kit". Demo data: Phone Recording Kit 01-05 at the Media Loans desk | `test_loanable_specialist.py` |
| Devices at a time | Kits count with cameras, audio kits and computers: students one device in total, staff three and a request for a fourth (no rule change: the count already covers every device loan) | `test_students_have_one_device_in_total_specialist_or_not`, `test_staff_have_three_in_total_and_ask_for_a_fourth` |
| Equipment used in place | GPU workstations, 3D printer, VR kit and the podcast booth stay bookable in place only: they can't be lent | `test_equipment_used_in_place_cannot_be_lent` |
| Step-free access | The new-resource form starts with "Step-free access" unticked; admins tick it only where it is true | `test_a_new_resource_starts_without_step_free_access` |

## Round 7 (30 November 2026): waiting list removed (schema v15), diagram links

| What | Change | Proof |
|---|---|---|
| Waiting list | Removed everywhere: service, routes (`/waitlist`, `/waitlist/<id>/leave`), pages, setting, permission, housekeeping expiry, seed data. Reason: full times are never offered, so there is nothing to wait for | `test_waitlist_removed.py` |
| Old databases | Version 15 drops the `waitlist` table and the `waitlist_enabled` setting on upgrade (`DROPPED_TABLES`, `_backfill_v15`); other tables the new schema lacks are still kept as `_old_<name>` | `test_old_database_loses_the_waitlist_table_and_setting` |
| Booking-spam attack | No limit changed. `test_booking_attack.py` hammers the booking form as a student and as a guest: at most 5 upcoming bookings, 2 hours a day, 7 hours a week (hours already used or missed still count; cancelled ones don't), 14 days ahead; a no-show ban cancels every upcoming booking | `test_booking_attack.py` |
| Home-page diagram | The three pins are links: Reading room and Equipment desk go to the Book page for that category; Teaching studio goes to Book for staff and to Events for students and guests. The "Find your space" chips still change the picture | `test_home_pins_*` |

## Round 6 (29 November 2026): database review (schema v12)

A review of the database against the two kinds of people (students and staff, each a
guest or with an account) found rules the database didn't enforce. Older accounts with no
university record ("legacy") are kept and keep working.

| Area | Before | After | Tests |
|---|---|---|---|
| Guests | the database accepted a guest with no university record (the code never made one) | a **new** guest row, or an account turned into a guest, must be linked to its student or staff record (trigger); older unlinked guests are kept and can still be linked | `test_a_new_guest_must_be_a_verified_student_or_staff_record`, `test_legacy_accounts_and_guests_without_a_record_keep_working` |
| Who a booking is for | `booker_role` could be empty, or say *staff* on a student's booking; a booking made "as a guest" could belong to an account | `booker_role` is `NOT NULL` and must be the account's role when the booking is made or given to someone else; only a guest identity can hold a guest booking (triggers). The repository fills the role from the account; the upgrade fills older empty ones | `test_a_booking_always_records_its_persons_role`, `test_only_a_guest_identity_can_hold_a_guest_booking` |
| Event places | a place could be cancelled with no time, or have an attendance outcome while cancelled; **bug:** account erasure cancelled future places without a time | CHECKs for both; erasure stamps `cancelled_at` | `test_an_event_place_says_when_it_was_cancelled_and_has_no_outcome_then`, `test_erasing_an_account_cancels_its_future_places_with_a_time` |
| Role-specific details | a staff account could hold a course; **bug:** an admin turning an older student account into staff left the course on it, and moving an account from a staff to a student record kept the staff department | a course is on students only (CHECK); the role change drops it; moving takes the new record's department | `test_a_course_belongs_to_students_only`, `test_making_a_student_account_staff_drops_its_course`, `test_moving_to_another_record_takes_that_records_department` |
| Student departments | only staff records had a department, so a student who registered never had one and "bookings by department" missed them (only seeded students had one) | `institutional_students.department_id` (as for staff); registration copies it; `import-directory` reads an optional `department` column for students; the upgrade gives each linked record its account's department | `test_student_records_have_a_department_like_staff_records`, `test_registering_copies_the_records_department`, `test_importing_students_reads_an_optional_department_column` |
| No-shows | what was missed was `source_type` + `source_id` with no foreign key, so a no-show could point at a booking that doesn't exist, or count an account against someone else's record | `booking_id` / `attendee_id` foreign keys, exactly one (`source_type` / `source_id` are generated from them); a booking with a no-show can't be deleted; a no-show on an account names that account's own record (trigger); the upgrade keeps aside any no-show whose booking is gone | `test_a_no_show_is_for_a_real_booking_or_event_place`, `test_a_booking_with_a_no_show_cannot_be_deleted`, `test_a_no_show_counts_against_the_accounts_own_record` |
| Timestamps | three formats: SQLite's `YYYY-MM-DD HH:MM:SS` (UTC), `...Z` (UTC) and the app's local clock without a zone; comparing them as text went wrong (a "being sent" email looked stale and was sent twice) | every record-keeping timestamp is **UTC `YYYY-MM-DDTHH:MM:SSZ`** (`timeutil.utc_stamp`; in SQL `strftime('%Y-%m-%dT%H:%M:%SZ', 'now')`); times on a booking's own timeline (check-in, collection, return, holds, extension times) stay local like the booking; pages show them in local time; the upgrade converts older values (local ones from the institution's time zone) | `test_record_keeping_timestamps_are_utc_in_one_format`, `test_the_app_clock_is_stored_as_utc_whatever_the_time_zone`, `test_sign_in_lockout_is_counted_in_utc` |
| Small checks | an upper-case email, a suspension "until next week", a reason with no suspension were accepted | lower-case emails, real dates, a reason only with a date (CHECKs; the upgrade tidies older rows) | `test_emails_and_suspensions_are_stored_consistently` |
| Upgrade | - | v11 -> v12 keeps every row or quarantines it (never loses one); checked on the v3, v4, v6 and v7 fixtures and on a fresh v11 demo database in Europe/London and Asia/Dubai | `test_upgrading_from_v11_keeps_every_row_and_applies_the_new_rules` |

## Round 5 (29 November 2026): device days and limits, requests everywhere, notifications

| Area | Before | After | Tests |
|---|---|---|---|
| Device availability | none to set: any day 09:00-16:00 | an admin ticks each device's **collection days** (or every unit of that kind at once); collection and return at any time **09:00-16:00 on those days**; a new device has none (schema v11, `device_days`; an upgrade gives existing devices every day, as before); removing a day previews, then cancels the loans it breaks; the resource list shows each device's days | `test_round5.py` (collection days) |
| Devices at a time | no limit | **students one** (a firm limit; a device still out and overdue counts until returned); **staff three**, a 4th is a request an admin approves (settings `student_max_devices`, `staff_max_devices`); extensions can't run a student's loan into their next one | `test_students_have_one_device_at_a_time`, `test_staff_have_three_devices_and_ask_an_admin_for_more` |
| Requests | extra study-room appointments only; an approved request could be moved to any time | also **another device** (staff, on the book page and for guests); a request within the allowance after all is simply booked; an approved request can't be moved (a new time is a new request); undecided device requests are withdrawn at their start like room requests | `test_staff_over_the_limit_are_offered_a_request_on_the_booking_page`, `test_an_undecided_device_request_is_withdrawn_when_it_starts` |
| Guests | couldn't extend a loan or appeal (no account page) | extension and appeal from the booking's link; emails link there | `test_a_guest_asks_for_an_extension_from_their_booking_link`, `test_a_guest_appeals_from_their_booking_link` |
| Suspensions | an admin's suspension couldn't be appealed; lifting it told nobody | appealable (approval lifts it); suspend and lift are audited service actions that email the person; admins can't suspend themselves | `test_an_admin_suspension_is_told_appealable_and_lifted_by_the_appeal` |
| Notifications | no email on collection, return, registration, password / two-step changes or lockout; admins weren't told what was waiting | emails for all of these, and to admins for every new request, extension and appeal (setting `admin_request_alerts`); every kind is listed in `NOTIFICATION_TYPES` and a test checks the code sends no other | `test_every_notification_kind_is_catalogued`, `test_collection_and_return_are_confirmed_by_email`, `test_a_lockout_is_reported_to_the_account_holder_once_a_day` |
| Codes (OTP) | registration and guest bookings already needed an emailed 6-digit code | unchanged (hashed, 15 minutes, 5 tries, 3 per address and 10 per client per 15 minutes); the code page now says where the email goes when no mail server is set up (the server console and Admin > Outbox) | `test_registration_is_confirmed_by_code_and_then_welcomed` |
| Bugs | with `computer_request_auto_release` on, housekeeping crashed on any pending non-computer request; the device search missed a unit booked in the middle of a multi-day loan; a requested return time wasn't checked against desk hours; recurring series could book devices past every loan rule; the waiting list accepted things the person couldn't book | all fixed | `test_auto_release_only_releases_computer_requests`, `test_a_unit_booked_in_the_middle_of_a_loan_is_not_offered`, `test_an_extension_ends_on_a_collection_day_in_desk_hours`, `test_devices_cannot_repeat_as_a_recurring_series`, `test_the_waiting_list_is_only_for_what_the_person_could_book` |
| Seed and setup | `seed.py` ignored `BOOKING_DB`; a running server made `--reset` crash on Windows; files read with the system encoding | `BOOKING_DB` is used by both (relative paths inside the project folder); a clear message when the database is in use; UTF-8 everywhere (`.env` saved with a BOM works); demo devices Monday-Friday, loans ending on weekdays, a staff request for a 4th device | `test_seeding_works_from_another_folder_and_uses_booking_db`, `test_the_week_ahead_never_seeds_a_weekend_return`, `test_no_demo_student_has_two_devices_at_once` |
| Unused code | `set_resource_active`, `get_closure`, `latest_to`, `passwords.configure`, `db.CATEGORIES` used only by tests or nothing | removed (tests use the real paths) | whole suite |
| Confirmed by the owner (29 Nov) | three rules decided in round 5 | kept as the rules: students' one-device limit is firm (no request is offered, and it now holds when an admin books, moves or approves for a student too - an extension approval re-checks it); *at a time* means loans whose dates overlap (next week and the week after is fine); devices can't be booked as recurring bookings | `test_students_are_never_offered_a_request_for_a_second_device`, `test_an_admin_cannot_give_a_student_a_second_device`, `test_approving_an_extension_never_gives_a_student_two_devices`, `test_at_a_time_means_loans_whose_dates_overlap`, `test_devices_cannot_repeat_as_a_recurring_series` |

## Round 4 (28 November 2026): availability set in admin; admin email; guests

| Area | Before | After | Tests |
|---|---|---|---|
| Default availability | campus opening hours came built in (Mon-Sat); a room with no slots could be booked any time it was open | **nothing is available until an admin sets it**: a new database has every opening day closed and no slots; a room with no slots can't be booked. `seed.py` sets the demo's availability | `test_availability_rules.py` (default: nothing) |
| Study rooms, labs, classrooms | slots inside the opening hours, up to 21:00; a 24-hour study room could be booked overnight | booked only in their admin-set slots, all **between 08:00 and 20:00** (the admin form and the database refuse others; schema v10); never overnight; the seed gives every room one-hour slots | `test_room_slots_can_only_be_set_between_8am_and_8pm`, `test_slots_cannot_overlap_or_leave_8_to_8_in_the_database`, `test_rooms_are_never_booked_overnight_or_after_8pm` |
| Devices | collected and returned while the desk was open (campus hours, Sundays closed); a same-day loan was held to the 3-hour booking length | **no availability to set**: collected and returned between **09:00 and 16:00 on any day**; closures still apply; a loan of any length follows the 7-day loan rule | `test_devices_are_collected_and_returned_9_to_4_on_their_days`, `test_devices_are_available_on_the_days_an_admin_sets` (round 5: collection days), `test_a_same_day_loan_follows_the_loan_rule_not_a_length_limit` |
| Opening hours | for everything | only for specialist equipment and support sessions (rooms and devices don't have their own any more); each resource's admin page shows how its availability is set | `test_rooms_and_devices_have_no_opening_hours_of_their_own`, `test_each_resource_page_shows_how_its_availability_is_set` |
| Owner's admin account | - | `harrytmiller42@gmail.com` has a staff record in the demo data (S800003) and is listed in `.env.example`'s `ADMIN_EMAILS`: registering as staff with it makes an admin account | `test_the_owner_registers_as_staff_and_is_an_admin` |
| Admin button | an "Admin" link among the menu links | a quiet **Admin** button, the same shape as *Log in*, in the top bar, and beside *Book a space* / *My bookings* on the home page, for admins only | `test_admins_get_a_quiet_admin_button_like_log_in_and_register` |
| Guests | a staff guest moving a booking was checked as a student; a guest over the study-room allowance was told to ask for more but couldn't | the same rules as an account of their role everywhere, including moving a booking; a guest can send an extra-appointment request (the code page offers it; the same code works); registering keeps every guest booking (the guest record already held everything but a password) | `test_a_staff_guest_moves_a_lab_booking_under_staff_rules`, `test_guests_have_the_study_room_allowance_and_can_ask_for_more`, `test_registering_after_guest_bookings_shows_them_in_the_account` |

## Round 3 (28 November 2026): full audit; admins from `.env`

| Area | Before | After | Tests |
|---|---|---|---|
| Admin access | a stored `admin` role, a separate kind of account that couldn't book; the admin pages could make anyone an admin | **`ADMIN_EMAILS` in `.env`** decides it: members of staff whose email is listed, on an account linked to their staff record. They keep their staff access and book as staff; nothing in the database makes anyone an admin (schema v9 refuses the role). `.env.example` added; `seed.py` creates `.env`; `flask admins` shows each listed address's status; `create-admin` now makes a listed staff member's account | `test_admin_access.py` (43) |
| Separation of duties | (admins couldn't book, so it didn't arise) | admins never decide about their own requests, extensions, appeals, bookings or account, nor book for themselves from the admin form; another admin does | `test_admin_access.py` |
| Attendance | staff could mark their own booking attended | nobody records their own attendance | `test_nobody_records_whether_they_came_to_their_own_booking` |
| Security | open redirect through control characters; server errors on hostile numbers; last-admin race; secret key file readable by others; line breaks in email subjects | all fixed (see `docs/SECURITY_AUDIT.md`, round 3) | `test_security_audit.py` (route-walking: every route, every visitor) |
| Forgotten password | no reset | reset by emailed code, tied to the browser that asked, rate-limited, no account enumeration | `test_password_reset.py` |
| Demo database | tested indirectly | the seeded directory people used end to end (register, guest booking, each role's pages, requests, events, loans, scheduled checks) | `test_demo_database.py` |
| Database | role + ID pairs stored as text; `university_id`, attendee accounts and appeal emails copied | schema v8: role-specific foreign keys with the pairs generated, `university_id` generated, copies removed, foreign-key indexes added; v9: no stored admin role. Upgrades tested from the v7 fixture | `test_round2.py`, `test_admin_access.py` (upgrade) |
| Event places | up to the room's capacity, so a full event held one more person than the room (the host) | below the room's capacity: at most capacity - 1, booked directly or hosted later | `test_event_places_stay_below_the_room_capacity_as_the_host_is_there` |
| Final audit | links and redirects built from the request's Host header; six unused repository methods and two unused constants, a bulk status update that bypassed the state machine, and two validators that contradicted current rules (7-digit IDs, no bookings past midnight); the CI lint step failing (also on the original upload); a former admin account with no staff record could never be made an admin again; a settings label and the privacy policy describing the old rules | links and redirects use `APP_BASE_URL` or a path on this site; dead code removed with the 4 tests that only covered it; CI lint passes; `create-admin` links such an account to its staff record; wording corrected | `test_a_spoofed_host_header_never_reaches_links_or_redirects`, `test_create_admin_links_a_former_admin_account_after_the_upgrade` |
| Loose ends | stale study-room requests and extensions stayed pending; rescheduling ignored loans and overnight bookings | requests nobody decided are declined when they start; extensions are withdrawn when the loan ends; rescheduling handles loans, study-room lengths and overnight bookings | `test_round2.py` |
| Structure | `services/booking.py` 1,837 lines; `web/admin.py` 1,172 lines | the booking service split into modules it is built from (`common`, `noshows`, `resource_changes`, `waitlist`, `series`; one `BookingService` still); the admin routes split into a package by area (`bookings`, `requests`, `resources`, `people`, `system`; one blueprint) | whole suite unchanged |

## Round 2 (28 November 2026): booking rules, slots, extensions, database tidy

| Area | Before | After | Tests |
|---|---|---|---|
| Demo data | `seed.py` crashed on about 4 days in 10 (a randomly restricted student was used) | scenarios use people who can book; history gives each person at most one no-show; checked on 28 consecutive days | `test_phase1_db.py::test_seed_is_repeatable_and_consistent` |
| Booking page | everyone saw every resource; refused only at Confirm | role first (guests choose student or staff), then only what that role books, by category; devices: type, then numbered unit with specs, then collection and return date and time | `test_routes.py::test_booking_page_changes_with_login`, `test_round2.py` |
| Labs and classrooms | shown as "Computer lab" / "Classroom" | "Labs and Classrooms · Lab" or "· Classroom" on booking, account, admin and requests pages | `test_round2.py::test_labs_and_classrooms_say_which_they_are` |
| Student / staff ID | one "Student number or staff ID" box | "Student number" or "Staff ID" by the role chosen (registration and guest booking) | `test_round2.py::test_registration_asks_for_a_staff_id_for_staff` |
| Availability slots | opening hours only | admins set weekly slots per lab, classroom and study room (generate, add one, clear, remove); a booking is one or back-to-back slots; changes preview and cancel what they break | `test_round2.py` (slots) |
| Study rooms | 30-minute steps, up to 3 h, 5 upcoming | 1 or 2 h a booking, 2 h a day (back to back allowed), 7 h a week; more is a request on Admin → Requests | `test_round2.py` (allowance) |
| Events | chosen only when booking | also "Host an event" on a private lab or classroom booking later, places up to the room's capacity | `test_round2.py` (hosting) |
| No-shows | 3 strikes, restricted until reviewed | warning email for one (or several on one day); two different days: 14-day suspension, upcoming bookings and event places cancelled, appeal; ends by itself | `test_attendance.py`, `test_phase2_lifecycle.py`, `test_round2.py` |
| Device loans | same day | up to 7 days (Monday morning to the next Monday evening); extension requests (new time or open-ended with what ends it) | `test_round2.py` (devices) |
| Admin | computer requests on Loans; appeals on their own tab | one **Requests & appeals** page (extra study-room appointments, computer requests, extensions, appeals) with a waiting count | `test_round2.py` (requests page) |
| Database | stored copies of derivable values | schema v7 with none (see `docs/DATABASE.md`); upgrade from v6 tested on a seeded copy | `test_round2.py::test_v6_upgrade_...` |
| Privacy | hedged ICO wording under a "draft" banner | states the ICO fee hasn't been paid and the portal isn't publicly accessible; lists the new data | `test_phase3_analytics_home.py::test_legal_pages` |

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

## Phase 1: identity, database, security and the booking engine (26 Nov 2026)

The full report, with the traceability matrix, is `docs/PHASE1_REPORT.md`. In short:

- **Who someone is now comes from the university's records.** Registering or booking as a
  guest needs role + student number / staff ID + email that match one directory record,
  then a code sent to that address. Names, courses and departments are copied from the
  record; nobody (not even an admin) can edit them in the app. Guest bookings are linked to
  the account when the same person registers.
- **Passwords use Argon2id**; old hashes are upgraded at the next login.
- **New kinds of booking:** private and event bookings of labs/classrooms by staff (students
  sign up to events), device loans (collection, return, days late; an overdue device blocks
  new bookings), computer requests (approval, held until the start, released if unanswered).
- **One booking engine:** every status change goes through one function that checks the
  state machine, writes the audit log and keeps the no-show counter on the university record
  correct. Errors have stable codes.
- **No-show appeals** decided by admins; **restrictions** that also apply to guest bookings.
- **Safer upgrades:** rows the new schema refuses are kept in a quarantine table and the
  upgrade stops rather than lose data.
- **Time zone bug fixed:** "now" is always UK time, even on a server set to UTC; clock-change
  hours are refused.
- Every admin action is in the audit log; the audit log can't be edited.

## Round 5: architecture review and real-world risks (28 Nov 2026)

What each review item and risk led to, with the tests that prove it, is in
`docs/IMPLEMENTATION_REPORT.md` (*Round 5*); the load measurements are in
`docs/TEST_REPORT.md` (*Load*). In one line each:

* **Permissions**: one owner per rule in `permissions.py`, used by pages and services alike.
* **Structure**: `web/reporting.py` (shared), `services/availability.py` (read-only) and
  `services/devices.py` split out of the big modules; callers unchanged.
* **Busy periods**: writers queue instead of racing; 0 errors at 4,000 simultaneous
  students (171 before).
* **Outages**: email retries are spaced over 2.5 hours instead of being used up in
  seconds; late codes still work, stale ones aren't sent; admins and monitors are told.
* **Devices**: a late return can be solved by moving the next booking; a hold just after
  48 hours works whether or not the job has run.
* **People**: directory corrections flow to accounts; a student who becomes staff keeps
  their account.
* **Overnight**: 22:00-02:00 where a room is open round the clock.

## Final review fixes (4 Dec 2026)

From "Problems with the review" and the QA report; tests in `tests/test_review_fixes_final.py`.

* **Event details kept after a refused booking** (the booking page also crashed whenever
  results showed: `booking_form` was used but never passed).
* **Already fixed in this version, now covered by tests:** an unchanged event move keeps its
  sign-ups; a private booking ignores a leftover event capacity; clearing a resource's days
  asks for confirmation.
* **Retention:** the scheduled command applies it with no web traffic (tested); audit records
  after `audit_retention_days` (schema v17); undeliverable emails after 90 days; backups and
  logs documented as the institution's to manage.
* **QA-01** a guest switching role keeps their device search; **QA-02** the current category
  tab scrolls into view at 320 px; **QA-03** the reset pages say when recovery isn't set up.
* **Screens:** device result cards, the "previous choice unavailable" note, the admin rail
  badge, calendar links, admin bookings as cards at phone width, device names on hover in the
  equipment view, My account in three sections.
* **Specialist equipment** is collected and dropped off within office hours, 09:00-16:00.
* **Unused code** removed: the `pct` filter, `staff._my_resources`, `security.verify_totp`.
* **OWASP:** user text can't forge log lines (A09); `/healthz` for monitors only (A05); a
  general per-client rate limit (A04/A07).
