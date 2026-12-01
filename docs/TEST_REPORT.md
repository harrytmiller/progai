# Test report (Phases 2-4)

Phases 2-4 numbers come from runs on 26 Nov 2026; round 5 numbers (marked) from 28 Nov
2026. Both on the same Windows 11 laptop with Python 3.12.6, Flask 3.1.3 and SQLite 3.45.3.

## Commands and results

| Command | Result |
|---|---|
| `python -m pytest -q` (round 5 + the **confirmed device rules**, 29 Nov, Linux, Python 3.13) | **881 passed, 0 failed, 0 skipped**, 131 s; line coverage **94 %** (6,255 statements, 356 missed) |
| `python -m pytest -q --no-cov` with **Python 3.11** (confirmed device rules) | 881 passed |
| `python -m pytest -q` (**round 5 of changes**, final, 29 Nov, Linux, Python 3.13) | **877 passed, 0 failed, 0 skipped**, 132 s; line coverage **94 %** (6,253 statements, 356 missed) |
| `python -m pytest -q --no-cov` with **Python 3.11** (round 5) | 877 passed |
| Crawl of every page on a freshly seeded database (round 5): guest 40, student 16, staff 34, admin 400 + 3,000 | no server errors, no accessibility issues found |
| `seed.py` on 28 consecutive dates (round 5), and the week ahead seeded from each weekday | 28 of 28; no device loan ends on a weekend |
| `python seed.py`, again, and `--reset` from another folder, then `python run.py` and a run over HTTP (round 5): register the owner as staff S800003 with the console code, open the admin pages, the Requests page, log in as the demo student, lock out an account | all as expected; the welcome and lockout emails in the console |
| `python -m pytest -q` (**round 3 of changes**, final, 28 Nov, Linux, Python 3.13) | **825 passed, 0 failed, 0 skipped**, 108 s; line coverage **94 %** (5,938 statements, 340 missed) |
| `python -m pytest -q --no-cov` with **Python 3.11** (the oldest version CI tests) | 825 passed |
| The CI workflow's own lint (`ruff check --select E,F,W,B --line-length 100 --ignore E501 .`) | All checks passed (it failed on the original upload: one `lambda` in `scripts/load_test.py`) |
| Crawl of every reachable page on a freshly seeded database, as guest, student, staff and admin (3,000 admin pages) | no server errors; no duplicate ids, unlabelled fields, images without alt text or POST forms without the CSRF token |
| Upgrade of every fixture database (v3, v4, v6, v7) to v9 | every row kept, 0 quarantined, 0 broken references, integrity ok |
| `ruff check . --exclude .venv` (round 3) | All checks passed |
| `pip-audit -r requirements.txt` (round 3, with `python-dotenv`) | No known vulnerabilities found |
| `seed.py` on 28 consecutive "today" dates (round 3) | 28 of 28 succeed |
| `python seed.py` in a clean copy, then every page for guest, student, staff and admin (round 3) | `.env` created from `.env.example`; 2,739 bookings; every page 200; `flask admins` shows the demo admin as an admin |
| `python scripts/load_test.py` (round 3, 400 students, 16 workers) | 0 errors; 115 booked, 285 refused (taken); 811 a second; median wait 13 ms, p95 50 ms |
| `python scripts/load_test.py --admin-exports 2` (round 3) | 0 errors; 1,077 exports run alongside, median 0.7 ms |
| `python -m pytest -q` (**round 2 of changes**, 28 Nov, Linux, Python 3.13) | **694 passed, 0 failed, 0 skipped**, 59 s; line coverage **93 %** (5,593 statements, 366 missed) |
| `ruff check .` (round 2 of changes) | All checks passed |
| `seed.py` on 28 consecutive "today" dates (round 2 of changes) | 28 of 28 succeed (before: 16 of 28); every demo scenario present |
| `python -m pytest -q` (**round 5 final run**, 28 Nov) | **623 passed, 0 failed, 0 skipped**, 159 s; line coverage **94 %** (5,113 statements, 330 missed) |
| `python -m pytest -q --no-cov` (Phases 2-4 final run) | 600 passed, 0 failed, 0 skipped, 101 s |
| `python -m pytest -q --cov=booking_system --cov-report=term` (run just before the last regression test was added) | 595 passed, 179 s; line coverage **94 %** (4,822 statements, 308 missed; 5 files at 100 %) |
| `ruff check . --exclude .venv` (round 5) | All checks passed |
| `pip-audit -r requirements.txt` (round 5) | No known vulnerabilities found |
| `python scripts/load_test.py ...` (round 5) | see *Load* below: 0 errors up to 4,000 students from 128 threads |

Baseline before Phases 2-4: 427 tests passing (Phase 1). Phases 2-4 added 175 tests and
removed 2. The removed ones asserted behaviour the directive changed: reinstating a
cancelled booking, and an uncollected device becoming a no-show at the start. Existing
tests whose assertions encoded the old rules were updated (for example labs now booked by
staff, event titles, no-shows counted as events, a declined request now `rejected`). The
stages are described in `docs/PHASE2_4_PLAN.md`.

Coverage of the main modules (round 3 of changes): `services/booking.py` 95 %,
`services/common.py` 92 %, `services/noshows.py` 94 %, `services/resource_changes.py` 93 %,
`services/devices.py` 96 %, `services/accounts.py` 93 %, `permissions.py` 96 %,
`repositories.py` 96 %, `web/admin/` 88-99 % per module, `web/public.py` 93 %.

Coverage of the main modules (round 5): `services/booking.py` 93 %,
`services/availability.py` 96 %, `services/devices.py` 99 %, `services/analytics.py` 97 %,
`services/housekeeping.py` 97 %, `services/mail.py` 94 %, `services/accounts.py` 92 %,
`services/events.py` 93 %, `repositories.py` 95 %, `web/admin.py` 91 %,
`web/public.py` 90 %, `web/reporting.py` 91 %.

## Test files added in round 3 of changes

| File | Tests | What it proves |
|---|---|---|
| `test_security_audit.py` | 40 | every one of the 68 POST routes refuses a missing CSRF token, for visitors, students, staff and admins; private pages need a login; admin and staff pages refuse lower roles; refused admin posts change nothing; no redirect leaves the site; typed text is escaped in pages and emails; exports can't carry formulas; hostile input on every route never gives a server error; the last admin; email headers; number ranges; the secret key file |
| `test_demo_database.py` | 35 | the seeded demo database used as it is, with the directory's own people: registration and guest booking, every page for every demo role, who books what, the study-room allowance, the Requests page cleared, events hosted, open-ended loans returned, scheduled checks |
| `test_password_reset.py` | 8 | forgotten-password reset end to end, no account enumeration, code tied to the browser, rate limits, sessions ended, lockout cleared |
| `test_admin_access.py` | 43 | `ADMIN_EMAILS` (parsing, typo stops start-up, `.env` read only at a real start-up and never over the real environment); only linked staff accounts with a listed email are admins (registered on the website or by `create-admin`); admins keep staff access and book as staff; admins never decide their own requests, extensions, appeals or bookings, nor record their own attendance (services and every admin form); the last admin; admin alerts and retention; `flask admins`; the v9 upgrade of former admin accounts |

Tests added to existing files in round 3: v8 structure and the v7 → v8/v9 upgrade, stale
requests and extensions, rescheduling loans, study rooms and overnight bookings
(`test_round2.py`). Tests changed because the rule changed (admins are now staff who book):
the permission matrices, the booking-page notice for admins, "admins can't book", the
`create-admin` command and "the last admin can't be demoted" (admin access can't be given or
taken on the website at all now).

## Test files added in round 2 of changes

| File | Tests | What it proves |
|---|---|---|
| `test_round2.py` | 39 | schema v7 has no stored copies; v6 → v7 upgrade keeps every row and every count; availability slots (one or back-to-back, gaps, admin generate/add/remove with impact preview); study-room allowance (1-2 h, 2 h a day, 7 h a week) and extra-appointment requests end to end; hosting an event after booking; suspension cancels event places and binds guests; 7-day loans, desk hours, extensions (new time, open-ended, clashes, pages); open-ended loans shown everywhere without the placeholder date; Requests page; role-aware booking page, device type → unit with specs, Labs and Classrooms labels, Staff ID field |
| `test_requirements_audit.py` | 30 | one or more independent checks per requirement in the brief: who books what on every path, failed updates change nothing, past bookings locked, no double bookings (8 threads), guests and registration accepted/refused against the student and staff records, double submits, access control, closures |

Existing tests changed in round 2, and why: three-strike tests now use the two-different-days rule;
30/90-minute and 3-hour study-room bookings became whole hours; assertions on the removed
guest copy, attendee copy and `no_show_reset_at` columns now check the flag, the join and
`forgiven_at`; the settings page test uses the new settings; the guest booking page test
first chooses student or staff.

## Test files added in Phases 2-4

| File | Tests | What it proves |
|---|---|---|
| `test_phase2_db.py` | 8 | v4 → v5 upgrade keeps every row and restricts nobody; multi-day loans and holds block in the database; one penalty per source |
| `test_phase2_permissions.py` | 16 | the role matrix, person-level conflicts (rooms + event places), restrictions on every booking path |
| `test_phase2_lifecycle.py` | 37 | state machine, three-strike rule, appeals, 24 h / 48 h collection (including the DST boundary), holds, releases, days late, return reminders by calendar day, events, history protection |
| `test_phase3_admin.py` | 23 | booking search and filters, student and staff records, appeals tab, three resource tables, in-use protection, closure preview and confirm, rollback, hours changes, deactivation, hold and release controls |
| `test_phase3_analytics_home.py` | 10 | outcome rates over resolved bookings, most booked, demand vs occupancy, KPIs, underused resources, home page sections, legal pages and links |
| `test_phase4_notifications.py` | 23 | outbox statuses, claiming and retry, HTML and text with escaping, the 19 types, `.ics` validity (CRLF, escaping, folding, UTC, UID, SEQUENCE), Google links, calendar access control, scheduler lock and summary, admin run, environment names |
| `test_phase4_integrity.py` | 16 | concurrency, rollback and end-to-end journeys (below) |
| `test_phase4_adversarial.py` | 42 | the independent audit's attacks; regression tests for D14-D17 and D19-D21; type-then-unit device selection on the booking page |
| `test_real_world_risks.py` (round 5) | 23 | one owner per permission rule; admins told before they try to book; streamed and capped exports; account closure; a hold after the 48 h release (restores; refused over a new booking or after 7 days; not by a status edit); moving the next booking off a late device (page and route); a mail outage through real page requests (retries spaced, one failed connection per pass); late and day-old code emails; the "email is slow" notice on the code page; `/healthz`; outage warnings and email retry; overnight bookings on the page and in the service (room and person after midnight); directory `--update` and moving an account to another record; event places vs reschedule and admin on-behalf bookings; the write queue's bounded wait; a small burst |

Two of the round 5 tests were checked by breaking the rule they guard: with
`RESTORE_DAYS = 0` the hold-restore test fails, and without the code-expiry extension the
late-code test fails.

## Concurrency (real threads, each on its own connection; `run_together`)

Passing: many simultaneous bookings of one slot (one wins); simultaneous retries with one
idempotency key; the last event place; one device handed out once; simultaneous computer
requests for one laptop; a booking racing a closure (nothing stays confirmed on the closed
day); an approval racing a cancellation; a hold racing the 48 h release (either held with
no penalty, or released with exactly one); parallel housekeeping counting a no-show once;
parallel scheduled runs queueing each reminder once; simultaneous closures of one resource.

## Transaction rollback

A failure injected mid-operation leaves no trace in each of these: booking creation (audit
failure), cancellation (notification failure), rescheduling, no-show penalty, event sign-up,
admin move, guest linking, closure (notification failure), device auto-release, appeal
approval, device return, and event cancellation with its place cascade. No notification
row survives a rolled-back change (`test_a_refused_change_queues_no_email`,
`test_a_failed_event_cancellation_keeps_every_place`).

## End-to-end journeys (Flask test client, the real pages and routes)

| Journey | Steps checked |
|---|---|
| Student | log in → book a study room → calendar link and `.ics` → check in → scheduled run completes it |
| Computer | request a laptop → pending, no calendar file → admin approves → check out → return, 0 days late → request_received / request_approved emails |
| Restriction | three no-shows → booking refused ("restricted") → appeal → admin approves → books again |
| Resource closure | admin closure preview (nothing changed) → confirm → booking cancelled, no penalty, the student is told |
| Staff event | staff books an event with a title → student signs up → host sees the attendee → host marks absent after the end → one no-show |
| Guest | guest booking with an email code → manage page with calendar links → `.ics` by private link |

These run on the server side. There are no browser-automation tests (Playwright isn't in
the toolchain). The pages were also checked by hand in a browser against the upgraded demo
database: admin overview, records, resources, the closure impact preview (7 bookings shown,
nothing committed), scheduled checks, the calendar download, the home page and analytics
at 1280 px, and the privacy policy, terms and footer at 375 px and 1280 px (this found and
fixed D22). No console errors were seen.

## Timing

Covered: no reminder before 24 h and one at the boundary, with the Europe/London clock
change (28-29 Mar 2026); no release before 48 h and release at it; day-before return
reminder; none on the due day; one overdue reminder per calendar day, including across
midnight; none after return; no reminder burst after missed runs; days late as whole
elapsed 24 h periods.

## Load: exam-week burst (round 5)

`scripts/load_test.py` makes N students each book one 1-hour study-room slot at popular
times. The bookings go through `BookingService`, with the same rules, triggers, audit
entries and queued emails as the website. They run from W threads, each on its own
connection, all starting together, against a temporary SQLite file. *Refused* means someone
else got the slot first (an answer). *Error* means no answer ("database is locked").

Like-for-like run, same session (`ab_gate`: the write queue switched off, then on):

| Burst | Before: no queue, 5 s lock wait | After: queue, 15 s lock wait |
|---|---|---|
| 400 students, 16 threads | 0 errors; median 1 ms, p95 9 ms, worst 1.6 s; 225 bookings/s | 0 errors; median 35 ms, p95 106 ms, worst 0.16 s; 310/s |
| 2,000 students, 64 threads | **30 errors**; median 3 ms, p95 131 ms, worst 5.3 s; 207/s | **0 errors**; median 302 ms, p95 441 ms, worst 0.8 s; 204/s |
| 4,000 students, 128 threads | **171 errors**; median 4 ms, p95 3.9 s, worst 5.3 s; 209/s | **0 errors**; median 926 ms, p95 1.2 s, worst 3.4 s; 129/s |

Other runs the same day with the queue: 2,000/64 at 285/s (p95 455 ms, worst 1.0 s) and
4,000/128 at 224/s (p95 1.0 s, worst 1.9 s), so throughput varies by about 2x on this
laptop. **With two admins exporting at the same time** (broad search plus full export,
back to back: 795 exports, median 7.7 ms each) during 2,000/64: 0 errors, p95 564 ms,
worst 1.3 s, throughput 129/s. That is deliberately extreme; real admins export a few
times an hour.

What it shows: the queue trades a longer typical wait for no failures. Before, most
writers went straight through, but a few waited the full 5 s and got an error page. Now
everyone waits their turn, and the worst wait stays well under the 15 s limit. 128 people
pressing *Book* in the same instant is far beyond a realistic peak.

Limits: one laptop, one process, threads instead of HTTP requests (no web server or
network in the path), SQLite on a local SSD. Re-run it on the production server before an
exam period (command in `docs/DEPLOYMENT_GUIDE.md`).

## Not covered by automated tests

A real SMTP provider (tested against a fake server only); a real calendar client importing
the `.ics` (validated structurally against RFC 5545 rules); multi-server deployment; screen
reader testing.
