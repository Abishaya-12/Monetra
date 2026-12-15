"""Flask application setup."""

import os
import unicodedata
import secrets
from pathlib import Path

from dotenv import load_dotenv  # type: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
from flask import Flask  # type: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
from werkzeug.middleware.proxy_fix import ProxyFix  # type: ignore[import-not-found]  # pyright: ignore[reportMissingImports]

from .alerts import create_alert_dispatcher
from .config import DEFAULT_RISK_THRESHOLD
from .db import init_db
from .email_sender import create_email_sender
from .replay import ReplayManager


def _clean_env(name: str, default: str = "") -> str:
    """Read an env var, dropping invisible format characters and whitespace.

    Values copied from web pages or chat apps often carry hidden Unicode
    direction marks (for example U+2066 and U+2069) that str.strip() keeps.
    """
    value = os.environ.get(name, default) or ""
    return "".join(
        ch for ch in value if unicodedata.category(ch) != "Cf"
    ).strip()


def create_app(test_config: dict | None = None) -> Flask:
    """Create the Flask app and initialize its SQLite database."""
    load_dotenv(Path(__file__).parents[1] / ".env")
    debug_enabled = os.environ.get("FLASK_DEBUG", "0") == "1"
    secret_key = (os.environ.get("SECRET_KEY") or "").strip()
    if test_config and test_config.get("SECRET_KEY"):
        secret_key = str(test_config["SECRET_KEY"]).strip()
    if not secret_key:
        if debug_enabled:
            secret_key = secrets.token_hex(32)
        else:
            raise RuntimeError(
                "SECRET_KEY must be set in the environment. "
                "For local development only, set FLASK_DEBUG=1 to use a "
                "temporary per-run key."
            )

    app = Flask(__name__, instance_relative_config=True)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
    app.config.from_mapping(
        SECRET_KEY=secret_key,
        DEMO_AUTOVERIFY=os.environ.get("DEMO_AUTOVERIFY", "0") == "1",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=not debug_enabled,
        SMTP_HOST=os.environ.get("SMTP_HOST", ""),
        SMTP_PORT=int(os.environ.get("SMTP_PORT", "587")),
        SMTP_USERNAME=os.environ.get("SMTP_USERNAME", ""),
        SMTP_PASSWORD=os.environ.get("SMTP_PASSWORD", ""),
        SMTP_FROM_EMAIL=os.environ.get("SMTP_FROM_EMAIL", ""),
        SMTP_USE_TLS=os.environ.get("SMTP_USE_TLS", "1") == "1",
        BREVO_API_KEY=os.environ.get("BREVO_API_KEY", ""),
        EMAIL_FROM=os.environ.get("EMAIL_FROM", ""),
        DATABASE=os.environ.get(
            "MONETRA_DATABASE",
            str(Path(app.instance_path) / "silvershield.sqlite"),
        ),
        ALERT_RESPONSE_TIMEOUT_SECONDS=int(
            os.environ.get("ALERT_RESPONSE_TIMEOUT_SECONDS", "20")
        ),
        ADMIN_EMAILS=os.environ.get("ADMIN_EMAILS", ""),
        RISK_THRESHOLD=float(
            os.environ.get("RISK_THRESHOLD", str(DEFAULT_RISK_THRESHOLD))
        ),
        DEMO_REPLAY_INTERVAL_SECONDS=float(
            os.environ.get("DEMO_REPLAY_INTERVAL_SECONDS", "0.15")
        ),
        TELEGRAM_BOT_TOKEN=os.environ.get("TELEGRAM_BOT_TOKEN"),
        TELEGRAM_WEBHOOK_SECRET=os.environ.get("TELEGRAM_WEBHOOK_SECRET"),
        WHATSAPP_ACCESS_TOKEN=_clean_env("WHATSAPP_ACCESS_TOKEN"),
        WHATSAPP_PHONE_NUMBER_ID=_clean_env("WHATSAPP_PHONE_NUMBER_ID"),
        WHATSAPP_VERIFY_TOKEN=_clean_env("WHATSAPP_VERIFY_TOKEN"),
        WHATSAPP_APP_SECRET=_clean_env("WHATSAPP_APP_SECRET"),
        WHATSAPP_TEMPLATE_NAME=_clean_env("WHATSAPP_TEMPLATE_NAME", "monetra_alert"),
        WHATSAPP_TEMPLATE_LANGUAGE=_clean_env("WHATSAPP_TEMPLATE_LANGUAGE", "en"),
        WHATSAPP_API_VERSION=_clean_env("WHATSAPP_API_VERSION", "v21.0"),
        VOICE_PROVIDER=os.environ.get("VOICE_PROVIDER", "log"),
        TWILIO_ACCOUNT_SID=_clean_env("TWILIO_ACCOUNT_SID"),
        TWILIO_AUTH_TOKEN=_clean_env("TWILIO_AUTH_TOKEN"),
        TWILIO_FROM_NUMBER=os.environ.get("TWILIO_FROM_NUMBER", ""),
        TWILIO_TO_NUMBER=os.environ.get("TWILIO_TO_NUMBER", ""),
        WHATSAPP_PROVIDER=_clean_env("WHATSAPP_PROVIDER", "meta") or "meta",
        TWILIO_WHATSAPP_FROM=(
            _clean_env("TWILIO_WHATSAPP_FROM") or "whatsapp:+14155238886"
        ),
        TWILIO_CONTENT_SID=_clean_env("TWILIO_CONTENT_SID"),
        TWILIO_WEBHOOK_URL=_clean_env("TWILIO_WEBHOOK_URL"),
        GMAIL_INGESTION_ENABLED=os.environ.get("GMAIL_INGESTION_ENABLED", "0") == "1",
        GMAIL_TOKEN_FILE=os.environ.get("GMAIL_TOKEN_FILE", "token.json"),
        GMAIL_QUERY=os.environ.get("GMAIL_QUERY", "newer_than:1d"),
        GMAIL_POLL_INTERVAL_SECONDS=int(
            os.environ.get("GMAIL_POLL_INTERVAL_SECONDS", "60")
        ),
        IMAP_ENABLED=os.environ.get("IMAP_ENABLED", "0") == "1",
        IMAP_HOST=_clean_env("IMAP_HOST", "imap.gmail.com") or "imap.gmail.com",
        IMAP_USERNAME=_clean_env("IMAP_USERNAME"),
        IMAP_PASSWORD=_clean_env("IMAP_PASSWORD"),
        IMAP_FROM_FILTER=_clean_env("IMAP_FROM_FILTER"),
        IMAP_POLL_INTERVAL_SECONDS=int(
            os.environ.get("IMAP_POLL_INTERVAL_SECONDS", "30")
        ),
        PORT=int(os.environ.get("PORT", "5002")),
        DEBUG=debug_enabled,
    )

    if test_config:
        app.config.update(test_config)
    if "SESSION_COOKIE_SECURE" not in (test_config or {}):
        app.config["SESSION_COOKIE_SECURE"] = not app.config.get("DEBUG", False)
    if not app.config.get("SECRET_KEY"):
        raise RuntimeError("SECRET_KEY must not be empty")

    phone_id = str(app.config.get("WHATSAPP_PHONE_NUMBER_ID") or "")
    if phone_id and not phone_id.isdigit():
        app.logger.warning(
            "WHATSAPP_PHONE_NUMBER_ID should be digits only (the numeric "
            "'Phone number ID' from Meta API Setup, not the phone number)."
        )
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    init_db(app)
    app.extensions["email_sender"] = create_email_sender(app.config)
    alert_dispatcher = create_alert_dispatcher(app.config)
    app.extensions["replay_manager"] = ReplayManager(
        str(app.config["DATABASE"]),
        interval_seconds=float(app.config["DEMO_REPLAY_INTERVAL_SECONDS"]),
        alert_dispatcher=alert_dispatcher,
        risk_threshold=float(app.config["RISK_THRESHOLD"]),
    )
    from .imap_ingestion import IMAPIngestionService, IMAPIngestionWorker

    imap_service = IMAPIngestionService(
        str(app.config["DATABASE"]),
        app.extensions["replay_manager"],
        host=str(app.config["IMAP_HOST"]),
        username=str(app.config["IMAP_USERNAME"]),
        password=str(app.config["IMAP_PASSWORD"]),
        from_filter=str(app.config["IMAP_FROM_FILTER"]),
    )
    app.extensions["imap_ingestion_service"] = imap_service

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
    if app.config["IMAP_ENABLED"] and (
        not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    ):
        worker = IMAPIngestionWorker(
            imap_service,
            poll_interval_seconds=float(app.config["IMAP_POLL_INTERVAL_SECONDS"]),
        )
        worker.start()
        app.extensions["imap_ingestion_worker"] = worker
    return app
