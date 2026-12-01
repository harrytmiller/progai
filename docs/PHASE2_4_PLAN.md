# Phases 2-4: gap analysis, decisions and working notes

Baseline (26 Nov 2026): 427 tests pass, schema v4, backup `../campus_booking_before_phase2.zip`.
Working rule: smallest complete change, reuse what Phase 1 built, no new dependencies.

## What Phase 1 already gives (reuse, don't rebuild)
BookingService (pipeline, codes, `_transition` single choke point, idempotency), directory
identity + guest verification, events + attendees (capacity trigger), device check-out /
return, computer approval, appeals, audit log (append-only), notification outbox, housekeeping
(request-driven + `flask housekeeping`), SVG charts + analytics, admin Loans/Appeals/Users.

## Behaviour the directive changes (Phase 1 -> Phase 2-4)
| Area | Phase 1 | Now |
|---|---|---|
| Study rooms (`study_room`) | students + staff | students only (incl. student guests) |
| Labs / classrooms | `standard` for anyone + staff modes | staff only, `staff_private` or `staff_event` (default private) |
| Admin bookings | admin books for self or anyone, rules waived | admin never books for self; on-behalf bookings follow the person's rules |
| Person conflicts | any two bookings | rooms/labs/classrooms + event attendance only (a device loan can run alongside) |
| Reinstate cancelled | admin correction | removed ("no confirmed without a new booking") |
| Reject computer request | -> cancelled | -> `rejected` (new status 9) |
| Pending requests | hold until start, then released | no automatic expiry unless `computer_request_auto_release` setting is on; stale ones shown to admins |
| Device not collected | no-show at start + grace | Day 1 (start+24h) reminder; Day 2 (start+48h) `released` + one no-show; admin hold blocks release |
| Device loans | same day | may span days (`end_date`), up to `max_loan_days` setting |
| Return | `returned`, calendar days late | still `returned` (the device "completed" state), `days_late` = whole elapsed days, idempotent |
| No-show restriction | 3 in 30 days pauses (computed) + manual flag | three-strike: `no_show_count >= max_no_shows` sets `is_restricted`; cleared by an approved appeal or an admin |
| No-show counting | recount from booking statuses | `no_show_events` rows, UNIQUE per booking / attendee (counted once) |
| Event reschedule | attendees notified, kept | attendees' registrations cancelled; they must register again |
| Hard delete of bookings | any | only bookings that haven't started (history is immutable) |

## Decisions (documented deviations / assumptions)
- Keep `returned` as the device loan's completed state (equivalent; renaming would churn data).
- Keep bookings in local wall-clock time (Phase 1 decision); system timestamps UTC.
- Extra categories from Phase 1 (`support_session`, `specialist_equipment`) keep both roles;
  shown as "Other spaces and equipment" next to the directive's three categories.
- Staff keep their department-scoped analytics (not institutional analytics).
- New policy values are settings with conservative defaults: `max_loan_days` 7,
  `computer_request_auto_release` off, collection reminder 24 h / release 48 h (directive).
- Charts stay server-rendered SVG (the project's existing charting), no Chart.js.
- "Browser end-to-end tests": full journeys through the Flask test client + manual checks in
  the browser; no Playwright (would be a new framework).

## Order of work
1. Schema v5 + migration (end_date, collected_at, released_at, release_reason, cancel_source,
   sequence, event title/description, attendee outcome/cancelled_at/manage token, rejected
   status, no_show_events, notification log columns, scheduler_runs, resource description).
2. Permission matrix in `_type_problems` + admin rules + person conflicts.
3. Events, device lifecycle (collect window, hold/release), three-strike, appeals.
4. Admin: student/staff records, booking filters, resource tables, active protection,
   closure impact preview + transactional closure.
5. Notifications (types, dedup, statuses, HTML), `.ics` + Google links, scheduled checks
   + "Run scheduled checks now".
6. Analytics KPIs, homepage, footer, privacy and terms pages.
7. Tests throughout; audit; docs.

## Status (stopped at usage limit, 26 Nov 2026)
Done: baseline (427 pass), backup zip, this plan, fixtures `tests/fixtures/schema_v4.sql` and
`tests/fixtures/seeded_v4.db` (2,564 bookings, all 8 states). No application code changed yet.

Next (advisor-reviewed):
1. schema.sql -> v5 in one edit: bookings `end_date` (copied from `booking_date` via a per-table
   copy expression in db.py `_rebuild`, abort if any bookings row is quarantined),
   `collected_at`, `released_at`, `release_reason`, `cancel_source`, `sequence`,
   `event_title`, `event_description` (no CHECKs that old rows would fail); status 9 rejected;
   NON_BLOCKING (2, 8, 9) in all four triggers + `Status.NON_BLOCKING_SQL`; CHECK
   `status_id NOT IN (5, 9) OR computer_request`; `hold_until` allowed on device types;
   overlap triggers compare `booking_date||'T'||start_time` / `end_date||'T'||end_time`;
   new tables `no_show_events` (UNIQUE source_type, source_id), `scheduler_runs`; columns
   attendees `cancelled_at`/`outcome`/`manage_token`, directory `restricted_by`, resources
   `description`, notification_logs `dedup_key` UNIQUE, related ids, `attempted_at`,
   `provider_message_id`, `html_body`, statuses + 'processing', 'retry_pending' (keep 'pending').
2. end_date as a pure refactor first (repositories overlap/active_on/count_upcoming/
   overdue_devices, `_ends_at`, `short_slot`, fingerprint, analytics minutes); 427 green.
3. Then the stages in "Order of work" above; test v3 -> v5 and v4 -> v5 upgrades.
Decisions: `max_loan_days` default 1 (today's behaviour; seed may raise it for the demo);
three-strike is prospective (migration backfills `no_show_events`, restricts nobody);
`max_no_shows` 0 = never; voiding a no-show lifts only a `three_strike` restriction;
24 h / 48 h / days_late via timeutil (DST-safe); remove the device "no-show at start+grace"
path in the same change that adds the 48 h release.

## Progress log
- Stage 1 done: schema v5 (end_date with copy expression, statuses incl. rejected, holds,
  no_show_events, scheduler_runs, notification-log columns, attendee outcome/token),
  v4->v5 and v3->v5 upgrades tested, end_date refactor through repositories/service/analytics.
- Stage 2 done: permission matrix in `_type_problems` (admins never book; study rooms
  students; labs/classrooms staff, default staff_private), restrictions on every path,
  person conflicts = rooms + event places (devices excluded), event sign-up checks them,
  ADMIN permissions drop book/join_waitlist, seed uses 12 directory staff for labs.
  Tests: tests/test_phase2_db.py, tests/test_phase2_permissions.py. Suite: 450 passed.
- Stage 3 done: state machine (rejected; cancellations final; devices never no_show /
  completed - released at 48 h or returned); `no_show_events` penalties (one per source,
  void on correction, unvoid on re-mark) + three-strike via `apply_no_show_rule`
  (`max_no_shows` 0 = never; automatic restriction lifted only below the limit, admin one
  never; exempt never restricted); collection reminder 24 h / release 48 h (DST-safe
  `timeutil.shift`), admin `hold_device` (1-30 calendar days, conflict-checked) and
  `release_device` (operational or no-show); check-out window to max(end, hold);
  `max_loan_days` enforced for multi-day loans; idempotent return, `days_late` = whole
  elapsed days; return reminder day before + overdue once per day (dedup keys); pending
  computer requests reserve the slot with no expiry unless `computer_request_auto_release`;
  approval re-runs every hard rule + restrictions; reject needs a reason; history guard
  (`_refuse_history`: ended bookings can't be moved/cancelled/edited; started ones can't be
  deleted; outcomes still allowed); `cancel_source`; events need a title, rescheduling
  bumps `sequence` and releases places; host/admin attendance marking after the event
  (staff Events page); appeals: reject needs notes, approve forgives events. Erasure
  deletes the identity's no-show events (as Phase 1 cleared the counter). Seed shows all 9
  statuses. Tests: tests/test_phase2_lifecycle.py (29). Suite: 477 passed, ruff clean.
- Stage 3 review fixes: only a NEW penalty can restrict (`may_restrict`); corrections,
  forgiveness and erasure only lift; exemption lifts an automatic restriction; collection
  window = check-in opening to max(loan end, hold) - the Day-1 reminder says whether it can
  still be collected, and a device collected under a hold is due when the hold ends;
  `_cancel` refuses finished bookings (series, closure and erasure skip them); a no-show
  release needs the booking to have started; admins are told once when an overdue device
  blocks the next booking of that unit (nothing auto-cancelled); hard delete clears no-show
  events; erased attendees can't be penalised; the upgrade forgives no-shows older than the
  old 30-day window for accounts without a university record. Suite: 486 passed.
  Open for stage 4: `confirmed_on` ignores loans spanning a closure day (OK for campus
  closures - the device is out - but a closure of that device should list them); booking
  forms have no return-date field yet (multi-day loans need `max_loan_days` > 1).
- Stage 4 done: admin Overview; booking search by name/email/institutional id/#ref with
  category (Labs and Classrooms / Study Rooms / Physical Devices), lab-or-device type,
  status, booker role, mode (type or guest), department, dates, sort, reset; Student and
  Staff records (everyone on the record incl. unregistered, counts in one SQL query, search
  and filters, pagination) with a detail view (record, account, bookings, event places,
  no-show history, appeals) and record-level restrict/lift; Appeals tab by status with
  current count, earlier appeals, notes (reject without notes is refused, not a 500);
  resources in three tables with description, specs ("Name: value") and unit number
  (duplicate refused); `change_availability` = THE path for closures, campus/resource
  hours, deactivation and resource edits: preview (rolled back) unless confirmed, impact
  recomputed inside BEGIN IMMEDIATE, refused while an affected booking is in progress or a
  device is out (RESOURCE_IN_USE), cancels with "Resource Closed / Hours Changed (detail)",
  cancel_source closure, event places, notices, audit, all or nothing; hold/release
  controls on the booking page; Loans shows uncollected and the next booking a late device
  blocks. Demo DB (v4) upgraded to v5 in place, 0 quarantined; preview checked in the
  browser. Tests: tests/test_phase3_admin.py (23). Suite: 509 passed.
  Shortcuts: the impact check runs the full rule check per not-finished booking (fine for
  hundreds; batch it if a campus has thousands); the old `confirmed_on` query was removed.
- Stage 5 done: outbox statuses queued (pending) -> processing (claimed by one worker) ->
  sent (Message-ID kept) / retry_pending / failed, stale 'processing' reclaimed after 15 min
  (possible duplicate documented in services/mail.py); every email has text + escaped HTML
  (identity, purpose, reference, resource, times, action link, support, calendar links);
  the 19 required types are named in notifications.NOTIFICATION_TYPES (now every kind) and produced
  (request_approved, booking_rescheduled and booking_cancelled always to the booker,
  event_signup_cancelled, appeal_submitted/approved/rejected, resource_closure, event-place
  reminders); env names APP_BASE_URL, SMTP_FROM, SMTP_SECURE (ssl/starttls/none),
  APP_TIMEZONE honoured (old names still work); booking_system/calendar.py: RFC 5545 files
  (UTC times, escaping, 75-octet folding, stable UID booking-<id>@<APP_BASE_URL host>,
  SEQUENCE, CANCELLED) and Google links; endpoints for the booker (login), the booking's
  private link (guests, emails) and event places; links on the account, booking and
  events pages and in emails; no file for pending or rejected requests;
  services/scheduler.py: one runner for request / cli / admin with a scheduler_runs record,
  a BEGIN IMMEDIATE lock (10 min stale), summary (checks, bookings evaluated, reminders,
  releases, completions, restrictions, errors); admin "Scheduled checks" page with "Run
  Scheduled Checks Now" (audited). Browser-checked on the demo DB. Tests:
  tests/test_phase4_notifications.py (23). Suite: 532 passed.
  Note: changing APP_BASE_URL changes calendar UIDs (a re-imported file becomes a new entry).
- Stage 6 done: analytics KPI cards (period + live), most booked (confirmed, out,
  completed, returned), demand by start hour next to occupancy, outcome rates by category
  over resolved outcomes only (completed, no-show, uncollected release counted once,
  user / admin / closure / other cancellations), underused resources over the last 30 days
  (rooms: completed+confirmed vs opening hours minus closures; devices: physical loan time
  vs the whole window; activation from the audit log; zero available not ranked), category
  filter; existing SVG charts reused. Homepage: hero with Log in / Register / Book as a
  guest, live availability per category (free now vs tomorrow 10:00), 5-step how it works,
  rules by role, devices, no-shows and appeals, FAQ; footer with navigation, categories,
  guidance, support (SUPPORT_CONTACT only if set), privacy, terms, accessibility.
  /privacy-policy and /terms-of-service as drafts for approval (proposed lawful bases incl.
  public task, Article 9 note for "Accessibility requirement", rights, ICO fee wording,
  items to approve), linked from footer, register, guest booking and login. Email footer
  no longer names a help desk that doesn't exist. Tests: tests/test_phase3_analytics_home.py
  (10). Suite: 542 passed. Browser-checked on the demo DB.
- Stage 7-8 done: tests/test_phase4_integrity.py (16: races for computer requests,
  booking vs closure, approval vs cancellation, hold vs 48 h release, parallel scheduler
  runs; rollbacks of auto-release, appeal approval, return, event cancellation; six
  journeys through the real pages) and tests/test_phase4_adversarial.py (38: the audit's
  attacks plus regressions D14-D17). The independent audit found D14-D17 (device
  reminder wording, NULL due time crash, scheduler_runs growth, unit order), all fixed.
  Documents written: IMPLEMENTATION_REPORT (with the defect register and readiness),
  REQUIREMENTS_TRACEABILITY, SECURITY_AUDIT (with the role matrix), TEST_REPORT,
  BOOKING_STATE_MACHINE, DEPLOYMENT_GUIDE, ADMIN_USER_GUIDE, DATA_PROTECTION_REVIEW;
  README and AI_USE updated. Final: 596 passed, 94 % coverage, ruff and pip-audit clean.
  Readiness: ready for controlled institutional testing; production waits on SMTP and
  institutional approvals.
- Final review (advisor): D19 attendee emails carried the host's private link (owner only
  now); D20 admin booking form gained a return date (multi-day loans creatable and kept on
  edit); D21 accounts without a record aren't told to appeal; D22 legal notice and footer
  layout fixed after a 375 px / 1280 px browser check; type-then-unit device selection
  verified on the booking page. Final: 600 passed, ruff clean.
- Round 5 (28 Nov 2026): architecture review and real-world risks. Permissions given one
  owner; reporting shared; a named account-closure operation; BookingService split into
  availability (read-only) and device circulation; old CSS removed. Risks: load measured
  (lock errors from 64 writers; fixed with a write queue: 0 errors at 4,000/128);
  mail and scheduler outages surfaced (/healthz, Overview, code page) and handled (late codes
  extended, stale ones dropped, retry); late returns solved by moving the next booking;
  the 48 h hold made independent of the job's timing; event overlap confirmed refused on
  every path; directory --update and moving an account; overnight bookings (schema v6);
  exports streamed and capped; admins told up front that they don't book; email retries
  spaced out (a final review found an outage used them up in seconds). Defects D23-D29.
  Final: 623 passed, 94 % coverage, ruff and pip-audit clean.
