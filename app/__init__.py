"""Flask application setup."""

import os
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask

from .alerts import create_alert_dispatcher
from .db import init_db
from .replay import ReplayManager


def create_app(test_config: dict | None = None) -> Flask:
    """Create the Flask app and initialize its SQLite database."""
    load_dotenv(Path(__file__).parents[1] / ".env")
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        DATABASE=os.environ.get(
            "MONETRA_DATABASE",
            str(Path(app.instance_path) / "silvershield.sqlite"),
        ),
        ALERT_RESPONSE_TIMEOUT_SECONDS=int(
            os.environ.get("ALERT_RESPONSE_TIMEOUT_SECONDS", "20")
        ),
        DEMO_REPLAY_INTERVAL_SECONDS=float(
            os.environ.get("DEMO_REPLAY_INTERVAL_SECONDS", "0.15")
        ),
        TELEGRAM_BOT_TOKEN=os.environ.get("TELEGRAM_BOT_TOKEN"),
        TELEGRAM_WEBHOOK_SECRET=os.environ.get("TELEGRAM_WEBHOOK_SECRET"),
        PORT=int(os.environ.get("PORT", "5001")),
        DEBUG=os.environ.get("FLASK_DEBUG", "0") == "1",
    )

    if test_config:
        app.config.update(test_config)

    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    init_db(app)
    alert_dispatcher = create_alert_dispatcher(app.config)
    app.extensions["replay_manager"] = ReplayManager(
        str(app.config["DATABASE"]),
        interval_seconds=float(app.config["DEMO_REPLAY_INTERVAL_SECONDS"]),
        alert_dispatcher=alert_dispatcher,
    )

    from .routes import bp

    app.register_blueprint(bp)
    return app
