"""HTTP routes for SilverShield."""

import hashlib
import hmac
import re
import sqlite3
from collections.abc import Mapping

from flask import (
    Blueprint,
    abort,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from .alerts import update_alert_status
from .db import get_db
from .replay import dashboard_snapshot

bp = Blueprint("main", __name__)


@bp.get("/")
def home():
    """Render the transaction and alert dashboard."""
    database = get_db()
    if _get_setting(database, "onboarding_complete", "0") != "1":
        step = int(_get_setting(database, "onboarding_step", "1"))
        return redirect(url_for("main.onboarding", step=step))
    return render_template("dashboard.html", dashboard=dashboard_snapshot(database))


@bp.route("/onboarding/<int:step>", methods=["GET", "POST"])
def onboarding(step: int):
    """Run the mock email-consent and family-contact setup flow."""
    if step not in (1, 2, 3):
        abort(404)

    database = get_db()
    if _get_setting(database, "onboarding_complete", "0") == "1":
        return redirect(url_for("main.home"))
    current_step = int(_get_setting(database, "onboarding_step", "1"))
    if step != current_step:
        return redirect(url_for("main.onboarding", step=current_step))

    error = None
    name = ""
    telegram_chat_id = ""
    whatsapp_number = ""
    if request.method == "POST":
        if step == 1:
            _set_setting(database, "onboarding_step", "2")
            database.commit()
            return redirect(url_for("main.onboarding", step=2))
        if step == 2:
            name = request.form.get("name", "").strip()
            telegram_chat_id = request.form.get("telegram_chat_id", "").strip()
            raw_whatsapp_number = request.form.get("whatsapp_number", "").strip()
            whatsapp_number = re.sub(r"[\s-]", "", raw_whatsapp_number)
            if whatsapp_number.startswith("+"):
                whatsapp_number = whatsapp_number[1:]

            if not name:
                error = "Enter a contact name."
            elif raw_whatsapp_number and not re.fullmatch(
                r"[0-9]{8,15}", whatsapp_number
            ):
                error = (
                    "Enter a WhatsApp number with 8 to 15 digits, including "
                    "the country code."
                )
            elif not telegram_chat_id and not whatsapp_number:
                error = "Enter a Telegram chat ID or a WhatsApp number."
            else:
                try:
                    database.execute(
                        """
                        INSERT INTO contacts (
                            name, telegram_chat_id, whatsapp_number
                        ) VALUES (?, ?, ?)
                        """,
                        (
                            name,
                            telegram_chat_id or None,
                            whatsapp_number or None,
                        ),
                    )
                except sqlite3.IntegrityError:
                    database.rollback()
                    error = "That Telegram chat ID is already saved."
                else:
                    _set_setting(database, "onboarding_step", "3")
                    database.commit()
                    return redirect(url_for("main.onboarding", step=3))
        else:
            _set_setting(database, "onboarding_complete", "1")
            database.commit()
            return redirect(url_for("main.home"))

    return render_template(
        "onboarding.html",
        step=step,
        error=error,
        name=name,
        telegram_chat_id=telegram_chat_id,
        whatsapp_number=whatsapp_number,
    ), (400 if error else 200)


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

    error = None
    try:
        results = evaluate_scenarios()
    except (OSError, KeyError, ValueError, RuntimeError) as caught:
        current_app.logger.exception("Could not calculate evaluation metrics")
        error = str(caught)
        results = []

    database = get_db()
    history = [
        dict(row)
        for row in database.execute(
            """
            SELECT id, scenario, risk_threshold, precision, recall, detection_delay,
                   status, started_at, completed_at
            FROM demo_runs ORDER BY id DESC LIMIT 50
            """
        )
    ]
    runs_by_id = {str(run["id"]): run for run in history}
    run_a = runs_by_id.get(request.args.get("run_a", ""))
    run_b = runs_by_id.get(request.args.get("run_b", ""))
    return render_template(
        "metrics.html",
        metrics=results,
        error=error,
        run_history=history,
        run_a=run_a,
        run_b=run_b,
    ), (503 if error else 200)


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


@bp.route("/whatsapp/webhook", methods=["GET", "POST"])
def whatsapp_webhook():
    """Verify Meta's webhook and apply signed quick-reply callbacks."""
    if request.method == "GET":
        verify_token = str(current_app.config.get("WHATSAPP_VERIFY_TOKEN") or "")
        if not verify_token:
            return "", 503
        mode = request.args.get("hub.mode", "")
        supplied_token = request.args.get("hub.verify_token", "")
        if mode == "subscribe" and hmac.compare_digest(
            verify_token, supplied_token
        ):
            return (
                request.args.get("hub.challenge", ""),
                200,
                {"Content-Type": "text/plain; charset=utf-8"},
            )
        return "", 403

    app_secret = str(current_app.config.get("WHATSAPP_APP_SECRET") or "")
    if not app_secret:
        return "", 403
    raw_body = request.get_data(cache=True)
    supplied_signature = request.headers.get("X-Hub-Signature-256", "")
    expected_signature = "sha256=" + hmac.new(
        app_secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_signature, supplied_signature):
        return "", 403

    update = request.get_json(silent=True)
    entries = update.get("entry") if isinstance(update, Mapping) else None
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            changes = entry.get("changes")
            if not isinstance(changes, list):
                continue
            for change in changes:
                if not isinstance(change, Mapping):
                    continue
                value = change.get("value")
                messages = value.get("messages") if isinstance(value, Mapping) else None
                if not isinstance(messages, list):
                    continue
                for message in messages:
                    if (
                        not isinstance(message, Mapping)
                        or message.get("type") != "button"
                    ):
                        continue
                    button = message.get("button")
                    payload = (
                        button.get("payload") if isinstance(button, Mapping) else None
                    )
                    if not isinstance(payload, str):
                        continue
                    try:
                        update_alert_status(get_db(), payload)
                    except ValueError:
                        continue
    return jsonify(status="ok")


def _get_setting(database, key: str, default: str) -> str:
    row = database.execute(
        "SELECT value FROM app_settings WHERE key = ?", (key,)
    ).fetchone()
    return row["value"] if row else default


def _set_setting(database, key: str, value: str) -> None:
    database.execute(
        """
        INSERT INTO app_settings (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value),
    )
