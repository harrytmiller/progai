# Deployment and configuration guide

The app is Flask + SQLite and needs Python 3.11+. It was tested with Python 3.12.6,
Flask 3.1.3 and SQLite 3.45.3.

## 1. Install and start

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt        # Windows (.venv/bin on Linux)
copy .env.example .env          # (cp on Linux) then edit it: ADMIN_EMAILS and the rest
flask --app run import-directory staff.csv --role staff        # the staff records
flask --app run admins                                         # who ADMIN_EMAILS makes an admin
flask --app run create-admin --email you@uni.ac.uk             # first admin (asks for a password)
.venv/Scripts/python -m pip install waitress                   # a production WSGI server
waitress-serve --port 8000 --threads 8 wsgi:app
python run.py                                                  # development only
```

**Settings file.** The app reads `.env` next to `run.py` when it starts (python-dotenv). A
variable set in the real environment wins over the file. Keep `.env` out of version
control (it is in `.gitignore`) and readable only by the account that runs the app: in
production it holds the secret key and SMTP password.

**Admins.** Admin access comes only from `ADMIN_EMAILS`: the university email addresses of
the members of staff who run the system, separated by commas. Each needs a staff account
linked to their staff record - they register as staff on the website like anyone else
(identity checked against the staff directory, confirmed by an emailed code), or, for the
first admin before email works, `flask --app run create-admin --email ...` makes the
account from their staff record. They keep their staff access and get the admin pages on
top. To remove an admin, take the address out of `ADMIN_EMAILS` and restart: nothing in
the database changes. An address that isn't an email address stops the app starting, so a
typo can't silently leave someone out; an empty list is allowed (and logged), but then
nobody can open the admin pages. List **at least two** admins: an admin never decides
about their own bookings, requests, extensions or appeals, so someone else must.

**One process, several threads.** SQLite takes one write at a time. Inside a process,
writes wait one at a time on a blocking lock (`db._write_gate`), and each waits
up to `db.LOCK_WAIT_SECONDS` (15 s) before the person gets a "Busy right now, nothing was
changed, try again" page (HTTP 503 with `Retry-After`). Run **one** waitress process with
threads; a second process still works (SQLite's own lock wait covers it) but its writers
don't share the queue. Measured capacity is in `docs/TEST_REPORT.md` (Load): about 130-350
bookings a second on the development laptop (it varies run to run), with no errors at 4,000
students and 128 simultaneous writers. That test runs the booking service directly, in one
process; it doesn't include the web server, the network or a separate cron process. Re-run `python scripts/load_test.py` on the production server before
an exam period.

**Monitoring.** `GET /healthz` returns JSON with counts only (no personal data):
`status` is `ok`, `degraded` (scheduled checks late or email backing up; still HTTP 200 so
the site keeps serving) or `down` (database unreachable; HTTP 503). Point the institution's
monitor at it and alert on anything but `ok`.

`/healthz` answers only monitors: requests from `HEALTH_ALLOWED_NETWORKS` (by default this
machine only, `127.0.0.1/32,::1/128`) or carrying `Authorization: Bearer <HEALTH_TOKEN>`.
Everyone else gets a 404. Behind a reverse proxy, set `TRUST_PROXY_HOPS` so the real client
address is used.

**General rate limit.** On top of the login, code and reset limits, each client address may
make `RATE_LIMIT_REQUESTS` requests (default 300) and `RATE_LIMIT_WRITES` form submissions
(default 60) per `RATE_LIMIT_WINDOW` seconds (default 60); over that, a "too many requests,
nothing was changed" page (HTTP 429 with `Retry-After`). Counts are kept per server process,
so run one process with threads, and keep a limit at the reverse proxy as well.

**Password recovery needs Redis.** Without `RESET_REDIS_URL` and the
`password-reset-worker` command, no reset token can be sent: the app logs a warning at
start-up and the reset pages say recovery isn't available on this server.

**Data retention runs from the scheduler.** `flask --app run housekeeping` (cron or Task
Scheduler) applies every retention rule with no website traffic. Audit records older than
`audit_retention_days` (default 6 years, never less than one) are deleted; the database
itself refuses to delete anything newer. **Backups and log files are outside the app**: the
upgrade copies (`bookings.db.bak-vN`), database backups and `logs/app.log*` hold personal
data, so the institution must set and apply their retention period.

Development demo data: `python seed.py --reset` (never in production).

**Availability starts empty.** A new database has nothing bookable until an admin sets it:
slots for each study room, lab and classroom (Admin › Manage resources, between 08:00 and
20:00), and opening hours for specialist equipment and support sessions (Admin ›
Availability). Devices need nothing: they are collected and returned 09:00-16:00 on any
day. Closures apply to everything.

## 2. Database migrations

There is no separate migration command. On start-up `init_db` reads `PRAGMA user_version`
and upgrades the database in place, from v3, v4 or v5 to **v6**:

1. A copy is written next to the file first (`bookings.db.bak-v5` from v5).
2. Each changed table is rebuilt in one transaction. New columns are filled by copy
   expressions or backfills, for example `end_date = booking_date`, `collected_at` from
   check-in, and the old no-shows become `no_show_events`.
3. Checks then run: no overlapping active bookings, every booking's type suits its
   resource, no foreign-key violations. If any check fails, the upgrade rolls back and the
   app does not start.
4. A row that can't be carried over is kept in `migration_quarantine` (as JSON). If every
   row of a non-empty table would be quarantined, the upgrade is refused instead.

The upgrade restricts nobody. Directory counts are recounted from the events. For accounts
without a university record, no-shows older than the old 30-day window are marked
forgiven, so the no-show rule applies to new no-shows only. Tested on the v4 fixture
(`tests/fixtures/seeded_v4.db`, 2,564 bookings) and on the demo database: 0 rows
quarantined.

**v7** (this round) adds `resource_slots` and `loan_extensions`, study-room request notes
and suspension end dates, and removes the stored copies listed in `docs/DATABASE.md`. The
upgrade converts them in place: guest bookings keep `booked_as_guest`, staff departments
become keys, an old automatic restriction becomes the no-show rule's (with no end date,
so an admin or an appeal lifts it), and `max_loan_days` 1 becomes 7. Tested on a seeded v6
database (`tests/fixtures/seeded_v6.db`): every row kept, nothing quarantined, every
no-show count and days-late figure unchanged.

**v10** stores availability only as an admin sets it: a new database starts closed, and a
room's slots must lie within 08:00-20:00. Upgrading keeps any slot outside that in
`migration_quarantine` (the log says how many) - set those rooms' slots again on their pages.

**v11** adds each device's collection days (`device_days`). Upgrading gives every existing
device all seven days, so nothing that could be booked before is refused; narrow them on
each device's page (a tick box gives every unit of that kind the same days). A device added
after the upgrade has none until an admin ticks some.

**v8** derives every "role + ID" pair from role-specific foreign keys (no-show events,
appeals, event places) and adds the missing foreign-key indexes. **v9** stores no admin
role: an account that was an admin becomes a staff account, linked to the staff record with
the same email when there is one (then listing that email in `ADMIN_EMAILS` keeps its
admin access); one with no staff record stays an unlinked staff account without admin
access, and the upgrade log names it. To make it an admin again, import the person's staff
record, list the email in `ADMIN_EMAILS` and run `flask --app run create-admin --email ...`:
it links the existing account to the record (its history stays) and sets the new password. Both were tested on the v7 fixture
(`tests/fixtures/seeded_v7.db`): every row and ID kept, nothing quarantined.

v6 only widens one rule (a room booking may end the next morning, see
`docs/BOOKING_STATE_MACHINE.md`); no data changes. On the demo database (2,564 bookings,
165 users) the v5 to v6 upgrade kept every row and quarantined none.

**Back up before upgrading in production.** Stop the app, copy `bookings.db`, start the
new version and check the log line `Upgrading database schema from version N to 11` (and,
from before v9, any line about a former admin account). To recover, stop the app and
restore the copy (or the `.bak-vN` file written next to the database).

## 3. Environment variables

Set them in the environment or in `.env` (see section 1 and `.env.example`).

| Variable | Default | Production |
|---|---|---|
| `ADMIN_EMAILS` | empty: nobody can open the admin pages | **the admins' staff email addresses**, comma-separated (at least two); restart after changing |
| `APP_ENV` | `development` | `production` (start-up refuses demo settings) |
| `SECRET_KEY` | generated into `instance/secret_key` | **required**: long random value |
| `APP_BASE_URL` (or `BASE_URL`) | `http://127.0.0.1:5000` | **required**: public https address, used in email links and as the calendar UID domain (changing it later makes re-imported calendar files new entries) |
| `APP_TIMEZONE` (or `INSTITUTION_TZ`) | `Europe/London` | the institution's zone; bookings are local wall-clock times |
| `BOOKING_DB` | `bookings.db` | path on persistent storage (a relative path is inside the project folder; `seed.py` uses the same file) |
| `MAIL_BACKEND` | `console` (logs emails) | **`smtp`** |
| `SMTP_HOST` / `SMTP_PORT` | `localhost` / `25` | the provider's host, e.g. port 587 or 465 |
| `SMTP_SECURE` | `none` | `starttls` (587) or `ssl` (465). `SMTP_STARTTLS=1` still means starttls |
| `RESET_REDIS_URL` | unset | URL for the password recovery queue and limits. Use a dedicated Redis 6.2+ database. |
| `SMTP_USER` / `SMTP_PASSWORD` | unset | from a secret store, never committed |
| `SMTP_FROM` (or `MAIL_SENDER`) | `bookings@uni.example` | the university's sending address |
| `SESSION_COOKIE_SECURE` | off | `1` (HTTPS only) |
| `TRUST_PROXY_HOPS` | 0 | number of reverse proxies in front (for rate limits) |
| `RATE_LIMIT_REQUESTS` / `RATE_LIMIT_WRITES` / `RATE_LIMIT_WINDOW` | 300 / 60 / 60 | general per-client limit (0 requests = off) |
| `HEALTH_ALLOWED_NETWORKS` | `127.0.0.1/32,::1/128` | networks whose monitors may read `/healthz` |
| `HEALTH_TOKEN` | unset | optional bearer token (32+ random characters) for a monitor elsewhere |
| `BOOKING_LOG` | `logs/app.log` | log file; keep it access-controlled |
| `SUPPORT_CONTACT` | unset | support text shown in the footer, FAQ and terms (nothing is shown if unset) |
| `DATA_CONTROLLER` / `DPO_CONTACT` | unset | shown in the privacy policy (shown as *[to confirm]* until set) |
| `ARGON2_TIME_COST` / `_MEMORY_KIB` / `_PARALLELISM` | 3 / 65536 / 4 | password hashing cost |

Other settings live in the database, under **Admin › Settings**: limits, check-in window,
`no_show_ban_days` (14; 0 = never suspend), `max_loan_days` (7), the study-room allowance
(`study_room_daily_minutes` 120, `study_room_weekly_minutes` 420,
`study_room_max_booking_minutes` 120), devices at a time (`student_max_devices` 1,
`staff_max_devices` 3), `admin_request_alerts` (on), `collection_reminder_hours` (24),
`collection_release_hours` (48), `computer_request_auto_release` (off), `reminder_hours`,
`retention_days` (730), lockout.

## 4. Email (SMTP)

Emails are written to `notification_logs` in the same transaction as the change that caused
them. In production the password recovery worker and scheduled CLI deliver mail after
commit. SMTP requires TLS with certificate and hostname verification. Each message moves
through queued, processing, then sent (with the
Message-ID kept), retry_pending, or failed after 5 attempts. Retries are spaced 5, 20, 45
and 80 minutes apart by default. Password reset deliveries retry after 10, 40, 90 and 160
seconds. **Admin › Outbox** shows delivery metadata. It does not expose message bodies.

Checking SMTP before go-live: set the variables above, then trigger a booking and watch
the Outbox. Failures are retried and recorded in the worker log. The SMTP path was tested
against a fake SMTP server only (`tests/test_features.py::FakeSMTP`). **No real provider
was used in this project**, so a real send is the first production check.

Known ambiguity: if a worker dies after the server accepted a message but before marking
it sent, the row goes back to retry after 15 minutes and that one email may arrive twice.

**If the mail relay goes down.** The worker retries delivery. The production web process
continues accepting requests. While emails wait,
`/healthz` says `degraded`, the admin Overview shows *Email is delayed*, and people on the
code page are told the code may be slow. A code email that goes out late keeps its code valid for its full lifetime from the
moment it is sent; one more than 24 hours old is not sent at all. For a longer outage, once the
relay is back press **Admin > Outbox > Retry failed emails** to resend the last day's
failures (older ones are left as failed).

## 5. Scheduler and workers

Run `python -m flask --app run password-reset-worker` as a supervised process with the same
`SECRET_KEY`, SQLite database and `RESET_REDIS_URL` as the web application. Enable persistence
for the dedicated Redis database and keep it on a trusted network. Use `rediss://` for remote
connections. When Redis or the worker is unavailable, recovery requests still show the
generic confirmation. Monitor Redis availability, worker failures and pending mail.

The worker checks which addresses can receive a reset, encrypts queued token emails, retries
delivery, and clears expired token rows every minute. Requests older than 15 minutes are
discarded. The web path submits a bounded Redis operation without checking the account or
waiting for SMTP. Request latency depends on the web host and Redis connection.

The scheduled checks are reminders, attendance and completion, the 24 h collection reminder
and 48 h release, return and overdue reminders, retention and clean-up. They
run through `services/scheduler.run_scheduled_checks`:

* from ordinary web requests, at most every 5 minutes (needs no setup; fine for a pilot);
* from cron or Task Scheduler (recommended for production): `flask --app run housekeeping`
  every 5 minutes, with the same environment variables;
* from **Admin › Scheduled checks › Run Scheduled Checks Now**.

**If the scheduled checks stop** (cron broken, server asleep): reminders, the 48 h release
and no-shows wait until the next run, then catch up without duplicates. After 15 minutes
with no completed run, `/healthz` says `degraded` and the admin Overview shows *Scheduled
checks are late*. A late release never changes an outcome: a hold asked for after the
48 h deadline restores the booking whether or not the release has run yet.

Each run is recorded in `scheduler_runs`. A lock taken under `BEGIN IMMEDIATE` means only
one run happens at a time, across processes. A run left over from a crash stops blocking
after 10 minutes. Several WSGI workers can share one database file, because SQLite
serialises writes. Keep the database on local disk, not a network share.

## 6. Institutional identity

Registration and guest booking check the student number or staff ID **and** email against
`institutional_students` / `institutional_staff`. These tables are filled by the
institution's export: `flask --app run import-directory students.csv --role student`.
By default it never overwrites. With `--update` it also corrects existing records (email,
name, course or department) and the linked account follows, so the person signs in with
the new email. A new email already used by another record or account is not applied; the
line is reported "to check by hand". Run the import with `--update` after each export so
records don't go stale. For someone whose record itself changes (a student who becomes
staff), use **Move to another university record** on their account page. Pre-v4 accounts are linked with `flask --app run link-legacy-accounts`.
Single sign-on with the university's identity provider is not implemented (see
`docs/FUTURE_WORK.md`); it would replace the email code step.

## 7. Production security checklist

* HTTPS only (`SESSION_COOKIE_SECURE=1`), behind a reverse proxy with `TRUST_PROXY_HOPS`.
* A real `SECRET_KEY`, SMTP credentials from a secret store, and `FLASK_DEBUG` unset.
* `APP_ENV=production` validates the HTTPS base URL, signing key, debug flag, SMTP TLS and Redis URL.
* `ADMIN_EMAILS` lists only the people who run the system (at least two);
  `flask --app run admins` confirms each one's account. Everyone uses two-step sign-in.
  Admin tools and elevated staff actions require an enrolled authenticator.
* Back up the database daily and test a restore. Logs and backups hold personal data, so
  restrict access and apply the retention period in `docs/DATA_PROTECTION_REVIEW.md`.
* Before go-live, complete the institutional approvals in
  `docs/DATA_PROTECTION_REVIEW.md` (controller details, lawful bases, ICO fee assessment).

## 8. Tests

```bash
python -m pytest -q                 # the full suite, with a coverage report
python -m pytest -q --no-cov -x     # faster, stop at the first failure
ruff check . --exclude .venv        # lint
pip-audit -r requirements.txt       # known vulnerabilities in dependencies
python scripts/load_test.py --students 4000 --workers 128 --rooms 200 --hours 10
                                    # exam-week burst on a temporary database
```

## 9. External services that need credentials

| Service | Needed for | Status |
|---|---|---|
| SMTP provider | delivering email | not configured here; tested against a fake server |
| Hosting / TLS certificate | production | not provided by this project |
| University identity export | `import-directory` | CSV format documented in README; seed data in development |
| Google Calendar | nothing: the links need no credentials | n/a |
