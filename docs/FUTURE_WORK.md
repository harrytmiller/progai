# Limitations and future work

Most of the review's "future work" list is now built. The table shows the status of each
item. The items still open need things a student prototype can't get (a university
identity provider, a database server), so each has a concrete design below that the group
can present.

| Item | Status |
|---|---|
| Email confirmations and reminders | **Done**: outbox + console/SMTP delivery, reminders 24 h before |
| Waiting lists | **Removed** in schema v15: full times are not offered, so there is nothing to join. A calendar view that shows full slots would be the natural next step |
| Automatic no-show release and tracking | **Done**: check-in, housekeeping, restrictions |
| Data retention job | **Done**: anonymise after `retention_days`; purge security data |
| Recurring bookings | **Done**: weekly/fortnightly series for staff and admins |
| Per-resource opening hours | **Done** |
| Stronger passwords and MFA | **Done**: policy + TOTP (optional, can be required for admins) |
| Real email delivery | **Done** (set `MAIL_BACKEND=smtp`); needs a university SMTP relay to use |
| Multi-server deployment | **Partly**: everything shared is in the database (lockout, idempotency, outbox, sessions are signed cookies with a shared key); `wsgi.py` for a WSGI server. Blocked by SQLite, see PostgreSQL below |
| Single sign-on (SSO) | **Designed, not built**: needs the university's identity provider |
| PostgreSQL | **Designed, not built**: needs a database server |

## Single sign-on with the university identity provider

*Why not built:* SSO needs the university to register the app with its identity provider
(Microsoft Entra ID / Shibboleth) and issue a client ID and secret. A fake provider
would be untestable code that proves nothing.

*Design (OpenID Connect, authorisation-code flow with PKCE):*
1. "Log in with university account" redirects to the provider with `state` and a PKCE
   challenge (`authlib` would handle this in about 40 lines).
2. The callback exchanges the code for an ID token, verifies its signature, issuer,
   audience and expiry, and reads `email`, `name` and the employee/student number claim.
3. The system finds the user by University ID (or creates one, which replaces email-code
   registration), records `last_login_at`, and starts a session as now.
4. Admin access comes from a group claim (e.g. `LearningResources-Admins`) instead of the
   `ADMIN_EMAILS` list, so it is managed centrally, needs no restart and is removed when
   someone leaves. `permissions.is_admin` is the one place that would change.
5. Passwords, lockout, registration codes and local TOTP are switched off for SSO users,
   because the provider does MFA. Guests could keep the email-code flow.

*What changes:* `web/auth.py` (two routes), `users` gets `sso_subject` (unique), settings get
the provider URL. Services, rules and analytics are untouched, which shows the benefit
of the layered design.

## PostgreSQL

*Why not built:* it needs a database server for the demo and every developer; SQLite meets
the prototype's needs and keeps the live demo dependency-free. Measured on a laptop
(`docs/TEST_REPORT.md`, *Load*, service level): 0 errors with 4,000 students booking at
once from 128 threads. Move when the site needs more than one server process, or when a load test on the
production server shows waits people would notice.

*What would change (small, because all SQL is in `repositories.py`, `db.py`, `schema.sql`):*
- placeholders `?` → `%s` (psycopg); `INSERT ... RETURNING id` instead of `lastrowid`;
- `datetime('now')` → `now()`, `date(x) IS x` → real `DATE`/`TIME` column types;
- the overlap trigger becomes a real **exclusion constraint**:
  `EXCLUDE USING gist (resource_id WITH =, tsrange(start_at, end_at) WITH &&) WHERE (status_id <> 2)`;
- `BEGIN IMMEDIATE` → `SERIALIZABLE` transactions or `SELECT ... FOR UPDATE`;
- migrations move to a tool such as Alembic; `PRAGMA user_version` → a migrations table.

## Other ideas the group could mention

- Show a QR code in each room that opens the check-in page (prevents remote check-in).
- Booking rules per resource type (e.g. GPU workstations need training first).
- An accessible calendar view of a resource's day.
- Push notifications or Microsoft Teams messages instead of email.
- Predicting no-shows from history to over-book slightly, like airlines (an ethics
  discussion: who gets bumped?).

## After Phase 1

- **Directory feed:** the directory tables are filled by `flask --app run import-directory`.
  Next: a scheduled sync from the student-records and HR systems (or SSO claims, above),
  including email changes and leavers.
- **Keyed code hashing:** store one-time codes as HMAC(secret, email + code) so a database
  read during a code's 15 minutes can't be used to brute-force it.
- **Multi-day device loans:** the booking model is one day; overnight loans need date ranges
  (with PostgreSQL an exclusion constraint on a `tstzrange` would enforce no overlap).
- **JSON API:** error codes and HTTP statuses (`codes.py`) are ready for one.
- **Event sign-ups for guests** (with the same email-code check).
- **Penalties for late returns** once the institution decides a policy (days late are
  already recorded).
