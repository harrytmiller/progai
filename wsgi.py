"""Entry point for a production WSGI server, e.g.

    pip install waitress
    waitress-serve --port 8000 wsgi:app

Set SECRET_KEY (or keep instance/secret_key), MAIL_BACKEND=smtp and
SESSION_COOKIE_SECURE=1 behind HTTPS, and schedule `flask --app run housekeeping`.
"""

from booking_system import create_app

app = create_app()
