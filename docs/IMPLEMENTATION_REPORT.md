# Implementation report: Phases 2-4

> Historical report of Phases 2-4 and round 5. Later rounds changed some rules - notably
> admins are now staff listed in `ADMIN_EMAILS` who book as staff (round 3), and no-shows
> follow the two-different-days rule (round 2). `docs/CHANGES.md` lists every change since.

## Executive summary

Phases 2-4 of the directive are implemented on top of Phase 1, in the same stack (Flask,
SQLite with hand-written SQL, no new runtime dependencies):

* booking workflows and the resource lifecycle;
* the admin suite, analytics, home page and legal pages;
* notifications, calendar files, the scheduler;
* an independent audit.

Over Phases 2-4 the suite went from 427 to **600 passing tests, with 94 % line coverage**. Ruff and
`pip-audit` are clean. Development and the independent audit found 22 defects
(register below), all fixed with regression tests. No known critical or high
defects remain.

**Round 5 (28 Nov 2026)** acted on an architecture review and a list of real-world risks
(section below). The suite is now **623 passing tests, 94 % line coverage**, with ruff and
`pip-audit` clean. Seven more defects were found and fixed (D23-D29), the worst being
"database is locked" errors under an exam-week burst.

**Readiness: ready for controlled institutional testing.** It is *not yet* ready for
production. That still needs external configuration (a real SMTP provider, HTTPS hosting,
the directory import) and institutional approval of the data-protection items in
`docs/DATA_PROTECTION_REVIEW.md`. Both are documented in `docs/DEPLOYMENT_GUIDE.md`.
Nothing found blocks the pilot.

## Starting point

Phase 1 (`docs/PHASE1_REPORT.md`) provided:

* identities verified against the directory, guests linked to the same identity;
* one `BookingService` with stable error codes;
* overlap triggers, `BEGIN IMMEDIATE` transactions, idempotency keys;
* device loans with a no-show at start + grace;
* windowed no-show pauses, appeals, staff events, the outbox, housekeeping, analytics.

That was 427 passing tests and schema v4.

## What changed, by area

| Area | Main changes | Key files |
|---|---|---|
| Schema v5 | `end_date` (multi-day loans), collection and release fields, `cancel_source`, `sequence`, event title and description, status 9 `rejected`, `no_show_events`, `scheduler_runs`, outbox status and dedup columns, attendee outcome, directory `restricted_by`, resource description; overlap triggers cover multi-day loans and holds | `schema.sql`, `db.py` (copy expressions, `_backfill_v5`, checks) |
| Permissions | the role matrix in the service; restrictions on every path; person-level conflicts across rooms and event places | `services/booking.py`, `permissions.py` |
| Lifecycle | state machine; three-strike on the identity; 24 h / 48 h collection; holds and releases; days late; return reminders; history protection; event cascades; host attendance | `services/booking.py`, `services/events.py`, `services/appeals.py` |
| Admin suite | overview, search and filters, student and staff records, appeals tab, three resource tables, one safe path for every availability change | `web/admin.py`, `templates/admin/`, `BookingService.change_availability` |
| Analytics | KPIs, most booked, demand vs occupancy, outcome rates by category, underused resources | `services/analytics.py`, `_analytics_body.html` |
| Public pages | home page sections with live availability; footer; privacy policy and terms (drafts for approval) | `templates/home.html`, `base.html`, `privacy_policy.html`, `terms_of_service.html` |
| Notifications | statuses with worker claims, HTML + text, the 19 types, the brief's environment names | `services/notifications.py`, `services/mail.py`, `templates/email/` |
| Calendar | RFC 5545 files, Google links, access-controlled downloads | `calendar.py`, routes in `web/account.py` and `web/public.py` |
| Scheduler | one locked, recorded runner for request / cron / admin; admin page | `services/scheduler.py`, `admin/scheduled_checks.html` |

## Round 5: architecture clean-up and real-world risks (28 Nov 2026)

### Architecture

| Review item | What was done | Where | Evidence |
|---|---|---|---|
| One application-level owner per permission rule | `permissions.py` owns "who may book" (`role_can`; admins have no `book` permission) and "who may record attendance" (`can_record_attendance`). The staff attendance page, `BookingService` and `EventService` all call it. Database triggers still guard the critical invariants. | `permissions.py`, `services/booking.py`, `services/events.py`, `web/staff.py` | `test_attendance_is_one_rule_for_the_page_and_the_service`, `test_admin_is_not_a_role_anyone_can_hold` (renamed in round 3), `test_admins_book_as_staff_and_are_shown_where_to_book_for_others` (renamed in round 3) |
| Shared reporting module | Analytics filters, chart preparation and CSV exports moved out of `web/admin.py`. Admin and staff blueprints keep their own access rules. | `web/reporting.py` | analytics and export tests |
| Named operation for account closure | `BookingService.cancel_for_account_closure` replaces the account service's call to the private `_cancel`. It runs inside the erasure transaction (asserted). | `services/booking.py`, `services/accounts.py` | `test_closing_an_account_cancels_only_what_is_still_to_come`, erasure tests |
| Split `BookingService` by responsibility | Read-only availability first (`AvailabilityService`), then device circulation (`DeviceService`). Create, reschedule and cancel stay in `BookingService`, easy to trace. One-line delegates keep every existing caller working. | `services/availability.py`, `services/devices.py` | full suite, no caller changed; coverage 96 % and 99 % |
| Remove the old homepage mock-up CSS | Unused rules removed after checking every template and the rendered pages. | `static/style.css` | browser check |
| Plain functions and small classes | No new interfaces, frameworks or dependencies. | | |

### Real-world risks

| Risk | What was done | Evidence |
|---|---|---|
| Exam-week burst on SQLite (unmeasured) | Measured with a new load script. From 64 simultaneous writers some bookings failed ("database is locked"). Writers now wait one at a time on a blocking lock, up to 15 s; if it is still busy the person sees "busy, nothing was changed, try again" (503). | `docs/TEST_REPORT.md` *Load* (service level, one process): 0 errors at 4,000 students / 128 threads (was 171); `test_writers_queue_then_get_the_busy_answer`, `test_the_exam_week_burst_gets_everyone_an_answer` |
| Mail relay outage: codes expire before delivery | Retries are spaced over about 2.5 hours, and a delivery pass stops at the first failed connection (before, page views used up all 5 attempts in seconds: D29). A code that goes out late stays valid for its full lifetime from sending; code emails more than 24 h old are not sent. The code page says email is slow; the admin Overview warns; `/healthz` reports `degraded`; Outbox has *Retry failed emails*. | `test_a_mail_outage_does_not_use_up_the_retries_in_seconds`, `test_a_code_sent_late_is_valid_for_its_full_lifetime`, `test_a_code_email_a_day_old_is_never_sent`, `test_people_waiting_for_a_code_are_told_when_email_is_slow`, `test_health_shows_late_checks_and_delayed_email_without_personal_data`, `test_admins_see_outages_and_can_retry_failed_email` |
| Scheduled worker outage: reminders, releases and no-shows run late | `/healthz` and the Overview warn after 15 minutes without a completed run. Catch-up was already idempotent. A late release no longer changes an outcome (next row but one). | same tests |
| Late device return when the next borrower has reserved it | Loans marks the next booking *At risk* and lists free units of the same type; *Move to this unit* re-checks it like a new booking, tells the person and audits it. | `test_a_late_return_is_solved_by_moving_the_next_booking` |
| Hold asked for just after the 48 h deadline refused if the worker hadn't run | Reproduced (D23). A hold now restores a booking released in the last 7 days if nobody has booked the unit since, and voids its no-show. A status edit still can't. | `test_a_hold_after_the_automatic_release_restores_the_booking`, `test_a_release_is_not_undone_over_a_new_booking_or_after_a_week` |
| Student joins a lab event during their own study-room booking | **Not reproducible: already refused on every path.** Sign-up, booking, reschedule and admin on-behalf booking all check the person; guests can't take event places, and account holders can't book as guests. Regression tests added for the two paths that had none. | `test_an_event_place_blocks_a_reschedule_into_it`, `test_an_event_place_blocks_a_booking_an_admin_makes_for_them`, `test_an_event_place_and_a_room_cannot_overlap`, `test_a_room_booking_blocks_an_overlapping_event_place`, `test_registered_people_must_log_in_instead_of_booking_as_a_guest` |
| Changed email, student becomes staff, stale records | `import-directory --update` corrects records and the linked account follows (clashes reported, not applied). *Move to another university record* on the account page keeps bookings and history. | `test_import_update_corrects_records_and_reports_clashes`, `test_a_student_who_becomes_staff_keeps_their_account` |
| Overnight 10 pm-2 am booking impossible | Schema v6: a room booking may end the next day (at most 24 h) where the room is open continuously across midnight. Availability, clashes and person checks cover both days; the booking page shows "(next day, ...)"; the seed adds a 24-hour study room. | `test_a_24_hour_room_can_be_booked_across_midnight_on_the_page`, `test_an_overnight_booking_holds_the_room_and_the_person_after_midnight`, `test_rooms_cross_midnight_only_where_open_overnight`, `test_room_bookings_go_no_further_than_the_next_morning` |
| Broad admin searches or exports during peak | Exports stream and are capped at 50,000 rows per file (with a message to narrow the dates). Measured during the burst: no errors. | `test_exports_are_streamed_and_formulas_neutralised`, `test_an_export_over_the_cap_asks_for_a_narrower_range`, *Load* |

The two rules the review asked to decide:

* **An event place during your own booking: refused.** One person can't be in two places;
  the message names the clash.
* **A hold just after 48 hours:** what counts is when the admin asks, not when the job ran.
  Seven days (`devices.RESTORE_DAYS`) keeps no-show counts settled within a week.

## Major decisions (conservative readings of the directive)

* **"Returned" is the completed state for devices.** It keeps the existing data meaningful.
  A device is never a no-show or completed.
* **Collection window** runs from check-in opening until the loan ends, or until a hold ends
  if later. The 24 h reminder says honestly whether the device can still be collected. A
  device collected under a hold is due when the hold ends.
* **Three-strike is prospective.** The upgrade restricts nobody. Only a new penalty can
  restrict; corrections, forgiveness, exemption and erasure only lift an automatic
  restriction. `max_no_shows = 0` means never.
* **Pending computer requests never expire** unless the setting is on (then: no penalty).
* **`max_loan_days` defaults to 1** (same day, as before). If an admin raises it, loans
  over several days can be booked from Admin › Bookings (a return date field). The
  student booking form still books same-day loans.
* **Availability changes are previewed** and applied only on confirmation. A change that
  breaks nothing applies at once.
* **Charts** use the existing server-rendered SVG library, so no second chart library and
  the strict CSP still holds.
* **Legal pages are drafts**: they mark every item that needs institutional approval and
  claim no exemption and no compliance.

## Security and UX improvements

* Server-side role matrix; admins can't book for themselves; restrictions on every path.
* Calendar downloads are access-controlled.
* Escaped HTML emails.
* An audit entry for every new admin action.
* Clear impact pages before anything destructive.
* Honest reminders.
* Calendar links on every confirmed booking.
* A home page that explains the rules.

Details are in `docs/SECURITY_AUDIT.md`.

## Defect and resolution register

Severity is judged by impact on data or rules: High, Medium or Low.

| # | Defect | Sev. | Root cause | Resolution | Regression test | Verified |
|---|---|---|---|---|---|---|
| D1 | `max_loan_days` never enforced: multi-day loans were capped only by the minutes limit | High | setting added but no rule read it | loan-days rule for multi-day loans | `test_multi_day_loans_follow_the_loan_limit`, `test_return_reminders_follow_calendar_days` | ✅ |
| D2 | Correcting, forgiving or erasing a no-show could *restrict* someone (e.g. a migrated record over the limit) | High | one function both restricted and lifted | `may_restrict` only for new penalties | `test_correcting_a_no_show_never_restricts` | ✅ |
| D3 | Day-1 reminder sent after collection was impossible; a device collected under a hold was immediately overdue | High | collection window and due time not tied to the hold | message states what is possible; due time = hold end | `test_collection_closes_when_the_loan_ends_without_a_hold`, `test_a_device_collected_under_a_hold_is_due_when_the_hold_ends` | ✅ |
| D4 | Closure, series cancellation and erasure could cancel a booking that had already finished | Medium | history guard in some callers, not in `_cancel` | guard moved into `_cancel`; batch callers skip finished bookings | `test_a_closure_never_cancels_a_booking_that_already_happened` | ✅ |
| D5 | A no-show release was possible before the booking started | Medium | missing timing check | refuse until started | `test_a_no_show_release_needs_the_booking_to_have_started` | ✅ |
| D6 | Hard delete left no-show events; an erased attendee could still be penalised | Medium | erasure didn't cover the new table | delete by identity; refuse marking erased attendees | `test_erasure_clears_event_absences_and_stops_new_ones` | ✅ |
| D7 | The upgrade would restrict accounts without a record from old no-shows | Medium | count-based restriction with no stored flag | backfill forgives no-shows older than the old 30-day window | `test_upgrade_counts_only_recent_no_shows_for_accounts_without_a_record` | ✅ |
| D8 | Exempting a person did not lift an automatic restriction | Medium | lift only below the count | lift when exempt; the exemption route applies the rule | `test_making_someone_exempt_lifts_an_automatic_restriction` | ✅ |
| D9 | No admin notice when an overdue device blocked the next booking | Medium | not implemented | notice to every admin, once per pair; nothing cancelled | `test_admins_are_told_once_when_a_late_device_blocks_the_next_booking` | ✅ |
| D10 | Rejecting an appeal without notes crashed the admin page (500) | Medium | route caught only `BookingError` | catch `ValidationError`, show the message | `test_appeals_tab_shows_count_history_and_filters` | ✅ |
| D11 | Deleting a started booking showed a 404 page | Low | route mapped every refusal to 404 | 404 only for not found; otherwise a message | covered by `test_finished_bookings_cannot_be_changed_or_cancelled` (service) | ✅ |
| D12 | Clean-up script removed a class header in `repositories.py` | Medium (caught before release) | text slice ran past a class boundary | restored from backup; the full suite caught it; checkpoint zip rebuilt | full suite | ✅ |
| D13 | Email footer named a help desk that doesn't exist | Low | invented contact wording | generic wording; `SUPPORT_CONTACT` setting shown only when set | `test_home_page_explains_the_portal` (footer) | ✅ |
| D14 | Device reminder said "check in" | Low | one text for every type | wording by type | `test_device_reminders_say_collect_not_check_in` | ✅ |
| D15 | A device row without a stored due time would crash every housekeeping run and the admin pages | Medium | the schema allows NULL; readers assumed a value | one fallback in `BOOKING_SELECT` (due at the booking's end) | `test_a_device_loan_without_a_stored_due_time_is_still_handled` | ✅ |
| D16 | `scheduler_runs` grew without limit (a row every few minutes) | Low | no retention | cleared after 90 days | `test_old_scheduler_runs_are_cleared` | ✅ |
| D17 | Units listed by name ("#10" before "#2") | Low | ORDER BY name | ORDER BY device number | `test_device_units_are_listed_in_number_order` | ✅ |
| D18 | Demo seed queued about 260 emails for replayed history; home page sample showed labs to students | Low | `_cancel` now always notifies; sample unfiltered | `notify=False` in the seed; sample = study rooms | `test_seed_is_repeatable_and_consistent`; browser check | ✅ |
| D19 | Emails to people with an event place carried the host booking's private link (the token serves that booking's calendar file, and for a guest booking its manage page) | Medium | the notifier added the booking's token link for every recipient | the token link only for the booking's owner; attendees get the event's login-protected calendar link | `test_an_event_place_email_never_carries_the_hosts_private_link` | ✅ |
| D20 | No page could create a multi-day loan, and editing one would have reset its return date | Medium | the admin form had no return date field | return-date field on the admin booking form (new and edit) | `test_admins_can_create_and_keep_a_multi_day_loan` | ✅ |
| D21 | An older account with no university record, restricted by count, was told to appeal, but appeals need a record | Low | one message for both cases | the message tells them to contact the team | `test_an_account_without_a_record_is_not_told_to_appeal` | ✅ |
| D22 | Legal-page notice squeezed into columns on mobile; footer headings sat beside their lists | Low | the flash style lays out each inline element as a flex item; an older footer rule won | notice text wrapped in one element; a more specific footer rule | browser check at 375 px and 1280 px | ✅ |
| D23 | A hold asked for just after the 48 h deadline was accepted or refused depending on whether the scheduled job had run yet | Medium | holds accepted only confirmed bookings | a hold restores a booking released in the last 7 days if the unit is still free | `test_a_hold_after_the_automatic_release_restores_the_booking`, `test_a_release_is_not_undone_over_a_new_booking_or_after_a_week` | ✅ |
| D24 | Under a burst some bookings failed with "database is locked" (30 of 2,000; 171 of 4,000, service-level load test) | High | SQLite's lock wait polls, so under contention some writers lost repeatedly and passed the 5 s timeout | writers in the process wait one at a time on a blocking lock; 15 s wait; the friendly 503 stays for the rest | `test_writers_queue_then_get_the_busy_answer`, `test_the_exam_week_burst_gets_everyone_an_answer`, *Load* in `docs/TEST_REPORT.md` | ✅ |
| D25 | During a mail outage a code could expire before its email arrived | Medium | expiry fixed when the code was made | expiry runs from when the email is actually sent; codes over 24 h old aren't sent | `test_a_code_sent_late_is_valid_for_its_full_lifetime`, `test_a_code_email_a_day_old_is_never_sent` | ✅ |
| D26 | A broad bookings export loaded every row and built the whole file in memory | Medium | `limit=None` and one big string | streamed; at most 50,000 rows per file | `test_exports_are_streamed_and_formulas_neutralised`, `test_an_export_over_the_cap_asks_for_a_narrower_range` | ✅ |
| D27 | Admins were shown a booking button that always failed | Low | the page predated "admins don't book" | a notice with a link to book for someone; booking kinds shown to staff only | `test_admins_book_as_staff_and_are_shown_where_to_book_for_others` (renamed in round 3); browser check | ✅ |
| D28 | A changed email in the institution's export couldn't be applied, and a student who became staff needed a new account | Medium | the import never updated; no way to move an account | `import-directory --update`; *Move to another university record* | `test_import_update_corrects_records_and_reports_clashes`, `test_a_student_who_becomes_staff_keeps_their_account` | ✅ |
| D29 | During a mail outage, ordinary page views used up an email's 5 attempts within seconds, so it was marked failed almost at once (and each page tried every queued email) | Medium | every request delivered the outbox, with no wait between retries and no stop when the relay was down | retries spaced 5, 20, 45, 80 minutes; a pass stops at the first failed connection | `test_a_mail_outage_does_not_use_up_the_retries_in_seconds` (failed before the fix: `('failed', 5)`) | ✅ |

## Remaining limitations

* **No real SMTP send yet** (fake server only) and no import into a real calendar app.
  These are the first production checks.
* **Record search** runs when a field changes or on submit, not on every keystroke.
  There is no separate loading indicator (pages are server-rendered).
* **Journeys** are tested through the Flask client plus manual browser checks. There is
  no browser automation and no screen-reader audit (WCAG 2.2 AA is a target, not a
  certification).
* **The impact check** runs the full rule check per unfinished booking. That is fine for
  hundreds of bookings; batch it for very large campuses.
* `event_attendees.manage_token` (added in v5) is unused: event places are for students
  with accounts, so there is no guest sign-up link (the directive doesn't require one).
* **Hosts of staff events** still need to check in to their own event when check-in is
  required (Phase 1 behaviour, kept). The institution may want hosts exempt.
* **Erasure clears no-show records** (Phase 1 behaviour, kept). See
  `docs/DATA_PROTECTION_REVIEW.md`.
* **SQLite** suits a single server. Measured capacity is in `docs/TEST_REPORT.md` (*Load*);
  the write queue is per process, so run one server process with threads. For several
  servers see `docs/FUTURE_WORK.md` (PostgreSQL).
* **Overnight bookings** are for rooms open continuously across midnight, at most 24 hours.
  Device loans keep their own multi-day rule.
* **A late return** is solved by an admin moving the next booking; nothing is reassigned
  automatically.
* **Email is delivered after each request.** If the relay hangs (rather than refusing), the
  page that tries to deliver waits up to the 10 s SMTP timeout, once per pass.
* **Tested at service level only, not through their admin pages:** *Move to another
  university record* and a hold that restores a released booking (their routes reuse the
  existing error handling). No overnight booking was made on the live demo, because the
  demo database predates the 24-hour room; it was made through the page in the tests.

## Readiness assessment

Assessed against the directive's three classes:

* **Ready for controlled institutional testing: yes.** The evidence: every Definition of
  Done item has an implementation and tests (`docs/REQUIREMENTS_TRACEABILITY.md`); 623
  tests pass (28 Nov 2026), including the concurrency, rollback, adversarial, journey and
  load tests; no known critical or high defects; the upgrades preserved data on the v4
  fixture and the demo database (v5 to v6: 2,564 bookings, nothing quarantined).
* **Ready for deployment subject to external configuration and approval:** not yet
  claimed. Two things remain open: a real SMTP send, and the approvals listed in
  `docs/DATA_PROTECTION_REVIEW.md` (controller, lawful bases, ICO fee assessment,
  retention). These are not code blockers, but they must be done and checked before
  production.
* **Not ready due to unresolved blockers:** no.
