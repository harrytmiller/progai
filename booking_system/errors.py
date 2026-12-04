"""Logging set-up and error pages.

* Every log line carries a short request reference, so an error shown to a
  user ("Reference: 3fa9c2d1") can be found in ``logs/app.log``.
* Unexpected errors never show a traceback to the user.
* Database constraint errors that slip past validation become a 409 page
  instead of a crash.
"""

import logging
import secrets
import sqlite3
from logging.handlers import RotatingFileHandler
from pathlib import Path

from flask import g, has_request_context, render_template, request
from werkzeug.exceptions import HTTPException

log = logging.getLogger("booking")


class RequestContextFilter(logging.Filter):
    """Adds request_id, method and path to every record (or '-' outside a request)."""

    def filter(self, record):
        # Values from users (emails, names, paths) can't start a fake log line:
        # line breaks in them are written as \r / \n. Server-built multi-line
        # messages opt out with extra={"multiline": True}.
        if record.args and not getattr(record, "multiline", False):
            args = record.args if isinstance(record.args, tuple) else (record.args,)
            record.args = tuple(a.replace("\r", "\\r").replace("\n", "\\n")
                                if isinstance(a, str) else a for a in args)
        if has_request_context():
            record.request_id = g.get("request_id", "-")
            record.path = f"{request.method} {request.path}"
        else:
            record.request_id, record.path = "-", "-"
        return True


def configure_logging(app):
    """Console + rotating file logs for the 'booking' logger tree."""
    logger = logging.getLogger("booking")
    logger.setLevel(app.config.get("LOG_LEVEL", "INFO"))
    if getattr(logger, "_configured_for", None) == app.config.get("LOG_FILE"):
        return
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s [%(request_id)s] %(name)s: "
                            "%(message)s (%(path)s)")
    handlers = [logging.StreamHandler()]
    if app.config.get("LOG_FILE"):
        Path(app.config["LOG_FILE"]).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(app.config["LOG_FILE"], maxBytes=1_000_000,
                                            backupCount=5, encoding="utf-8"))
    for handler in handlers:
        handler.setFormatter(fmt)
        handler.addFilter(RequestContextFilter())
        logger.addHandler(handler)
    logger._configured_for = app.config.get("LOG_FILE")


def new_request_id():
    return secrets.token_hex(4)


def register_error_handlers(app):
    @app.errorhandler(HTTPException)
    def http_error(err):
        if err.code >= 500:
            log.error("HTTP %s: %s", err.code, err.description)
        headers = [(k, v) for k, v in err.get_headers() if k.lower() == "retry-after"]
        return render_template("error.html", code=err.code, name=err.name,
                               description=err.description), err.code, headers

    @app.errorhandler(sqlite3.IntegrityError)
    def integrity_error(err):
        log.warning("Database constraint refused a change: %s", err)
        return render_template(
            "error.html", code=409, name="Conflict",
            description="That change conflicts with existing data (for example a duplicate "
                        "or a time that is already taken). Go back, refresh and try again.",
        ), 409

    @app.errorhandler(sqlite3.OperationalError)
    def database_busy(err):
        """Writers already queue for the write lock (db.LOCK_WAIT_SECONDS); if it is
        still busy after that, ask the person to retry instead of failing."""
        if "locked" not in str(err) and "busy" not in str(err):
            return unexpected_error(err)
        log.warning("Database busy (reference %s): %s", g.get("request_id"), err)
        response = render_template(
            "error.html", code=503, name="Busy right now",
            description="The booking system is busy. Nothing was changed - please try again "
                        "in a few seconds.", reference=g.get("request_id"))
        return response, 503, {"Retry-After": "5"}

    @app.errorhandler(Exception)
    def unexpected_error(err):
        if isinstance(err, HTTPException):
            return http_error(err)
        log.exception("Unhandled error (reference %s): %s", g.get("request_id"), err)
        return render_template(
            "error.html", code=500, name="Something went wrong",
            description="Something went wrong on our side. The problem has been logged.",
            reference=g.get("request_id"),
        ), 500
