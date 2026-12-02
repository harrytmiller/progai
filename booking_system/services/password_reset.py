"""Queue password recovery before checking identity. Redeem tokens in SQLite."""

import ipaddress
import logging
import re
import secrets
import sqlite3
import time
from urllib.parse import urlsplit
from uuid import uuid4

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError, ResponseError
from redis.retry import Retry

from ..db import connect, transaction
from ..passwords import hash_password
from ..repositories import (
    AuditRepository,
    EmailRepository,
    LoginAttemptRepository,
    PasswordResetRepository,
    UserRepository,
)
from ..security import epoch_ms, outbox_cipher, secret_digest
from ..validation import ValidationError, validate_password
from .mail import deliver_pending
from .notifications import Notifier

log = logging.getLogger("booking.password_reset")
LIFETIME_MS = 15 * 60_000
STREAM = "campus:password-reset:requests"
GROUP = "password-reset-workers"
INVALID_TOKEN = "That reset token is invalid or has expired. Request a new one."
TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")

# A single Redis round trip. Redis time gives all web processes the same sliding window.
# The IP budget counts repeated submissions for an address that's already limited.
ENQUEUE = """
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local hour = 3600000
for i = 1, 2 do
    redis.call('ZREMRANGEBYSCORE', KEYS[i], '-inf', now - hour)
end
local email_count = redis.call('ZCARD', KEYS[1])
local ip_count = redis.call('ZCARD', KEYS[2])
if ip_count >= 10 then return 0 end
redis.call('ZADD', KEYS[2], now, ARGV[1])
redis.call('PEXPIRE', KEYS[2], hour)
if email_count >= 3 then return 0 end
if redis.call('XLEN', KEYS[3]) >= 10000 then return -1 end
redis.call('ZADD', KEYS[1], now, ARGV[1])
redis.call('PEXPIRE', KEYS[1], hour)
redis.call('XADD', KEYS[3], '*', 'job', ARGV[1], 'email', ARGV[2],
           'browser', ARGV[3], 'requested_ms', ARGV[4])
return 1
"""


def redis_client(url, timeout):
    tls = {"ssl_check_hostname": True, "ssl_cert_reqs": "required"} if (
        urlsplit(url).scheme == "rediss") else {}
    return Redis.from_url(url, decode_responses=True, socket_timeout=timeout,
                          socket_connect_timeout=timeout, retry=Retry(NoBackoff(), 0), **tls)


def enqueue_reset(redis, secret_key, email, nonce, ip_address):
    if redis is None:
        log.warning("Password reset queue is unavailable")
        return
    email_key = secret_digest(secret_key, "reset-limit-email", email)
    try:
        address = ipaddress.ip_address(ip_address)
        ip_address = str(getattr(address, "ipv4_mapped", None) or address)
    except ValueError:
        ip_address = ""
    ip_key = secret_digest(secret_key, "reset-limit-ip", ip_address)
    browser = secret_digest(secret_key, "reset-browser", nonce)
    try:
        result = redis.eval(ENQUEUE, 3, f"campus:reset:email:{email_key}",
                            f"campus:reset:ip:{ip_key}", STREAM,
                            uuid4().hex, email, browser, epoch_ms())
        if result == -1:
            log.warning("Password reset queue reached its capacity")
    except RedisError:
        log.warning("Could not enqueue a password reset request", exc_info=True)


def _can_reset(user):
    return bool(user and not user["is_guest"] and not user["anonymised_at"]
                and user["password_hash"])


def issue_reset(conn, secret_key, job):
    """Create a token and an encrypted delivery job in one transaction."""
    now = epoch_ms()
    requested = int(job["requested_ms"])
    if requested + LIFETIME_MS <= now:
        return
    with transaction(conn):
        emails = EmailRepository(conn)
        dedup_key = f"password_reset:{job['job']}"
        if emails.has_key(dedup_key):
            return
        user = UserRepository(conn).get_by_email(job["email"])
        if not _can_reset(user) or requested <= user["password_changed_ms"]:
            return
        token = secrets.token_urlsafe(32)
        body = ("Use this token in the browser where you requested a password reset.\n\n"
                f"Reset token: {token}\n\n"
                "It expires in 15 minutes. If you didn't request a reset, ignore this email.")
        encrypted = outbox_cipher(secret_key).encrypt(body.encode()).decode()
        mail_id = emails.queue(user["email"], "Reset your Campus Resource Booking password",
                               encrypted, "password_reset", dedup_key=dedup_key, encrypted=True)
        PasswordResetRepository(conn).add(secret_digest(secret_key, "reset-token", token),
                                          user["user_id"], user["email"], job["browser"],
                                          now + LIFETIME_MS, mail_id)


def complete_reset(conn, secret_key, base_url, email, nonce, token, password):
    token = (token or "").strip()
    if not TOKEN_FORMAT.fullmatch(token):
        raise ValidationError(INVALID_TOKEN)
    tokens = PasswordResetRepository(conn)
    users = UserRepository(conn)
    key = secret_digest(secret_key, "reset-token", token)
    browser = secret_digest(secret_key, "reset-browser", nonce)
    row = tokens.active(key, email, browser, epoch_ms())
    if row is None:
        raise ValidationError(INVALID_TOKEN)
    user = users.get(row["user_id"])
    password_hash = hash_password(validate_password(password, email, user["full_name"] if user else ""))
    with transaction(conn):
        if tokens.active(key, email, browser, epoch_ms()) is None:
            raise ValidationError(INVALID_TOKEN)
        user = users.get(row["user_id"])
        if not _can_reset(user) or user["email"] != email:
            raise ValidationError(INVALID_TOKEN)
        user_id = user["user_id"]
        users.set_password_hash(user_id, password_hash)
        LoginAttemptRepository(conn).delete_for_email(email)
        AuditRepository(conn).add("password_reset", "user", user_id, user_id, {})
        Notifier(conn, base_url).notify(
            user_id, "Your password was changed",
            "Your password was reset, and every session was signed out. "
            "If you did not request this reset, contact the Learning Resources team.",
            "/login", kind="password_changed")


def ensure_group(redis):
    try:
        redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as err:
        if not str(err).startswith("BUSYGROUP"):
            raise


def process_requests(redis, conn, secret_key, consumer, *, block_ms=None):
    """Acknowledge only after SQLite commits. Reclaim work left by a dead worker."""
    _, pending, *_ = redis.xautoclaim(STREAM, GROUP, consumer, 60_000, "0-0", count=20)
    if not pending:
        batches = redis.xreadgroup(GROUP, consumer, {STREAM: ">"}, count=20, block=block_ms)
        pending = batches[0][1] if batches else ()
    for message_id, job in pending:
        issue_reset(conn, secret_key, job)
        with redis.pipeline() as pipe:
            pipe.xack(STREAM, GROUP, message_id)
            pipe.xdel(STREAM, message_id)
            pipe.execute()
    return len(pending)


def run_worker(redis, config, *, once=False):
    consumer = uuid4().hex
    conn = connect(config["DATABASE"])
    next_cleanup = 0.0
    try:
        while True:
            try:
                if time.monotonic() >= next_cleanup:
                    PasswordResetRepository(conn).delete_expired(epoch_ms())
                    next_cleanup = time.monotonic() + 60
                ensure_group(redis)
                process_requests(redis, conn, config["SECRET_KEY"], consumer,
                                 block_ms=None if once else 1000)
            except (RedisError, sqlite3.OperationalError):
                if once:
                    raise
                log.warning("Password reset worker will retry", exc_info=True)
                time.sleep(2)
            try:
                deliver_pending(conn, config)
            except sqlite3.OperationalError:
                if once:
                    raise
                log.warning("Mail worker will retry database access", exc_info=True)
            if once:
                return
    finally:
        conn.close()
