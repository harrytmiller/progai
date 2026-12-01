"""Per-request context the lower layers may read without importing Flask.

The web layer sets the request id at the start of every request; the audit
log records it, so an audit row can be matched to the log lines (and the
"Reference: ..." shown on an error page) of the same request.
"""

from contextvars import ContextVar

request_id_var = ContextVar("request_id", default=None)


def current_request_id():
    return request_id_var.get()
