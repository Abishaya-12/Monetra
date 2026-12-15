"""HTTP routes for SilverShield."""

import hashlib
import hmac
import math
import re
import secrets
import sqlite3
from base64 import b64encode
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from functools import wraps
from http.client import HTTPException
from typing import Callable
from xml.sax.saxutils import escape as xml_escape

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from .alerts import (
    AwaitingReplyError,
    SANDBOX_AWAITING_REPLY_NOTE,
    create_whatsapp_notifier,
    update_alert_status,
)
from .db import get_db
from .detector import Detection
from .email_sender import BrevoEmailSender, ConsoleEmailSender, SmtpEmailSender
from .replay import dashboard_snapshot

bp = Blueprint("main", __name__)
CSRF_COOKIE_NAME = "monetra_csrf_token"


def _is_admin_email(email: str) -> bool:
    allowed_emails = {
        value.strip().casefold()
        for value in str(current_app.config.get("ADMIN_EMAILS", "")).split(",")
        if value.strip()
    }
    return email.strip().casefold() in allowed_emails


def _normalize_whatsapp_number(value: str) -> str:
    number = re.sub(r"[\s-]", "", value)
    return number[1:] if number.startswith("+") else number


@bp.before_app_request
def csrf_protect() -> Response | None:
    """Require a session-bound CSRF token for every non-webhook POST."""
    if request.method != "POST" or request.endpoint in {
        "main.telegram_webhook",
        "main.whatsapp_webhook",
        "main.twilio_whatsapp_webhook",
    }:
        return None

    expected = request.cookies.get(CSRF_COOKIE_NAME, "")
    supplied = request.form.get("csrf_token") or request.headers.get(
        "X-CSRF-Token", ""
    )
    if (
        not isinstance(expected, str)
        or not isinstance(supplied, str)
        or not expected
        or not supplied
        or not hmac.compare_digest(expected, supplied)
    ):
        abort(400, description="CSRF token missing or invalid.")
    return None


@bp.app_context_processor
def inject_csrf_token() -> dict[str, str]:
    """Make a double-submit token available to form templates."""
    token = request.cookies.get(CSRF_COOKIE_NAME)
    if not token:
        token = secrets.token_urlsafe(32)
        g.csrf_token = token
    return {"csrf_token": token}


@bp.app_context_processor
def inject_email_delivery_status() -> dict[str, bool]:
    """Expose whether account verification emails use a configured SMTP sender."""
    return {
        "email_delivery_configured": isinstance(
            current_app.extensions.get("email_sender"),
            (BrevoEmailSender, SmtpEmailSender),
        )
    }


@bp.app_context_processor
def inject_admin_status() -> dict[str, bool]:
    user = getattr(g, "user", None)
    return {
        "is_admin_account": bool(
            user and _is_admin_email(str(user["email"]))
        )
    }


@bp.after_app_request
def set_csrf_cookie(response: Response) -> Response:
    """Persist a CSRF token outside the Flask login session."""
    token = getattr(g, "csrf_token", None)
    if token:
        response.set_cookie(
            CSRF_COOKIE_NAME,
            token,
            httponly=True,
            secure=bool(current_app.config["SESSION_COOKIE_SECURE"]),
            samesite="Lax",
            path="/",
        )
    return response


def _session_user() -> sqlite3.Row | None:
    """Load the authenticated user into the request context, if present."""
    user_id = session.get("user_id")
    if not isinstance(user_id, int):
        session.clear()
        return None

    user = get_db().execute(
        """
        SELECT id, email, email_verified_at, onboarding_step,
               onboarding_completed_at
        FROM users WHERE id = ?
        """,
        (user_id,),
    ).fetchone()
    if user is None:
        session.clear()
        return None
    g.user = user
    return user


def _redirect_for_account(
    onboarding_step: int | None = None,
) -> Response | None:
    """Apply the login, verification, and onboarding redirect order."""
    user = _session_user()
    if user is None:
        return redirect(url_for("main.login"))
    if user["email_verified_at"] is None:
        return redirect(url_for("main.verify_email"))
    if user["onboarding_completed_at"] is None:
        next_step = int(user["onboarding_step"])
        if onboarding_step == next_step:
            return None
        return redirect(url_for("main.onboarding", step=next_step))
    if request.endpoint == "main.onboarding":
        return redirect(url_for("main.home"))
    return None


def _auth_rate_limit_keys(email: str) -> tuple[str | None, str | None]:
    secret = current_app.config["SECRET_KEY"]
    key = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)

    def digest(kind: str, value: str) -> str:
        return hmac.new(
            key, f"{kind}:{value}".encode("utf-8"), hashlib.sha256
        ).hexdigest()

    email_hash = digest("email", email) if email else None
    ip_address = request.remote_addr or ""
    ip_hash = digest("ip", ip_address) if ip_address else None
    return email_hash, ip_hash


def _auth_rate_limited(email: str) -> bool:
    email_hash, ip_hash = _auth_rate_limit_keys(email)
    cutoff = datetime.now(timezone.utc).timestamp() - 15 * 60
    database = get_db()
    database.execute(
        "DELETE FROM auth_attempts WHERE attempted_at <= ?",
        (cutoff,),
    )
    database.commit()
    if email_hash:
        count = database.execute(
            """
            SELECT COUNT(*) FROM auth_attempts
            WHERE email_hash = ? AND attempted_at > ?
            """,
            (email_hash, cutoff),
        ).fetchone()[0]
        if count >= 5:
            return True
    if ip_hash:
        count = database.execute(
            """
            SELECT COUNT(*) FROM auth_attempts
            WHERE ip_hash = ? AND attempted_at > ?
            """,
            (ip_hash, cutoff),
        ).fetchone()[0]
        if count >= 5:
            return True
    return False


def _record_auth_failure(email: str) -> None:
    email_hash, ip_hash = _auth_rate_limit_keys(email)
    now = datetime.now(timezone.utc).timestamp()
    database = get_db()
    database.execute(
        """
        INSERT INTO auth_attempts (email_hash, ip_hash, attempted_at)
        VALUES (?, ?, ?)
        """,
        (email_hash, ip_hash, now),
    )
    database.commit()


def login_required(view: Callable) -> Callable:
    """Require a valid user ID in the session for a route."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        if _session_user() is None:
            if request.endpoint in {"main.dashboard_data", "main.start_demo"}:
                return jsonify(error="Authentication required"), 401
            return redirect(url_for("main.login"))
        return view(*args, **kwargs)

    return wrapped


def verified_required(view: Callable) -> Callable:
    """Require a logged-in user with a verified email address."""

    @login_required
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user["email_verified_at"] is None:
            return redirect(url_for("main.verify_email"))
        return view(*args, **kwargs)

    return wrapped


def onboarded_required(view: Callable) -> Callable:
    """Require a logged-in user to have completed the setup flow."""

    @verified_required
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user["onboarding_completed_at"] is None:
            if request.endpoint in {"main.dashboard_data", "main.start_demo"}:
                return jsonify(error="Onboarding required"), 403
            return redirect(
                url_for("main.onboarding", step=int(g.user["onboarding_step"]))
            )
        return view(*args, **kwargs)

    return wrapped


def admin_required(view: Callable) -> Callable:
    """Require a verified, onboarded account listed in ADMIN_EMAILS."""

    @onboarded_required
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not _is_admin_email(str(g.user["email"])):
            abort(403)
        return view(*args, **kwargs)

    return wrapped


@bp.route("/signup", methods=["GET", "POST"])
def signup():
    """Create an account and start email verification."""
    if session.get("user_id"):
        return redirect(url_for("main.home"))

    error = None
    rate_limited = False
    email = ""
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if _auth_rate_limited(email):
            error = "Too many attempts. Try again later."
            rate_limited = True
        elif not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            error = "Enter a valid email address."
            _record_auth_failure(email)
        elif len(password) < 10:
            error = "Password must be at least 10 characters."
            _record_auth_failure(email)
        else:
            database = get_db()
            created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            demo_autoverify = bool(current_app.config["DEMO_AUTOVERIFY"])
            try:
                cursor = database.execute(
                    """
                    INSERT INTO users (
                        email, password_hash, email_verified_at, created_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        email,
                        generate_password_hash(password),
                        created_at if demo_autoverify else None,
                        created_at,
                    ),
                )
            except sqlite3.IntegrityError:
                database.rollback()
                error = "An account with this email already exists."
                _record_auth_failure(email)
            else:
                database.commit()
                user_id = int(cursor.lastrowid)
                session.clear()
                session["user_id"] = user_id
                if demo_autoverify:
                    return redirect(url_for("main.onboarding", step=1))
                try:
                    _issue_verification_email(user_id, email)
                except RuntimeError as delivery_error:
                    current_app.logger.error(
                        "Could not deliver SilverShield verification email for "
                        "user %s: %s",
                        user_id,
                        delivery_error,
                    )
                    return render_template(
                        "verify.html",
                        email=email,
                        error=str(delivery_error),
                        allow_resend=True,
                        cooldown_remaining=_verification_cooldown_remaining(
                            user_id
                        ),
                        debug_verification_url=None,
                    ), 503
                return redirect(url_for("main.verify_email"))

    return render_template(
        "signup.html",
        error=error,
        email=email,
        demo_autoverify=bool(current_app.config["DEMO_AUTOVERIFY"]),
    ), (
        429 if rate_limited else 400 if error else 200
    )


@bp.route("/login", methods=["GET", "POST"])
def login():
    """Authenticate an account using its normalized email and password."""
    if session.get("user_id"):
        return redirect(url_for("main.home"))

    error = None
    rate_limited = False
    email = ""
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if _auth_rate_limited(email):
            error = "Too many attempts. Try again later."
            rate_limited = True
        else:
            user = get_db().execute(
                """
                SELECT id, password_hash, email_verified_at
                FROM users WHERE email = ?
                """,
                (email,),
            ).fetchone()
            if user is None or not check_password_hash(
                user["password_hash"], password
            ):
                error = "Invalid email or password."
                _record_auth_failure(email)
            else:
                # Flask's signed-cookie session has no server-side ID to rotate.
                # Clearing it before login ensures the new cookie contains only the user ID.
                session.clear()
                session["user_id"] = int(user["id"])
                if user["email_verified_at"] is None:
                    return redirect(url_for("main.verify_email"))
                return redirect(url_for("main.home"))

    return render_template("login.html", error=error, email=email), (
        429 if rate_limited else 400 if error else 200
    )


@bp.post("/logout")
def logout():
    """End the current browser session."""
    session.clear()
    return redirect(url_for("main.login"))


@bp.get("/verify")
@login_required
def verify_email():
    """Show the verification-pending page for the signed-in user."""
    if g.user["email_verified_at"] is not None:
        return redirect(url_for("main.home"))
    return render_template(
        "verify.html",
        email=g.user["email"],
        error=None,
        allow_resend=True,
        cooldown_remaining=_verification_cooldown_remaining(int(g.user["id"])),
        debug_verification_url=(
            session.get("debug_verification_url")
            if current_app.debug
            else None
        ),
    )


@bp.get("/verify/<token>")
def verify_email_token(token: str):
    """Verify an account with a valid, unexpired, single-use token."""
    database = get_db()
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    record = database.execute(
        """
        SELECT id, user_id, expires_at, used_at
        FROM email_verification_tokens
        WHERE token_hash = ?
        """,
        (token_hash,),
    ).fetchone()
    now = datetime.now(timezone.utc)
    invalid_link = (
        record is None
        or record["used_at"] is not None
        or _parse_utc_timestamp(record["expires_at"]) <= now
    )
    if invalid_link:
        return render_template(
            "verify.html",
            email=None,
            error="This verification link is invalid, expired, or already used.",
            allow_resend=False,
        ), 400

    now_text = now.isoformat(timespec="microseconds")
    cursor = database.execute(
        """
        UPDATE email_verification_tokens
        SET used_at = ?
        WHERE id = ? AND used_at IS NULL AND expires_at > ?
        """,
        (now_text, record["id"], now_text),
    )
    if cursor.rowcount != 1:
        database.rollback()
        return render_template(
            "verify.html",
            email=None,
            error="This verification link is invalid, expired, or already used.",
            allow_resend=False,
        ), 400

    database.execute(
        """
        UPDATE users
        SET email_verified_at = COALESCE(email_verified_at, ?)
        WHERE id = ?
        """,
        (now_text, record["user_id"]),
    )
    database.commit()

    current_user_id = session.get("user_id")
    if current_user_id == int(record["user_id"]):
        return redirect(url_for("main.home"))
    if current_user_id is not None:
        session.clear()
    return redirect(url_for("main.login"))


@bp.post("/verify/resend")
@login_required
def resend_verification():
    """Resend a verification email no more than once per minute per user."""
    if g.user["email_verified_at"] is not None:
        return redirect(url_for("main.home"))

    user_id = int(g.user["id"])
    email = str(g.user["email"])
    try:
        cooldown = _issue_verification_email(user_id, email)
    except RuntimeError as delivery_error:
        current_app.logger.error(
            "Could not resend SilverShield verification email for user %s: %s",
            user_id,
            delivery_error,
        )
        return render_template(
            "verify.html",
            email=email,
            error=str(delivery_error),
            allow_resend=True,
            cooldown_remaining=_verification_cooldown_remaining(user_id),
            debug_verification_url=None,
        ), 503
    if cooldown:
        return render_template(
            "verify.html",
            email=email,
            error=(
                "Please wait before requesting another verification email."
            ),
            allow_resend=True,
            cooldown_remaining=cooldown,
            debug_verification_url=None,
        ), 429
    return redirect(url_for("main.verify_email"))


@bp.get("/")
def home():
    """Render the transaction and alert dashboard."""
    response = _redirect_for_account()
    if response is not None:
        return response
    database = get_db()
    user = g.user
    return render_template(
        "dashboard.html",
        dashboard=dashboard_snapshot(database, int(user["id"])),
        user_email=user["email"],
    )


@bp.route("/inbox", methods=["GET", "POST"])
@verified_required
def inbox():
    """Display parsed bank alerts and provide manual check/paste actions."""
    database = get_db()
    user_id = int(g.user["id"])
    service = current_app.extensions["imap_ingestion_service"]
    message = None
    error = None

    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "check":
            if not current_app.config.get("IMAP_ENABLED"):
                error = "IMAP polling is disabled. Configure IMAP_ENABLED=1 to connect an inbox."
            else:
                try:
                    count = service.poll_once(user_id=user_id)
                except Exception as polling_error:
                    current_app.logger.error(
                        "Manual IMAP check failed (%s); message content was not logged",
                        type(polling_error).__name__,
                    )
                    error = (
                        "Could not check the connected inbox. Verify the IMAP "
                        "settings and that IMAP_USERNAME matches your account email."
                    )
                else:
                    message = (
                        f"Inbox checked. {count} parsed transaction(s) stored."
                    )
        elif action == "paste":
            subject = request.form.get("subject", "").strip()[:500]
            body = request.form.get("email_text", "")
            if not body.strip():
                error = "Paste the bank alert email text to analyze it."
            elif len(body) > 250_000:
                error = "The pasted email is too large to analyze."
            else:
                try:
                    transaction_id, flagged = service.ingest_pasted_email(
                        user_id, subject, body
                    )
                except Exception as ingestion_error:
                    current_app.logger.error(
                        "Pasted alert processing failed (%s); message content was not logged",
                        type(ingestion_error).__name__,
                    )
                    error = "Could not analyze the pasted alert. Please try again."
                else:
                    if transaction_id is None:
                        error = (
                            "This email could not be parsed. Include the amount, "
                            "debit or credit, date, receiver, and account last four digits."
                        )
                    else:
                        verdict = "Suspicious" if flagged else "Normal"
                        message = (
                            f"Email analyzed as {verdict} "
                            f"(transaction #{transaction_id})."
                        )
        else:
            abort(400, description="Choose an inbox action.")

    emails = [
        dict(row)
        for row in database.execute(
            """
            SELECT i.id, i.sender, i.received_at, i.parse_status,
                   t.amount, t.receiver, t.risk_score,
                   (SELECT a.status FROM alerts a
                    WHERE a.transaction_id = t.id
                    ORDER BY a.id DESC LIMIT 1) AS alert_status
            FROM inbox_messages i
            LEFT JOIN transactions t ON t.id = i.transaction_id
            WHERE i.user_id = ?
            ORDER BY i.processed_at DESC, i.id DESC
            LIMIT 20
            """,
            (user_id,),
        )
    ]
    sync_state = database.execute(
        "SELECT last_checked_at FROM imap_sync_state WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    imap_configured = bool(
        current_app.config.get("IMAP_ENABLED")
        and current_app.config.get("IMAP_HOST")
        and current_app.config.get("IMAP_USERNAME")
        and current_app.config.get("IMAP_PASSWORD")
    )
    return render_template(
        "inbox.html",
        emails=emails,
        message=message,
        error=error,
        last_checked=sync_state["last_checked_at"] if sync_state else None,
        imap_enabled=bool(current_app.config.get("IMAP_ENABLED")),
        imap_configured=imap_configured,
        setup_url=(
            url_for("main.onboarding", step=int(g.user["onboarding_step"]))
            if g.user["onboarding_completed_at"] is None
            else None
        ),
    )


@bp.route("/onboarding/<int:step>", methods=["GET", "POST"])
def onboarding(step: int):
    """Run the mock email-consent and family-contact setup flow."""
    if step not in (1, 2, 3):
        abort(404)

    response = _redirect_for_account(onboarding_step=step)
    if response is not None:
        return response
    database = get_db()
    user = g.user
    user_id = int(user["id"])
    current_step = int(user["onboarding_step"])

    error = None
    name = ""
    telegram_chat_id = ""
    whatsapp_number = ""
    if request.method == "POST":
        if step == 1:
            database.execute(
                "UPDATE users SET onboarding_step = 2 WHERE id = ?", (user_id,)
            )
            database.commit()
            return redirect(url_for("main.onboarding", step=2))
        if step == 2:
            name = request.form.get("name", "").strip()
            telegram_chat_id = request.form.get("telegram_chat_id", "").strip()
            raw_whatsapp_number = request.form.get("whatsapp_number", "").strip()
            whatsapp_number = _normalize_whatsapp_number(raw_whatsapp_number)
            telegram_enabled = bool(current_app.config.get("TELEGRAM_BOT_TOKEN"))
            if not telegram_enabled:
                telegram_chat_id = ""

            if not name:
                error = "Enter a contact name."
            elif not whatsapp_number:
                error = "Enter a WhatsApp number with country code."
            elif not re.fullmatch(
                r"[0-9]{8,15}", whatsapp_number
            ):
                error = (
                    "Enter a WhatsApp number with 8 to 15 digits, including "
                    "the country code."
                )
            elif telegram_enabled and telegram_chat_id and not re.fullmatch(
                r"[0-9]+", telegram_chat_id
            ):
                error = "Enter a valid Telegram chat ID."
            elif database.execute(
                """
                SELECT 1 FROM contacts
                WHERE user_id = ? AND whatsapp_number = ?
                """,
                (user_id, whatsapp_number),
            ).fetchone():
                error = "That WhatsApp number is already saved."
            else:
                try:
                    database.execute(
                        """
                        INSERT INTO contacts (
                            user_id, name, telegram_chat_id, whatsapp_number
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (
                            user_id,
                            name,
                            telegram_chat_id or None,
                            whatsapp_number or None,
                        ),
                    )
                except sqlite3.IntegrityError:
                    database.rollback()
                    error = "That Telegram chat ID is already saved."
                else:
                    database.execute(
                        "UPDATE users SET onboarding_step = 3 WHERE id = ?",
                        (user_id,),
                    )
                    database.commit()
                    return redirect(url_for("main.onboarding", step=3))
        else:
            database.execute(
                """
                UPDATE users
                SET onboarding_completed_at = ?
                WHERE id = ?
                """,
                (
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    user_id,
                ),
            )
            database.commit()
            return redirect(url_for("main.home"))

    return render_template(
        "onboarding.html",
        step=step,
        error=error,
        name=name,
        telegram_chat_id=telegram_chat_id,
        whatsapp_number=whatsapp_number,
        telegram_enabled=bool(current_app.config.get("TELEGRAM_BOT_TOKEN")),
    ), (400 if error else 200)


@bp.get("/api/dashboard")
@onboarded_required
def dashboard_data():
    """Return fresh dashboard data while a demo scenario is replaying."""
    return jsonify(dashboard_snapshot(get_db(), int(g.user["id"])))


@bp.post("/demo/<scenario>")
@onboarded_required
def start_demo(scenario: str):
    """Start one accelerated scenario replay in a background thread."""
    manager = current_app.extensions["replay_manager"]
    try:
        run_id = manager.start(scenario, int(g.user["id"]))
    except ValueError as error:
        return jsonify(error=str(error)), 404
    except RuntimeError as error:
        return jsonify(error=str(error)), 409
    return jsonify(run_id=run_id, status="running"), 202


@bp.get("/metrics")
@onboarded_required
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
            FROM demo_runs WHERE user_id = ? ORDER BY id DESC LIMIT 50
            """,
            (int(g.user["id"]),),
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


@bp.route("/whatsapp/test", methods=["GET", "POST"])
@onboarded_required
def whatsapp_test():
    """Send an approved WhatsApp template to one of this user's contacts."""
    database = get_db()
    user_id = int(g.user["id"])
    contacts = [
        dict(row)
        for row in database.execute(
            """
            SELECT id, name, whatsapp_number, last_inbound_at FROM contacts
            WHERE user_id = ? AND enabled = 1 AND whatsapp_number IS NOT NULL
            ORDER BY priority, id
            """,
            (user_id,),
        )
    ]
    try:
        notifier = create_whatsapp_notifier(current_app.config)
        notifier_configuration_error = None
    except ValueError as configuration_error:
        notifier = None
        notifier_configuration_error = str(configuration_error)
    credentials_configured = notifier is not None
    error = None
    success = None
    status_code = 200

    if request.method == "POST":
        try:
            contact_id = int(request.form.get("contact_id", ""))
        except ValueError:
            contact_id = 0
        contact = next(
            (item for item in contacts if item["id"] == contact_id), None
        )
        if contact is None:
            error = "Choose a saved contact with a WhatsApp number."
            status_code = 400
        elif not credentials_configured:
            error = notifier_configuration_error or (
                "WhatsApp is not configured for the selected provider."
            )
            status_code = 503
        else:
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            transaction_data = {
                "direction": "TEST",
                "amount": 0.0,
                "receiver": "Monetra demo messenger",
            }
            reason = "Delivery test only; no bank transaction occurred."
            cursor = database.execute(
                """
                INSERT INTO transactions (
                    user_id, timestamp, amount, direction, receiver,
                    account_last4, risk_score, risk_reason, scenario
                ) VALUES (?, ?, ?, 'debit', ?, '0000', 0, ?, 'whatsapp_test')
                """,
                (
                    user_id,
                    now,
                    transaction_data["amount"],
                    transaction_data["receiver"],
                    reason,
                ),
            )
            transaction_id = int(cursor.lastrowid)
            alert_cursor = database.execute(
                "INSERT INTO alerts (transaction_id, created_at) VALUES (?, ?)",
                (transaction_id, now),
            )
            alert_id = int(alert_cursor.lastrowid)
            database.commit()
            try:
                if notifier is None:
                    raise RuntimeError(
                        notifier_configuration_error
                        or "WhatsApp is not configured for the selected provider."
                    )
                notifier.send_alert(
                    alert_id,
                    transaction_data,
                    Detection(0.0, reason, False),
                    contact,
                )
            except AwaitingReplyError:
                database.execute(
                    """
                    UPDATE alerts
                    SET status = 'awaiting_reply', delivery_note = ?,
                        delivery_error = NULL
                    WHERE id = ?
                    """,
                    (SANDBOX_AWAITING_REPLY_NOTE, alert_id),
                )
                database.commit()
                success = f"Test alert #{alert_id} is waiting for a family reply."
            except (
                RuntimeError,
                ValueError,
                UnicodeError,
                HTTPException,
                OSError,
            ) as delivery_error:
                current_app.logger.error(
                    "WhatsApp test delivery failed for user %s, alert %s",
                    user_id,
                    alert_id,
                )
                reason = str(delivery_error)
                database.execute(
                    "UPDATE alerts SET delivery_error = ? WHERE id = ?",
                    (reason, alert_id),
                )
                database.commit()
                error = f"delivery failed: {reason}"
                status_code = 502
            else:
                provider = str(
                    current_app.config.get("WHATSAPP_PROVIDER", "meta")
                ).lower()
                delivery_type = "message" if provider == "twilio" else "template"
                success = (
                    f"{provider.title()} accepted the test {delivery_type} for "
                    f"{contact['name']}. Test alert #{alert_id} is ready for "
                    "webhook replies."
                )

    recent_tests = [
        dict(row)
        for row in database.execute(
            """
            SELECT alerts.id, alerts.status, alerts.created_at,
                   alerts.delivery_error, alerts.delivery_note
            FROM alerts
            JOIN transactions ON transactions.id = alerts.transaction_id
            WHERE transactions.user_id = ?
              AND transactions.scenario = 'whatsapp_test'
            ORDER BY alerts.id DESC LIMIT 10
            """,
            (user_id,),
        )
    ]
    return render_template(
        "whatsapp_test.html",
        contacts=contacts,
        credentials_configured=credentials_configured,
        error=error,
        success=success,
        recent_tests=recent_tests,
        whatsapp_provider=str(
            current_app.config.get("WHATSAPP_PROVIDER", "meta")
        ).lower(),
        sandbox_waiting=(
            str(current_app.config.get("WHATSAPP_PROVIDER", "meta")).lower()
            == "twilio"
            and not current_app.config.get("TWILIO_CONTENT_SID")
        ),
    ), status_code


@bp.route("/admin/contacts", methods=["GET", "POST"])
@admin_required
def admin_contacts():
    """Manage this admin account's WhatsApp alert contacts."""
    database = get_db()
    user_id = int(g.user["id"])
    error = None
    status_code = 200
    name = ""
    whatsapp_number = ""

    if request.method == "POST":
        action = request.form.get("action", "add")
        if action == "delete":
            try:
                contact_id = int(request.form.get("contact_id", ""))
            except ValueError:
                error = "Choose a valid contact to remove."
                status_code = 400
            else:
                cursor = database.execute(
                    """
                    DELETE FROM contacts
                    WHERE id = ? AND user_id = ? AND whatsapp_number IS NOT NULL
                    """,
                    (contact_id, user_id),
                )
                if cursor.rowcount != 1:
                    error = "That WhatsApp contact could not be found."
                    status_code = 404
                else:
                    database.commit()
                    return redirect(url_for("main.admin_contacts"))
        elif action == "add":
            name = request.form.get("name", "").strip()
            raw_number = request.form.get("whatsapp_number", "").strip()
            whatsapp_number = _normalize_whatsapp_number(raw_number)
            if not name:
                error = "Enter a contact name."
                status_code = 400
            elif not re.fullmatch(r"[0-9]{8,15}", whatsapp_number):
                error = (
                    "Enter a WhatsApp number with 8 to 15 digits, including "
                    "the country code."
                )
                status_code = 400
            elif database.execute(
                """
                SELECT 1 FROM contacts
                WHERE user_id = ? AND whatsapp_number = ?
                LIMIT 1
                """,
                (user_id, whatsapp_number),
            ).fetchone():
                error = "That WhatsApp number is already saved."
                status_code = 400
            else:
                database.execute(
                    """
                    INSERT INTO contacts (
                        user_id, name, whatsapp_number
                    ) VALUES (?, ?, ?)
                    """,
                    (user_id, name, whatsapp_number),
                )
                database.commit()
                return redirect(url_for("main.admin_contacts"))
        else:
            abort(400)

    contacts = [
        dict(row)
        for row in database.execute(
            """
            SELECT id, name, whatsapp_number
            FROM contacts
            WHERE user_id = ? AND whatsapp_number IS NOT NULL
            ORDER BY priority, id
            """,
            (user_id,),
        )
    ]
    return render_template(
        "admin_contacts.html",
        contacts=contacts,
        error=error,
        name=name,
        whatsapp_number=whatsapp_number,
    ), status_code


@bp.get("/health")
def health():
    """Report app and database availability."""
    get_db().execute("SELECT 1")
    return jsonify(status="ok")


def _issue_verification_email(user_id: int, email: str) -> int | None:
    """Create and send a 24-hour token, enforcing the per-user resend cooldown."""
    database = get_db()
    now = datetime.now(timezone.utc)
    now_text = now.isoformat(timespec="microseconds")
    database.execute("BEGIN IMMEDIATE")
    remaining = _verification_cooldown_remaining(user_id)
    if remaining:
        database.rollback()
        return remaining

    database.execute(
        """
        UPDATE email_verification_tokens SET used_at = ?
        WHERE user_id = ? AND used_at IS NULL
        """,
        (now_text, user_id),
    )
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    database.execute(
        """
        INSERT INTO email_verification_tokens (
            user_id, token_hash, expires_at, created_at
        ) VALUES (?, ?, ?, ?)
        """,
        (
            user_id,
            token_hash,
            (now + timedelta(hours=24)).isoformat(timespec="microseconds"),
            now_text,
        ),
    )
    database.commit()

    verification_url = url_for(
        "main.verify_email_token", token=token, _external=True
    )
    email_sender = current_app.extensions["email_sender"]
    email_sender.send_verification(email, verification_url)
    if current_app.debug and isinstance(email_sender, ConsoleEmailSender):
        session["debug_verification_url"] = verification_url
    return None


def _verification_cooldown_remaining(user_id: int) -> int:
    """Return seconds until another verification email may be requested."""
    last_token = get_db().execute(
        """
        SELECT created_at FROM email_verification_tokens
        WHERE user_id = ? ORDER BY id DESC LIMIT 1
        """,
        (user_id,),
    ).fetchone()
    if last_token is None:
        return 0
    elapsed = (
        datetime.now(timezone.utc)
        - _parse_utc_timestamp(last_token["created_at"])
    ).total_seconds()
    return max(0, math.ceil(60 - elapsed))


def _parse_utc_timestamp(value: str) -> datetime:
    """Parse an ISO timestamp and normalize it to UTC."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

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
                    if not isinstance(message, Mapping):
                        continue
                    sender = str(message.get("from", "")).strip()
                    if sender:
                        get_db().execute(
                            """
                            UPDATE contacts SET last_inbound_at = ?
                            WHERE whatsapp_number = ? OR whatsapp_number = ?
                            """,
                            (
                                datetime.now(timezone.utc).isoformat(
                                    timespec="seconds"
                                ),
                                sender,
                                sender.lstrip("+"),
                            ),
                        )
                        get_db().commit()

                    message_type = message.get("type")
                    payload = None
                    if message_type == "button":
                        button = message.get("button")
                        payload = (
                            button.get("payload")
                            if isinstance(button, Mapping)
                            else None
                        )
                    elif message_type == "interactive":
                        interactive = message.get("interactive")
                        reply = (
                            interactive.get("button_reply")
                            if isinstance(interactive, Mapping)
                            else None
                        )
                        payload = (
                            reply.get("id") or reply.get("payload")
                            if isinstance(reply, Mapping)
                            else None
                        )
                    if not isinstance(payload, str):
                        continue
                    try:
                        updated = update_alert_status(get_db(), payload)
                    except ValueError:
                        continue
                    if not updated:
                        continue

                    alert_id, status = (
                        int(payload.split(":")[1]),
                        payload.split(":")[2],
                    )
                    number = sender.lstrip("+")
                    try:
                        notifier = create_whatsapp_notifier(current_app.config)
                    except ValueError:
                        notifier = None
                    if number and notifier is not None:
                        try:
                            notifier.send_confirmation(number, alert_id, status)
                        except (
                            RuntimeError,
                            ValueError,
                            UnicodeError,
                            HTTPException,
                            OSError,
                        ) as error:
                            current_app.logger.error(
                                "WhatsApp confirmation delivery failed: %s",
                                error,
                            )
    return jsonify(status="ok")


@bp.post("/twilio/whatsapp/webhook")
def twilio_whatsapp_webhook():
    """Verify Twilio's signature and synchronously reply with TwiML."""
    auth_token = str(current_app.config.get("TWILIO_AUTH_TOKEN") or "").strip()
    supplied_signature = request.headers.get("X-Twilio-Signature", "")
    if not auth_token or not supplied_signature:
        return "", 403

    public_url = str(
        current_app.config.get("TWILIO_WEBHOOK_URL") or request.url
    )
    signature_input = public_url + "".join(
        f"{key}{request.form.get(key, '')}" for key in sorted(request.form.keys())
    )
    expected_signature = b64encode(
        hmac.new(
            auth_token.encode("utf-8"),
            signature_input.encode("utf-8"),
            hashlib.sha1,
        ).digest()
    ).decode("ascii")
    if not hmac.compare_digest(expected_signature, supplied_signature):
        return "", 403

    sender = request.form.get("From", "").strip()
    if sender.lower().startswith("whatsapp:"):
        sender = sender[len("whatsapp:"):]
    sender = sender.lstrip("+")
    body = request.form.get("Body", "").strip().casefold()

    def reply(message: str) -> Response:
        return Response(
            f"<Response><Message>{xml_escape(message)}</Message></Response>",
            status=200,
            content_type="text/xml",
        )

    contact = None
    if re.fullmatch(r"[0-9]{8,15}", sender):
        database = get_db()
        contact = database.execute(
            """
            SELECT id, user_id
            FROM contacts
            WHERE whatsapp_number = ? AND enabled = 1
            ORDER BY id
            LIMIT 1
            """,
            (sender,),
        ).fetchone()

    if contact is None or contact["user_id"] is None:
        return reply("This number is not linked to a SilverShield account.")

    database = get_db()
    inbound_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    database.execute(
        "UPDATE contacts SET last_inbound_at = ? WHERE id = ?",
        (inbound_at, contact["id"]),
    )
    database.commit()

    if body in {"1", "2"}:
        new_status = "blocked" if body == "1" else "confirmed"
        alert = database.execute(
            """
            SELECT a.id
            FROM transactions t
            JOIN alerts a ON a.transaction_id = t.id
            WHERE t.user_id = ?
              AND a.status IN ('pending', 'escalated', 'awaiting_reply')
            ORDER BY a.created_at ASC, a.id ASC
            LIMIT 1
            """,
            (contact["user_id"],),
        ).fetchone()
        if alert is not None:
            alert_id = int(alert["id"])
            try:
                updated = update_alert_status(
                    database, f"alert:{alert_id}:{new_status}"
                )
            except ValueError:
                updated = False
            if updated:
                if new_status == "blocked":
                    return reply(
                        f"Alert #{alert_id} blocked. "
                        "SilverShield will keep watching."
                    )
                return reply(f"Alert #{alert_id} marked as you. Thanks.")
        return reply("No suspicious activity. SilverShield is watching.")

    latest_alert = database.execute(
        """
        SELECT t.amount, t.receiver, t.risk_score, t.risk_reason
        FROM transactions t
        JOIN alerts a ON a.transaction_id = t.id
        WHERE t.user_id = ?
          AND a.status IN ('pending', 'escalated', 'awaiting_reply')
        ORDER BY a.created_at DESC, a.id DESC
        LIMIT 1
        """,
        (contact["user_id"],),
    ).fetchone()
    if latest_alert is None:
        return reply("No suspicious activity. SilverShield is watching.")

    risk_score = float(latest_alert["risk_score"])
    risk_level = (
        "High" if risk_score >= 0.8 else "Elevated" if risk_score >= 0.5 else "Low"
    )
    amount = float(latest_alert["amount"])
    receiver = str(latest_alert["receiver"])
    reason = str(latest_alert["risk_reason"] or "Unusual activity detected")
    return reply(
        f"Latest alert: {amount:.2f} to {receiver}. "
        f"Risk level: {risk_level} ({risk_score:.2f}). {reason}. "
        "Reply 1 to BLOCK or 2 if it was YOU."
    )
