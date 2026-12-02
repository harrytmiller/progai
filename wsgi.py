"""Entry point for a production WSGI server, e.g.

    pip install waitress
    waitress-serve --port 8000 wsgi:app

Production settings come from the environment or .env (see .env.example).
Set SECRET_KEY, the HTTPS base URL, secure cookie settings and SMTP over TLS.
Run the password-reset worker with the same database, key and Redis URL.
"""

from booking_system import create_app

app = create_app()
