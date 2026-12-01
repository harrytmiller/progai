"""Password hashing with Argon2id (the OWASP first choice).

* Each hash has its own random salt; the cost (time, memory, parallelism) is
  stored inside the hash, so it can be raised later without breaking logins.
* Argon2 has no length limit, so long passphrases are never truncated (bcrypt
  silently uses only the first 72 bytes, which is why it was not chosen).
* Accounts created before Argon2 have Werkzeug hashes (scrypt or pbkdf2).
  They still verify, and are re-hashed with Argon2id on the next successful
  login, so no one has to reset their password.

Cost: configurable with ARGON2_TIME_COST / ARGON2_MEMORY_KIB / ARGON2_PARALLELISM.
The defaults are argon2-cffi's RFC 9106 "low memory" profile (t=3, 64 MiB, p=4).
Tests lower them so the suite stays fast.
"""

import os

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from werkzeug.security import check_password_hash

_hasher = None


def _settings():
    return {"time_cost": int(os.environ.get("ARGON2_TIME_COST", "3")),
            "memory_cost": int(os.environ.get("ARGON2_MEMORY_KIB", "65536")),
            "parallelism": int(os.environ.get("ARGON2_PARALLELISM", "4"))}


def hasher():
    global _hasher
    if _hasher is None:
        _hasher = PasswordHasher(**_settings())
    return _hasher


def hash_password(password):
    return hasher().hash(password)


def is_legacy(stored):
    return not (stored or "").startswith("$argon2")


def verify_password(stored, password):
    """(matches, needs_rehash). Never raises for a bad or empty stored hash."""
    if not stored or password is None:
        return False, False
    if is_legacy(stored):
        try:
            ok = check_password_hash(stored, password)
        except (ValueError, TypeError):
            return False, False
        return ok, ok          # a correct old-style hash should be upgraded
    try:
        hasher().verify(stored, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False, False
    return True, hasher().check_needs_rehash(stored)


# Checked when the email is unknown, so a failed login takes about the same
# time whether or not the account exists.
_DUMMY = None


def dummy_hash():
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password("not-a-real-password-for-timing-only")
    return _DUMMY
