"""Admin area: every route requires admin access (the 'manage_bookings'
permission: a member of staff listed in ADMIN_EMAILS). Admins don't use these
pages on their own bookings, requests, appeals or account - they book as staff
like anyone else, and another admin decides. One blueprint, split by area:

* bookings.py  - bookings, exports, on-behalf bookings, device holds/releases, series
* requests.py  - Requests & appeals, loans and computer requests, extensions
* resources.py - resources, availability slots, opening hours, closures
* people.py    - student and staff records, accounts
* system.py    - overview, analytics, settings, audit log, outbox, scheduled checks
* shared.py    - the blueprint, its access guard (admins only, never on their own
                 things) and helpers the modules share
"""

from . import bookings, people, requests, resources, system
from .shared import bp

# Importing the modules above registers their routes on ``bp``.
__all__ = ["bookings", "bp", "people", "requests", "resources", "system"]
