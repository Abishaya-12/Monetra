"""Flask application setup."""

import os
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask

from .alerts import create_alert_dispatcher
from .config import DEFAULT_RISK_THRESHOLD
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
        RISK_THRESHOLD=float(
            os.environ.get("RISK_THRESHOLD", str(DEFAULT_RISK_THRESHOLD))
        ),
        DEMO_REPLAY_INTERVAL_SECONDS=float(
            os.environ.get("DEMO_REPLAY_INTERVAL_SECONDS", "0.15")
        ),
        TELEGRAM_BOT_TOKEN=os.environ.get("TELEGRAM_BOT_TOKEN"),
        TELEGRAM_WEBHOOK_SECRET=os.environ.get("TELEGRAM_WEBHOOK_SECRET"),
        WHATSAPP_ACCESS_TOKEN=os.environ.get("WHATSAPP_ACCESS_TOKEN", ""),
        WHATSAPP_PHONE_NUMBER_ID=os.environ.get("WHATSAPP_PHONE_NUMBER_ID", ""),
        WHATSAPP_VERIFY_TOKEN=os.environ.get("WHATSAPP_VERIFY_TOKEN", ""),
        WHATSAPP_APP_SECRET=os.environ.get("WHATSAPP_APP_SECRET", ""),
        WHATSAPP_TEMPLATE_NAME=os.environ.get(
            "WHATSAPP_TEMPLATE_NAME", "monetra_alert"
        ),
        WHATSAPP_TEMPLATE_LANGUAGE=os.environ.get(
            "WHATSAPP_TEMPLATE_LANGUAGE", "en"
        ),
        WHATSAPP_API_VERSION=os.environ.get("WHATSAPP_API_VERSION", "v21.0"),
        VOICE_PROVIDER=os.environ.get("VOICE_PROVIDER", "log"),
        TWILIO_ACCOUNT_SID=os.environ.get("TWILIO_ACCOUNT_SID", ""),
        TWILIO_AUTH_TOKEN=os.environ.get("TWILIO_AUTH_TOKEN", ""),
        TWILIO_FROM_NUMBER=os.environ.get("TWILIO_FROM_NUMBER", ""),
        TWILIO_TO_NUMBER=os.environ.get("TWILIO_TO_NUMBER", ""),
        GMAIL_INGESTION_ENABLED=os.environ.get("GMAIL_INGESTION_ENABLED", "0") == "1",
        GMAIL_TOKEN_FILE=os.environ.get("GMAIL_TOKEN_FILE", "token.json"),
        GMAIL_QUERY=os.environ.get("GMAIL_QUERY", "newer_than:1d"),
        GMAIL_POLL_INTERVAL_SECONDS=int(
            os.environ.get("GMAIL_POLL_INTERVAL_SECONDS", "60")
        ),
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
        risk_threshold=float(app.config["RISK_THRESHOLD"]),
    )

    from .routes import bp

    app.register_blueprint(bp)
    if app.config["GMAIL_INGESTION_ENABLED"] and (
        not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    ):
        from .gmail_ingestion import GmailIngestionService, GmailIngestionWorker

        worker = GmailIngestionWorker(
            GmailIngestionService(
                str(app.config["DATABASE"]),
                str(app.config["GMAIL_TOKEN_FILE"]),
                str(app.config["GMAIL_QUERY"]),
            ),
            poll_interval_seconds=float(app.config["GMAIL_POLL_INTERVAL_SECONDS"]),
        )
        worker.start()
        app.extensions["gmail_ingestion_worker"] = worker
    return app
