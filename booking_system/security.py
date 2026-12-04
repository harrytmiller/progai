"""Security helpers: time-based one-time passwords (MFA), one-time email codes
login throttling, and protection for queued credentials.

TOTP (RFC 6238) is what authenticator apps (Microsoft/Google Authenticator,
1Password...) use: both sides share a secret and compute
HMAC-SHA1(secret, number of 30-second steps since 1970), truncated to 6 digits.
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import timedelta
from urllib.parse import quote

from cryptography.fernet import Fernet

from .timeutil import local_to_utc, parse_utc, utc_stamp

TOTP_STEP = 30
TOTP_DIGITS = 6


# ---------------------------------------------------------------- TOTP / MFA
def new_totp_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _b32decode(secret):
    secret = secret.strip().replace(" ", "").upper()
    return base64.b32decode(secret + "=" * (-len(secret) % 8))


def totp(secret, for_time=None, step=TOTP_STEP, digits=TOTP_DIGITS):
    counter = int((time.time() if for_time is None else for_time) // step)
    digest = hmac.new(_b32decode(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** digits)).zfill(digits)


def matching_totp_step(secret, code, for_time=None, drift_steps=1):
    """Return the matching counter so the caller can atomically consume it."""
    code = (code or "").strip().replace(" ", "")
    if not secret or len(code) != TOTP_DIGITS or not code.isascii() or not code.isdigit():
        return None
    step = int((time.time() if for_time is None else for_time) // TOTP_STEP)
    for counter in range(step + drift_steps, max(-1, step - drift_steps - 1), -1):
        if hmac.compare_digest(totp(secret, counter * TOTP_STEP), code):
            return counter
    return None


def epoch_ms():
    return time.time_ns() // 1_000_000


def secret_digest(secret_key, purpose, value):
    key = secret_key.encode() if isinstance(secret_key, str) else secret_key
    return hmac.digest(key, f"{purpose}\0{value}".encode(), "sha256").hex()


def outbox_cipher(secret_key):
    key = bytes.fromhex(secret_digest(secret_key, "outbox-encryption", "v1"))
    return Fernet(base64.urlsafe_b64encode(key))


def provisioning_uri(secret, email, issuer="Campus Resource Booking"):
    """The otpauth:// link an authenticator app can import."""
    return (f"otpauth://totp/{quote(issuer)}:{quote(email)}?secret={secret}"
            f"&issuer={quote(issuer)}&digits={TOTP_DIGITS}&period={TOTP_STEP}")


# ----------------------------------------------------------- one-time codes
CODE_LIFETIME = timedelta(minutes=15)
MAX_CODE_ATTEMPTS = 5


def qr_svg(text):
    """An inline SVG QR code drawn on the server: no image request, nothing sent
    to a third party, and the strict Content-Security-Policy still holds. The SVG
    holds only path data, never the text itself as markup."""
    import segno
    from markupsafe import Markup
    return Markup(segno.make(text, error="m").svg_inline(
        scale=5, border=3, omitsize=True, dark="#1a0e17", light="#fffbf5"))


def new_code():
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_code(code, email):
    """Codes are stored hashed (salted with the email), like passwords."""
    return hashlib.sha256(f"{email}:{code}".encode()).hexdigest()


def code_matches(stored_hash, code, email):
    return hmac.compare_digest(stored_hash, hash_code((code or "").strip(), email))


# ----------------------------------------------------------- login throttling
IP_FAILURE_LIMIT = 20


def lockout_remaining(attempts, email, ip_address, now, threshold, minutes):
    """Minutes until this email (or this IP address) may try again, or 0.

    `attempts` is a LoginAttemptRepository; counts come from the database so
    the limit holds across server processes.
    """
    since = utc_stamp(now - timedelta(minutes=minutes))   # attempts are stored in UTC (v12)
    if (attempts.failures_since(email, since) >= threshold
            or attempts.ip_failures_since(ip_address, since) >= IP_FAILURE_LIMIT):
        last = attempts.last_failure(email) or since
        unlock = parse_utc(last) + timedelta(minutes=minutes)
        return max(1, int((unlock - local_to_utc(now)).total_seconds() // 60) + 1)
    return 0
