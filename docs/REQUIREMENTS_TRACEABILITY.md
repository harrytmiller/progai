# Requirements traceability (directive Phases 2-4)

Status key: **V** = implemented and verified by the tests named; **E** = implemented but
externally unverified (needs a real external service); **P** = partially implemented (the
gap is stated); **N/A** = not applicable (with the reason). Paths are under
`booking_system/` unless they start with `tests/`. `B` = `BookingService`: `services/booking.py`
and the modules it is built from (`common.py`, `noshows.py`, `resource_changes.py`,
`waitlist.py`, `series.py`); the admin routes are in `web/admin/`.

| § | Requirement | Implementation | Tests | Status |
|---|---|---|---|---|
| 2.1 | Phase 1 behaviour preserved | all Phase 1 modules kept; tests updated only where the directive changed a rule | all Phase 1 test files (427 at baseline) | V |
| 2.2 | One source of truth for rules | `B` (`check`, `_transition`, `change_availability`); routes only parse | `tests/test_phase4_adversarial.py` | V |
| 3.1 | Admins book on behalf of others. *Changed in round 3:* admins are staff (listed in `ADMIN_EMAILS`) and also book for themselves as staff, under staff rules, never from the admin form | `B._type_problems`; `permissions.is_admin`, `permissions_of`; `web/admin/shared.py` (`_own_target`) | `test_phase2_permissions.py`, `test_admins_book_under_staff_rules_so_not_study_rooms`, `test_admin_access.py` | V |
| 3.2 | Study rooms students only | `B._type_problems` | `test_phase2_permissions.py` | V |
| 3.3 | Labs and classrooms staff only; `staff_private` / `staff_event` with title, description, places | `B.default_type`, `BookingRequest` | `test_phase2_permissions.py`, `test_events_need_a_title` | V |
| 3.4 | Event attendance: sign-up, capacity, races, cancel, after-start refusal, restriction, host-only lists, cascades, host marks attendance | `services/events.py`, `B._move`, `B._cancel_event_attendees`, `web/staff.py` | `test_phase1_engine.py`, `test_last_event_place_goes_to_exactly_one_student`, `test_rescheduling_an_event_cancels_its_sign_ups`, `test_hosts_record_attendance_after_the_event`, `test_staff_event_journey` | V |
| 3.5 | Devices: type then unit, numeric #n order; availability by holds and outstanding loans | search `type_id`; `ResourceRepository.list` ORDER BY `device_number`; `B._device_problems` | `test_devices_are_chosen_by_type_then_unit`, `test_device_units_are_listed_in_number_order`, `test_a_hold_cannot_run_into_another_booking` | V |
| 3.6 | Computer approval: pending reserves the slot; reject with reason; no expiry unless configured; approval revalidates | `B.approve`, `B.reject`, `B.release_expired_holds` | `test_pending_requests_stay_pending_unless_auto_release_is_on`, `test_approval_revalidates_the_booking`, `test_a_stale_approval_is_refused`, `test_computer_journey` | V |
| 4.1 | Validation sequence with stable codes | `B.check`, `codes.py` | `test_services.py`, `test_phase1_engine.py` | V |
| 4.2 | Overlap: resource, person (account + guest), event places; half-open; multi-day and holds | `B.check`, `B.person_busy`, `repositories.overlapping` | `test_phase2_permissions.py`, `test_phase2_db.py` | V |
| 4.3 | Database-level concurrency | triggers in `schema.sql`; `BEGIN IMMEDIATE` | `test_phase1_concurrency.py`, `test_phase4_integrity.py` | V |
| 4.4 | Historical bookings protected | `B._refuse_history` (in `_cancel`, `reschedule`, `admin_update`), `B.delete` | `test_finished_bookings_cannot_be_changed_or_cancelled`, `test_a_closure_never_cancels_a_booking_that_already_happened` | V |
| 4.5 | Cancellation and rescheduling rules; cancel_source | `B.cancel`, `B.reschedule`, `B._cancel` | `test_phase3_analytics_home.py::test_outcomes_by_category_tell_cancellations_apart` | V |
| 5 | Explicit state machine incl. rejected / released | `B` flows; `docs/BOOKING_STATE_MACHINE.md` | `test_phase2_lifecycle.py` | V |
| 6.1 | Collection and return tracking; days_late = floor of elapsed days; idempotent return | `B.check_out`, `B.return_device` | `test_days_late_counts_whole_elapsed_days`, `test_returning_twice_changes_nothing` | V |
| 6.1 | Loans over several days (up to `max_loan_days`) | `BookingRequest.end_date`, admin booking form | `test_admins_can_create_and_keep_a_multi_day_loan`, `test_multi_day_loans_follow_the_loan_limit` | P: admins set the return date; the student form books same-day loans |
| 6.2 | Day 1 reminder at 24 h; Day 2 release at 48 h; exactly one no-show; one transaction | `B.collection_checks`, `DeviceService._release` | `test_collection_reminder_at_24h_and_release_at_48h`, DST test, `test_a_failed_auto_release_changes_nothing` | V |
| 6.3 | Hold (days + reason, conflict-checked) and Release (operational vs no-show), audited; not for devices that are out | `B.hold_device`, `B.release_device`; admin booking page | `test_a_hold_prevents_release_until_it_ends`, `test_operational_release_is_not_a_no_show`, `test_hold_and_release_from_the_booking_page` | V |
| 6.4 | Outstanding loans: never shown available; late return affecting the next booking reported to admins; no automatic cancellation | `B._device_problems`, `DeviceService._notify_blocked_booking`, Loans page | `test_admins_are_told_once_when_a_late_device_blocks_the_next_booking`, `test_loans_page_lists_uncollected_and_blocked_bookings` | V |
| 7.1-7.3 | No-shows on the institutional identity; the no-show rule (round 2 replaced three strikes: a warning, then a suspension for no-shows on two different days); prospective | `no_show_events`, `B.penalise`, `B.apply_no_show_rule` | `test_no_shows_on_one_day_warn_and_on_two_days_suspend`, `test_correcting_a_no_show_never_restricts`, `test_v4_upgrade_keeps_rows_and_restricts_nobody` | V |
| 7.4 | Restriction notice | `restriction_notice` email | `test_appeals_and_closures_notify` | V |
| 7.5 | Appeals: submit, approve (forgive, unrestrict, keep history), reject needs notes | `services/appeals.py` | `test_appeal_approval_restores_booking`, `test_rejecting_an_appeal_needs_notes`, `test_restriction_journey` | V |
| 8 | Admin sections: overview to scheduled checks | `web/admin/` (bookings, requests, resources, people, system), `templates/admin/` | `test_phase3_admin.py`, `test_admin_home_is_an_overview` | V |
| 8.1 | Student records incl. unregistered people; counts in one query; search, filters, pagination | `DirectoryRepository.records` | `test_student_records_include_people_without_an_account`, `test_record_counts_come_from_the_identity` | P: search runs when the field changes or on submit, not on every keystroke |
| 8.2 | Record detail view (staff too) | `admin/record.html` | `test_record_detail_shows_history_without_secrets`, `test_staff_records_list` | V |
| 8.3 | Appeals tab: status, count, history, notes; reject needs notes; one decision | `AppealRepository.list_with_context` | `test_appeals_tab_shows_count_history_and_filters`, `test_repeated_appeal_decisions_do_not_flip_the_outcome` | V |
| 8.4 | Booking search and filters with category labels, reset, empty state, pagination, sorting, counts | `BookingRepository.search`, `admin/bookings.html` | `test_booking_search_by_email_number_and_reference`, `test_booking_filters_combine` | P: no separate loading indicator (pages are server-rendered) |
| 9.1 | Three resource tables: description, specs, subtype, device type and unit; duplicate refused; no delete with history | `admin/resources.html`, `update_resource` | `test_resources_are_shown_in_three_tables`, `test_resource_description_specs_and_unit_number` | V |
| 9.2 | Active resource protection | `B.resource_in_use`, `change_availability(strict)` | `test_a_resource_in_use_cannot_be_edited`, `test_a_checked_out_device_protects_its_resource` | V |
| 9.3 | Impact preview (count, dates, resources, events, attendees); recomputed inside the transaction | `B.change_availability` | `test_closure_preview_changes_nothing`, `test_closure_pages_preview_then_confirm` | V |
| 9.4 | Transactional closure: cancel with reason, attendees, notices, audit, rollback, no penalties | `B.change_availability` | `test_confirmed_closure_cancels_only_what_it_breaks`, `test_a_failed_closure_rolls_everything_back`, `test_narrowing_campus_hours_previews_then_cancels`, `test_deactivating_a_resource_cancels_its_upcoming_bookings` | V |
| 10.1-10.6 | KPIs, most booked, busiest times (occupancy and demand), rates by category, underused (30 days), definitions | `services/analytics.py`, `_analytics_body.html` | `test_phase3_analytics_home.py` (6 tests), `test_analytics.py` | V (existing SVG charts, not Chart.js, allowed by 10) |
| 11.1-11.2 | Home page sections, live availability now vs later | `templates/home.html`, `public.home` | `test_home_page_explains_the_portal` | V (WCAG 2.2 AA is a target: no audit with assistive technology) |
| 11.3 | Footer (navigation, categories, guidance, support only if configured, legal, accessibility) | `base.html` | `test_legal_pages_are_linked_where_people_agree` | V |
| 12.1-12.3 | Privacy policy, ICO wording, terms of service; linked from footer, register, guest booking, login | `privacy_policy.html`, `terms_of_service.html` | `test_legal_pages`, `test_legal_pages_are_linked_where_people_agree` | V (wording needs institutional approval) |
| 12.4 | Technical privacy controls | see `docs/DATA_PROTECTION_REVIEW.md` | listed there | V |
| 13 | SMTP from environment variables (APP_BASE_URL, SMTP_FROM, SMTP_SECURE, APP_TIMEZONE) | `__init__.py`, `services/mail.py` | `test_environment_names_from_the_brief_are_honoured`, `test_smtp_delivery_and_retry` | E: real provider not used |
| 13.1 | 19 notification types (now 42, every one catalogued) | `notifications.NOTIFICATION_TYPES` | `test_requests_bookings_and_events_notify_each_step`, `test_appeals_and_closures_notify`, `test_collection_reminder_at_24h_and_release_at_48h`, `test_return_reminders_follow_calendar_days`, `test_event_places_get_a_reminder_once` | V |
| 13.2 | Persistence and statuses (queued, processing, sent, failed, retry_pending; ids, dedup, attempts, message id, error) | `notification_logs`, `EmailRepository` | `test_a_sent_email_has_its_attempt_time_and_message_id`, `test_a_failed_send_waits_for_a_retry_then_gives_up`, `test_an_email_another_worker_is_sending_is_not_sent_twice` | V |
| 13.3 | Transactional outbox; send after commit; dedup | `Notifier` in the same transaction; `deliver_pending` after the request / run | `test_a_refused_change_queues_no_email`, rollback tests | V |
| 13.4 | HTML + text templates, escaped | `templates/email/notification.html` | `test_emails_have_escaped_html_and_text_parts` | V |
| 14.1 | RFC 5545 files: properties, CRLF, escaping, folding, UID, SEQUENCE, UTC, cancellation | `calendar.py` | `test_ics_is_rfc5545`, `test_ics_escapes_and_folds_text`, `test_ics_across_the_clock_change_uses_utc`, `test_a_cancelled_booking_file_says_cancelled` | V (E for import into a real calendar app) |
| 14.2 | Calendar actions on the account, booking, event pages and in emails; Google links; protected downloads | `account.booking_calendar`, `public.booking_calendar_by_token`, `public.event_calendar` | `test_calendar_downloads_are_for_the_booker_only`, `test_guests_and_attendees_get_their_own_files`, `test_google_link_is_encoded`, `test_an_event_place_email_never_carries_the_hosts_private_link` | V |
| 15.1 | Scheduled checks (reminders, Day 1, Day 2, returns, completion) | `services/housekeeping.py`, `services/scheduler.py` | `test_phase2_lifecycle.py`, `test_housekeeping_never_completes_devices` | V |
| 15.2 | Idempotent, multi-process safe, recoverable, no bursts after missed runs | `scheduler_runs` lock, dedup keys | `test_a_second_run_while_one_is_running_is_skipped`, `test_parallel_scheduled_runs_queue_each_reminder_once`, `test_reminder_bursts_are_not_sent_after_a_missed_run` | V |
| 15.3 | Run Scheduled Checks Now (admin only, summary, audit) | `admin.scheduled_checks` | `test_admins_can_run_the_checks_now` | V |
| 16 | Security hardening and audit logging | Phase 1 controls + `docs/SECURITY_AUDIT.md` | `test_hardening.py`, `test_phase4_adversarial.py` | V |
| 17 | Database and migration quality | `schema.sql` v5, `db.py` upgrade | `test_phase2_db.py`, `test_phase1_db.py` | V |
| 18 | Test suite incl. concurrency, rollback, timing, journeys | `tests/` | `docs/TEST_REPORT.md` | P: journeys run through the Flask client plus manual browser checks; no browser automation |
| 19 | Performance and maintainability review | `docs/IMPLEMENTATION_REPORT.md` (limitations) | n/a | V |
| 21-22 | Independent audit, deliverables | `docs/*.md` | n/a | V |

## Round 5 requests (28 Nov 2026)

Each item of the architecture review and the real-world risk list, with the tests that
verify it. Details and decisions: `docs/IMPLEMENTATION_REPORT.md` (Round 5). Tests are in
`tests/test_real_world_risks.py` unless named otherwise.

| Request | Implementation | Tests | Status |
|---|---|---|---|
| One owner per permission rule (admins: see round 3) | `permissions.role_can`, `can_record_attendance` | `test_attendance_is_one_rule_for_the_page_and_the_service`, `test_admin_is_not_a_role_anyone_can_hold`, `test_admins_book_as_staff_and_are_shown_where_to_book_for_others` | V |
| Shared reporting module | `web/reporting.py` | export and analytics tests | V |
| Named account-closure operation | `BookingService.cancel_for_account_closure` | `test_closing_an_account_cancels_only_what_is_still_to_come` | V |
| Split `BookingService` (availability, then devices) | `services/availability.py`, `services/devices.py` | full suite | V |
| Remove old homepage mock-up CSS | `static/style.css` | browser check | V |
| Exam-week burst | write queue in `db.transaction`; `scripts/load_test.py` | `test_writers_queue_then_get_the_busy_answer`, `test_the_exam_week_burst_gets_everyone_an_answer`, `docs/TEST_REPORT.md` *Load* | V (laptop; re-run on the production server) |
| Mail relay or worker outage | `services/mail.py`, `/healthz`, Overview warnings, Outbox retry | the six outage tests | V; E for a real SMTP outage |
| Late return with the next borrower waiting | `DeviceService.free_units_for`, `move_to_unit` | `test_a_late_return_is_solved_by_moving_the_next_booking` | V |
| Hold just after the 48 h deadline | `DeviceService.hold_device` (restore within 7 days) | two hold tests | V |
| Event place during own booking | already refused; regression tests | two new tests plus `test_phase2_permissions.py` | V |
| Email changes, student becomes staff, stale records | `import-directory --update`, `AccountService.move_to_record` | two identity tests | V |
| Overnight booking | schema v6, `BookingService._hours_problems`, `AvailabilityService` | two overnight tests plus `test_phase2_db.py`, `test_phase2_permissions.py` | V |
| Broad admin searches and exports at peak | streamed, capped export | two export tests, *Load* | V |

## Round 2 requirements (28 November 2026)

| Requirement | Implementation | Tests | Status |
|---|---|---|---|
| Devices: 3 types, 8-12 units each, numbered from 1; choose type then unit | seed: 10 laptops, 10 cameras, 8 audio kits; booking page device flow; `resources.device_number` unique per type | `test_round2.py::test_devices_are_chosen_by_type_then_numbered_unit_with_specs` | V |
| Device specs shown when choosing | `resources.attributes` (JSON), shown under each unit | same test | V |
| Labs and classrooms named as such, each says which | `kind_label`; admin resource table "Lab or classroom" | `test_labs_and_classrooms_say_which_they_are` | V |
| Guests choose student or staff first; relevant ID field | `/book` role step; `guest_role` from it; label by role; registration label by role | `test_booking_page_changes_with_login`, `test_registration_asks_for_a_staff_id_for_staff` | V |
| Search shows only what the role may book | `permissions.bookable_categories`; `_fits` | `test_booking_page_changes_with_login` | V |
| Labs: admin slots; staff only; private or event | `resource_slots`, `B.slot_problems`, admin slot routes | `test_round2.py` slots tests, `test_requirements_audit.py` | V |
| Events after booking a lab, places below the room's capacity (round 3: the host counts, so at most capacity - 1) | `B.host_event`, `common.event_places_problem`, `/account/bookings/<id>/host-event` | `test_event_places_stay_below_the_room_capacity_as_the_host_is_there`, `test_staff_turn_a_private_lab_booking_into_an_event` | V |
| Study rooms: students only; slots; 1 h or one 2 h booking; 2 h a day incl. back to back; 7 h a week | `B.study_room_problems`, settings | `test_two_hours_a_day_back_to_back_then_a_request`, `test_seven_hours_a_week` | V |
| Request more, accepted in admin; requests page with requests and appeals | `create(request_note=...)`, `/admin/requests` | `test_admin_approves_or_declines_extra_appointments`, `test_the_requests_page_has_every_kind_of_request` | V |
| Stores whether a user created an account | `users.is_guest`; records "Registered / Not registered"; bookings "Made as" | `test_phase1_identity.py`, `test_round2.py` | V |
| 1 no-show or 2 same day: warning; 2 on separate days: temporary ban, appointments cancelled, appeal | `B.apply_no_show_rule`, `_ban`, `lift_expired_restrictions` | `test_phase2_lifecycle.py::test_no_shows_on_one_day_warn_and_on_two_days_suspend`, `test_a_suspension_ends_by_itself`, `test_a_suspension_cancels_upcoming_event_places` | V |
| Devices up to 7 days; collection and drop-off date and time; Monday to next Monday | `max_loan_days` 7 counted in days after collection; device form | `test_device_loans_run_up_to_seven_days`, `test_multi_day_loans_follow_the_loan_limit` | V |
| Extensions: a set time or indefinite with reason and what ends it; only after a normal booking | `loan_extensions`, `DeviceService.request_extension` / `decide_extension` | `test_an_extension_to_a_new_time`, `test_an_open_ended_loan`, `test_extensions_through_the_pages` | V |
| Tidy database, no redundancy, relevant attributes | schema v7, `docs/DATABASE.md` | `test_v7_stores_no_derivable_copies`, `test_v6_upgrade_keeps_every_row_and_moves_the_copies` | V (deliberate copies listed and guarded) |
| Round 1 gaps: seed crash, ICO statement | seed, privacy page | seed test on 28 days (manual), `test_legal_pages` | V |

## Round 3 requests (28 November 2026)

| Request | Implementation | Tests | Status |
|---|---|---|---|
| Security: the system can't be exploited or broken | route-walking audit (CSRF, access, redirects, escaping, exports, hostile input); fixes listed in `docs/SECURITY_AUDIT.md` (round 3) | `test_security_audit.py` (40), `test_admin_access.py` | V |
| Tested against the dummy database of students and staff | the seeded directory people used end to end | `test_demo_database.py` (35) | V |
| Database good, no redundancy | schema v8/v9: generated role + ID pairs and `university_id`, copies removed, foreign-key indexes, no stored admin role; `docs/DATABASE.md` lists what is kept on purpose and why | `test_round2.py` (v8 structure, v7 upgrade), `test_admin_access.py` (v9 upgrade) | V |
| Full functional testing | 825 tests at the time (now 881), 94% line coverage, every route swept, load test | `docs/TEST_REPORT.md` | V |
| Structure makes sense | booking service split into modules behind one `BookingService`; admin routes a package by area | full suite unchanged | V |
| Admins authenticated with a `.env` variable of admin emails; they are staff with staff privileges, and admin privileges on top | `ADMIN_EMAILS` read from `.env` (python-dotenv) at start-up; `permissions.is_admin` (listed email + staff account linked to the staff record); schema v9 stores no admin role; `.env.example`; `flask admins`; `create-admin` for a listed staff member | `test_admin_access.py` (43) | V |
| (follows from it) admins never decide about their own things | `_own_target` guard on every admin form; `refuse_own` in the services; nobody records their own attendance | `test_admin_access.py` | V |
| Forgotten password | `/login/forgot`, `/login/reset`; `AccountService.start_password_reset` / `complete_password_reset` | `test_password_reset.py` (8) | V |

## Round 4 requests (28 November 2026)

| Request | Implementation | Tests | Status |
|---|---|---|---|
| All availability set in admin; nothing by default except what the seed sets | a new database: every opening day closed, no slots (schema v10); `seed.py` sets the demo's | `test_availability_rules.py` | V |
| Rooms: hour slots, only 08:00-20:00 | slots set per room (generate hourly runs); CHECK 08:00-20:00 in the database and the form | `test_room_slots_can_only_be_set_between_8am_and_8pm`, `test_slots_cannot_overlap_or_leave_8_to_8_in_the_database` | V |
| Device collection and drop-off only 09:00-16:00 | `DESK_HOURS`; both moments checked | `test_devices_are_collected_and_returned_9_to_4_on_their_days` | V |
| Owner's admin email in the staff records that verify registration | staff S800003 `harrytmiller42@gmail.com` in the demo directory; listed in `.env.example` | `test_the_owner_registers_as_staff_and_is_an_admin` | V |
| Discreet Admin button, uniform with Log in / Register | quiet `nav-cta` button in the top bar and on the home page, admins only | `test_admins_get_a_quiet_admin_button_like_log_in_and_register` | V |
| Guests: same rules, same stored details except a password; their bookings appear after registering | the guest record is the user row; registering upgrades it in place | `test_registering_after_guest_bookings_shows_them_in_the_account` | V |

## Round 5 requests (29 November 2026)

| Request | Implementation | Tests | Status |
|---|---|---|---|
| Finish round 4, then audit: nothing broken or exploitable | round 4 docs and tests; audit findings in `docs/SECURITY_AUDIT.md` (round 5) | full suite, crawl, HTTP run | V |
| Email notifications sufficient; error messages | collection, return, welcome, security notices, admin alerts added; `NOTIFICATION_TYPES` lists all 42 and a test checks the code against it | `test_every_notification_kind_is_catalogued`, `test_round5.py` | V |
| Login and register secure; OTP on register and guest booking | emailed 6-digit codes (hashed, 15 min, 5 tries, rate-limited, tied to the browser); lockout with a notice; the code page explains console delivery locally | `test_registration_is_confirmed_by_code_and_then_welcomed`, `test_a_lockout_is_reported_to_the_account_holder_once_a_day`, `test_password_reset.py`, `test_auth.py` | V |
| Seed fixed | `BOOKING_DB` shared with the app; Windows-safe `--reset`; UTF-8; follows every new rule; 28 dates and 7 weekdays checked | `test_seeding_works_from_another_folder_and_uses_booking_db`, `test_the_week_ahead_never_seeds_a_weekend_return`, `test_no_demo_student_has_two_devices_at_once` | V |
| No redundancy, unused code or unused columns / tables | test-only and unused helpers removed; every column and table checked for use | whole suite | V |
| Admin sets slots for study rooms and labs | room page: generate hourly runs on chosen days, add one, clear | `test_round2.py`, `test_availability_rules.py` | V |
| Collection / drop-off any time 09:00-16:00, device availability set in admin | per-device collection days (`device_days`, schema v11), bulk by kind, impact preview | `test_round5.py` (collection days) | V |
| One device at a time for students; staff request beyond 3 | `device_allowance_problems`; settings `student_max_devices` 1, `staff_max_devices` 3; request on the book page and the guest code page | `test_students_have_one_device_at_a_time`, `test_staff_have_three_devices_and_ask_an_admin_for_more`, `test_a_staff_guest_over_the_device_limit_can_send_a_request` | V |
| Confirmed rules: students' one-device limit firm; *at a time* = overlapping dates; no device series | no request path for students, and the limit holds on admin bookings, moves and approvals too (extension approvals re-check it); overlap test in `devices_held`; series refuse devices | `test_students_are_never_offered_a_request_for_a_second_device`, `test_an_admin_cannot_give_a_student_a_second_device`, `test_approving_an_extension_never_gives_a_student_two_devices`, `test_at_a_time_means_loans_whose_dates_overlap`, `test_devices_cannot_repeat_as_a_recurring_series` | V |
| Appeals, bans and requests everywhere they apply | extra study-room time, 4th device, computers, loan extensions, no-show / restriction / suspension appeals; guests from their booking link; admins alerted; undecided requests withdrawn at their start | `test_round5.py` | V |

