"""HTTP routes for SilverShield."""

import hmac
from collections.abc import Mapping

from flask import Blueprint, current_app, jsonify, render_template_string, request

from .alerts import update_alert_status
from .db import get_db

bp = Blueprint("main", __name__)


@bp.get("/")
def home():
    """Provide a landing page when the app is opened in a browser."""
    return render_template_string(
        """
        <!doctype html>
        <html lang="en">
          <head>
            <meta charset="utf-8">
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <title>Monetra</title>
          </head>
          <body>
            <main>
              <h1>Monetra</h1>
              <p>The transaction monitoring service is running.</p>
              <p>Service status: <a href="{{ url_for('main.health') }}">Health check</a></p>
            </main>
          </body>
        </html>
        """
    )


@bp.get("/health")
def health():
    """Report app and database availability."""
    get_db().execute("SELECT 1")
    return jsonify(status="ok")


@bp.post("/telegram/webhook")
def telegram_webhook():
    """Accept authenticated Telegram callback updates for alert buttons."""
    secret = current_app.config.get("TELEGRAM_WEBHOOK_SECRET")
    if not secret:
        return jsonify(error="Telegram webhook secret is not configured"), 503
    supplied_secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token", ""
    )
    if not hmac.compare_digest(str(secret), supplied_secret):
        return jsonify(error="Invalid webhook secret"), 403

    update = request.get_json(silent=True)
    callback = update.get("callback_query") if isinstance(update, Mapping) else None
    callback_data = callback.get("data") if isinstance(callback, Mapping) else None
    if not isinstance(callback_data, str):
        return jsonify(error="Missing callback data"), 400

    try:
        updated = update_alert_status(get_db(), callback_data)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    if not updated:
        return jsonify(error="Alert is missing or already answered"), 409
    return jsonify(status="updated")
