"""Buchling -- learn German by reading (standalone).

A single-user, Du-Chinese-style graded reader for German. Describe the kind of
story you want and the app writes it chapter by chapter, pitched just past the
words you already know; every word you read (and every word you look up) is
tracked so the next chapter is tuned to your level.

This is the reader on its own: a plain server-rendered Flask app over a
PostgreSQL store (``reader/``). There is no game and no SocketIO here.
"""

import logging
import os

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

from reader import db as reader_db
from reader.routes import bp as reader_bp

logger = logging.getLogger("wordguess")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def create_app():
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET", "dev-secret")
    # Behind one reverse proxy (nginx on the public host, forwarding over the
    # tailnet). Trust its X-Forwarded-* so url_for(_external) builds https URLs
    # (OAuth redirect_uri) and secure cookies work.
    if os.environ.get("BUCHLING_BEHIND_PROXY"):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    # Live-reload: re-render templates and re-serve static on every request when
    # WORDGUESS_RELOAD (or FLASK_DEBUG) is set, so edits show on refresh.
    if os.environ.get("WORDGUESS_RELOAD") or os.environ.get("FLASK_DEBUG"):
        app.config["TEMPLATES_AUTO_RELOAD"] = True
        app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

    reader_db.init_db()  # the reader owns the Postgres store
    app.register_blueprint(reader_bp)

    logger.info("buchling ready")
    # Returns (app, None) to mirror the monorepo's create_app() -> (app, socketio)
    # shape, so the test harness can unpack it the same way.
    return app, None


app, _ = create_app()

if __name__ == "__main__":
    debug = bool(os.environ.get("FLASK_DEBUG", False))
    # Auto-restart on code changes when reload is requested. Kept separate from
    # `debug` so the public container can watch files WITHOUT exposing the
    # interactive Werkzeug debugger.
    use_reloader = debug or bool(os.environ.get("WORDGUESS_RELOAD"))
    # Default port 5000 collides with macOS AirPlay Receiver on many Macs
    # (returns 403 instead of failing loudly) -- default to 5050 instead.
    port = int(os.environ.get("PORT", 5050))
    app.run(host="0.0.0.0", port=port, debug=debug, use_reloader=use_reloader)
