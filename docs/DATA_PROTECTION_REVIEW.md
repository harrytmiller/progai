# Data protection review (UK GDPR / DPA 2018)

This is a technical review written by the developers. It is **not legal advice and not a
certification**. The public wording is in `/privacy-policy` and `/terms-of-service`
(`templates/privacy_policy.html`, `templates/terms_of_service.html`), both marked as drafts
for institutional approval.

## Personal data held, and where

| Data | Table / place | Who can see it |
|---|---|---|
| Identity (ID, name, email, course/department) | `institutional_students`, `institutional_staff`, `users` | the person; admins; staff see their department's bookers and their event attendees |
| Password (Argon2 hash), 2FA secret, last login | `users` | nobody (never shown) |
| Bookings, guest snapshot, check-in | `bookings` | the person; admins; department staff |
| Device loans (collected, due, returned, days late, holds, releases) | `bookings` | the person; admins |
| Event places and attendance | `event_attendees` | the person; the host; admins |
| No-shows, restriction, appeals | `no_show_events`, directory tables, `no_show_appeals` | the person; admins |
| Notifications and email log | `notifications`, `notification_logs` | the person (in-app); admins (Outbox) |
| Audit log, login attempts (email, IP), codes | `audit_logs`, `login_attempts`, `verification_codes` | admins (audit log only) |
| Application log file | `logs/app.log` | server operators |

Booking reasons are chosen from a list. "Accessibility requirement" may indicate a
disability (special category data, Article 9). Only the choice is stored, never any detail.

## Technical controls (directive 12.4)

| Control | Implementation | Evidence |
|---|---|---|
| Data minimisation | reasons from a list; reports are counts; audit details carry no names | `validation.BOOKING_REASONS`, `services/analytics.py` |
| Role-based access | `permissions.py`, checked server-side on every route; admin pages behind `admin_required`. Admin access (who can see everyone's data) is never stored: only the members of staff listed in `ADMIN_EMAILS` on the server have it, and an admin can't act on their own records | `tests/test_phase4_adversarial.py`, `tests/test_phase2_permissions.py`, `tests/test_admin_access.py` |
| Secure password storage | Argon2id, tunable cost | `passwords.py`, `tests/test_auth.py` |
| Configurable retention | `retention_days` (anonymise inactive people); sent and undeliverable email and read notifications 90 days; login attempts 30 days; codes when expired; scheduler runs 90 days; audit records after `audit_retention_days` (default 6 years, minimum 1). Applied by the scheduled `housekeeping` command with no website traffic | `services/housekeeping.py`, `tests/test_attendance.py::test_retention_anonymises_people_inactive_for_two_years`, `tests/test_review_fixes_final.py::test_the_scheduled_command_applies_retention_with_no_web_traffic` |
| Restricted audit log access | admin only; database triggers forbid editing audit rows, and deleting any row younger than the retention period | `schema.sql` `trg_audit_no_update` / `trg_audit_no_delete`, `tests/test_review_fixes_final.py::test_recent_audit_records_can_never_be_deleted` |
| Secure account verification | ID **and** email must match the record; one-time code to that email; rate limits | `services/accounts.py`, `tests/test_phase1_identity.py` |
| No identity enumeration | the same message whether an ID exists or not | `tests/test_phase1_identity.py` |
| Log redaction | mail failures log the email id and type, not the address; console mail is development only (production refuses it) | `services/mail.py`, `_check_production` |
| Export and deletion | a person deletes their account (anonymised, or deleted if no history; their no-show records and emails are removed); admins export bookings to CSV | `services/accounts.py`, `tests/test_phase1_engine.py::test_erasing_an_account_clears_its_no_show_count` |
| Data minimisation (v7) | guest bookings keep a flag, not a copy of the guest's name, email and ID; attendee names and emails are read from the record, not copied; request and extension reasons are free text the person chooses, cleared on account erasure | `docs/DATABASE.md`, `tests/test_round2.py` |
| Data minimisation (v8, v9) | appeals no longer copy the applicant's email (it is on their record); event places and no-show records point at the record by key instead of copying a role and ID; password reset codes are short-lived and deleted once expired; the admin list lives in the server's settings file, not in the database | `docs/DATABASE.md`, `tests/test_round2.py`, `tests/test_password_reset.py` |
| ICO fee statement | the privacy policy states plainly that the ICO fee has not been paid and that the portal is not publicly accessible, without claiming that internal use exempts it | `templates/privacy_policy.html`, `tests/test_phase3_analytics_home.py::test_legal_pages` |
| No destructive automation without a policy | the only automatic deletions are the documented retention rules above | `services/housekeeping.py` |

## Lawful bases (proposed, to be confirmed by the controller)

| Processing | Proposed basis | Note |
|---|---|---|
| Identity verification; bookings, events, loans; notifications and calendar files | Public task, Art. 6(1)(e) (public-authority university); otherwise legitimate interests, 6(1)(f), with a balancing assessment | consent is not used, and a contract is not assumed |
| No-show records, the no-show rule (warning, then a temporary suspension), appeals | Public task (fair allocation of shared resources) | automatic restriction with human review by appeal (Art. 22 safeguard) |
| Security and audit records, lockouts | Public task or legitimate interests; Art. 32 security duty | |
| Aggregate analytics | Public task | counts only |
| "Accessibility requirement" reason | Art. 6 basis above **plus** an Art. 9 condition (e.g. DPA 2018 Sch. 1 substantial public interest) | **to confirm** |

## Decisions recorded conservatively

* **Erasure clears no-show records** (as Phase 1 cleared the counter). This means someone
  could erase their account to clear strikes. The institution may decide to keep these
  under its public-task basis instead; that is a one-line change in `accounts.anonymise`.
* **Audit records are deleted after `audit_retention_days`** (default 6 years; the database
  refuses anything under a year). The controller should confirm the period.
* **Backups and log files are not managed by the app.** Upgrade copies
  (`bookings.db.bak-vN`), database backups and `logs/app.log*` contain personal data; the
  controller must set and apply their retention. Until that and the items below are done,
  the portal should not be described as GDPR compliant.
* **Google Calendar links** send booking details to Google only when the person clicks
  them. The `.ics` download sends nothing.
* **Notification emails** contain the booking details and a private calendar link (the
  booking's manage token), so the person can add the booking to a calendar without
  logging in.

## Items requiring institutional approval before production

1. Data controller's name and address; DPO contact (`DATA_CONTROLLER`, `DPO_CONTACT`).
2. Lawful basis per activity and the Article 9 condition.
3. Retention periods (`retention_days`; audit log; backups; log files).
4. Processors (hosting, SMTP), contracts, and any international transfers.
5. **ICO data protection fee**: the controller must assess its obligations. Internal use
   does not by itself create an exemption, and any exemption must be checked against
   current ICO guidance.
6. Whether a DPIA is required (automated restriction; possible special category data).
7. Approval of the privacy policy and terms wording.
