"""Start the web app:  python run.py   then open http://127.0.0.1:5000

Settings are read from the .env file (copy .env.example; seed.py creates it for
the demo). ADMIN_EMAILS there decides who can open the admin pages.

Debug mode (auto-reload and the interactive debugger) is OFF unless you ask
for it with FLASK_DEBUG=1. Never turn it on for a server other people can
reach: the debugger lets anyone who sees an error page run Python code.
"""

import os

from booking_system import create_app, debug_enabled

app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), debug=debug_enabled())
