"""A general per-client request limit, on top of the stricter limits that
login, sign-in codes and password reset already have.

Each client address gets a sliding window: at most RATE_LIMIT_REQUESTS
requests of any kind and RATE_LIMIT_WRITES form submissions (POST) per
RATE_LIMIT_WINDOW seconds. Over the limit, the person sees a "too many
requests" page with Retry-After, and nothing is changed.

shortcut: counts live in each server process's memory, so with N processes a
client gets up to N times the limit; run one process with threads (as the
deployment guide says), or move the counts to Redis for several processes.
"""

import ipaddress
import threading
import time
from collections import deque


def client_key(address):
    """IPv6 clients are counted per /64 (one home or phone network), so cycling
    through addresses inside it doesn't reset the count."""
    try:
        ip = ipaddress.ip_address(address or "")
    except ValueError:
        return address or "unknown"
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


class RateLimiter:
    def __init__(self, max_keys=50_000):
        self._hits = {}
        self._lock = threading.Lock()
        self._max_keys = max_keys

    def hit(self, key, limit, window, now=None):
        """Count one request. Returns 0 if it is allowed, otherwise the whole
        seconds to wait before the oldest counted request leaves the window."""
        now = time.monotonic() if now is None else now
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= now - window:
                hits.popleft()
            if len(hits) >= limit:
                return max(1, int(hits[0] + window - now) + 1)
            hits.append(now)
            if len(self._hits) > self._max_keys:          # forget idle clients
                for idle in [k for k, v in self._hits.items() if not v or v[-1] <= now - window]:
                    del self._hits[idle]
            return 0
