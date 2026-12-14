"""HTTP routes for SilverShield."""

import hmac
from collections.abc import Mapping

from flask import (
    Blueprint,
    current_app,
    jsonify,
    render_template,
    request,
)

from .alerts import update_alert_status
from .db import get_db
from .replay import dashboard_snapshot

bp = Blueprint("main", __name__)


@bp.get("/")
def home():
    """Render the transaction and alert dashboard."""
    return render_template("dashboard.html", dashboard=dashboard_snapshot(get_db()))


@bp.get("/api/dashboard")
def dashboard_data():
    """Return fresh dashboard data while a demo scenario is replaying."""
    return jsonify(dashboard_snapshot(get_db()))


@bp.post("/demo/<scenario>")
def start_demo(scenario: str):
    """Start one accelerated scenario replay in a background thread."""
    manager = current_app.extensions["replay_manager"]
    try:
        run_id = manager.start(scenario)
    except ValueError as error:
        return jsonify(error=str(error)), 404
    except RuntimeError as error:
        return jsonify(error=str(error)), 409
    return jsonify(run_id=run_id, status="running"), 202


@bp.get("/metrics")
def metrics():
    """Render the model and rule-baseline evaluation results."""
    from evaluate import evaluate_scenarios

    try:
        results = evaluate_scenarios()
    except (OSError, KeyError, ValueError, RuntimeError) as error:
        current_app.logger.exception("Could not calculate evaluation metrics")
        return (
            render_template("metrics.html", metrics=[], error=str(error)),
            503,
        )
    return render_template("metrics.html", metrics=results, error=None)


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
