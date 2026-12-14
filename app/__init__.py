"""Flask application setup."""

from pathlib import Path

from flask import Flask

from .db import init_db


def create_app(test_config: dict | None = None) -> Flask:
    """Create the Flask app and initialize its SQLite database."""
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        DATABASE=str(Path(app.instance_path) / "silvershield.sqlite"),
        ALERT_RESPONSE_TIMEOUT_SECONDS=20,
        TELEGRAM_BOT_TOKEN=None,
        TELEGRAM_WEBHOOK_SECRET=None,
    )

    if test_config:
        app.config.update(test_config)

    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    init_db(app)

    from .routes import bp

    app.register_blueprint(bp)
    return app
