"""Alert delivery, escalation, and Telegram callback handling."""

import json
import logging
import re
import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from threading import Timer
from urllib.error import URLError
from urllib.request import Request, urlopen

from .detector import Detection

logger = logging.getLogger(__name__)
_CALLBACK_RE = re.compile(r"alert:(\d+):(blocked|confirmed)\Z")


class Notifier(ABC):
    """Interface shared by alert delivery providers."""

    @abstractmethod
    def send_alert(
        self,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
        contact: Mapping[str, object] | None,
    ) -> None:
        """Deliver an alert with response actions to a contact."""


class ConsoleNotifier(Notifier):
    """Print alerts to the console when no messaging provider is available."""

    def send_alert(
        self,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
        contact: Mapping[str, object] | None,
    ) -> None:
        name = str(contact["name"]) if contact else "primary contact"
        print(
            f"Alert {alert_id} for {name}: {transaction['direction']} "
            f"{transaction['amount']} to {transaction['receiver']}; "
            f"risk {detection.risk_score:.2f}. {detection.reason}."
        )


class TelegramNotifier(Notifier):
    """Deliver Telegram messages with inline Block and It's me buttons."""

    def __init__(self, bot_token: str, timeout_seconds: float = 10) -> None:
        if not bot_token:
            raise ValueError("A Telegram bot token is required")
        self.bot_token = bot_token
        self.timeout_seconds = timeout_seconds

    def send_alert(
        self,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
        contact: Mapping[str, object] | None,
    ) -> None:
        if contact is None or not contact.get("telegram_chat_id"):
            raise RuntimeError("A Telegram contact with a chat ID is required")

        payload = {
            "chat_id": str(contact["telegram_chat_id"]),
            "text": (
                f"Monetra alert: {transaction['direction']} "
                f"{transaction['amount']} to {transaction['receiver']}.\n"
                f"Risk: {detection.risk_score:.2f}. {detection.reason}"
            ),
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {
                            "text": "Block",
                            "callback_data": f"alert:{alert_id}:blocked",
                        },
                        {
                            "text": "It's me",
                            "callback_data": f"alert:{alert_id}:confirmed",
                        },
                    ]
                ]
            },
        }
        request = Request(
            f"https://api.telegram.org/bot{self.bot_token}/sendMessage",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (URLError, TimeoutError, json.JSONDecodeError) as error:
            raise RuntimeError("Telegram alert delivery failed") from error
        if not isinstance(result, dict) or not result.get("ok"):
            raise RuntimeError("Telegram rejected the alert message")


class WhatsAppNotifier(Notifier):
    """Reserved interface for a future Meta Cloud API implementation."""

    def send_alert(
        self,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
        contact: Mapping[str, object] | None,
    ) -> None:
        raise NotImplementedError("WhatsApp delivery is not implemented yet")


class VoiceEscalation:
    """Log the text that a future text-to-speech provider should speak."""

    def escalate(self, message: str, contact: Mapping[str, object] | None) -> None:
        recipient = str(contact["name"]) if contact else "configured contact"
        logger.warning("Voice escalation for %s: %s", recipient, message)


def parse_callback_data(callback_data: str) -> tuple[int, str]:
    """Validate a Telegram button payload and return its alert and new status."""
    match = _CALLBACK_RE.fullmatch(callback_data)
    if match is None:
        raise ValueError("Invalid alert callback data")
    return int(match.group(1)), match.group(2)


def update_alert_status(database: sqlite3.Connection, callback_data: str) -> bool:
    """Apply a Block or It's me response to a pending/escalated alert."""
    alert_id, status = parse_callback_data(callback_data)
    cursor = database.execute(
        """
        UPDATE alerts SET status = ?
        WHERE id = ? AND status IN ('pending', 'escalated')
        """,
        (status, alert_id),
    )
    if cursor.rowcount:
        database.commit()
        return True
    return False


def create_alert_dispatcher(config: Mapping[str, object]) -> "AlertDispatcher":
    """Build a dispatcher from Flask-style config, defaulting to console."""
    token = config.get("TELEGRAM_BOT_TOKEN")
    notifier = TelegramNotifier(str(token)) if token else ConsoleNotifier()
    return AlertDispatcher(
        str(config["DATABASE"]),
        notifier=notifier,
        response_timeout_seconds=float(
            config.get("ALERT_RESPONSE_TIMEOUT_SECONDS", 20)
        ),
    )


class AlertDispatcher:
    """Persist alerts, notify the primary contact, and escalate if unanswered."""

    def __init__(
        self,
        database_path: str,
        notifier: Notifier | None = None,
        response_timeout_seconds: float = 20,
        voice_escalation: VoiceEscalation | None = None,
    ) -> None:
        if response_timeout_seconds < 0:
            raise ValueError("response_timeout_seconds cannot be negative")
        self.database_path = database_path
        self.notifier = notifier or ConsoleNotifier()
        self.response_timeout_seconds = response_timeout_seconds
        self.voice_escalation = voice_escalation or VoiceEscalation()

    def dispatch(
        self,
        database: sqlite3.Connection,
        transaction_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
    ) -> int:
        """Create and send an alert; return its database ID."""
        cursor = database.execute(
            "INSERT INTO alerts (transaction_id, created_at) VALUES (?, ?)",
            (transaction_id, datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
        alert_id = int(cursor.lastrowid)
        contact_cursor = database.execute(
            "SELECT * FROM contacts WHERE enabled = 1 ORDER BY priority, id"
        )
        contact_columns = [column[0] for column in contact_cursor.description]
        contacts = [
            dict(zip(contact_columns, row)) for row in contact_cursor.fetchall()
        ]
        database.commit()

        primary = contacts[0] if contacts else None
        self._send(alert_id, transaction, detection, primary)
        timer = Timer(
            self.response_timeout_seconds,
            self._escalate,
            args=(alert_id, transaction, detection, contacts[1:2]),
        )
        timer.daemon = True
        timer.start()
        return alert_id

    def _send(
        self,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
        contact: Mapping[str, object] | None,
    ) -> None:
        try:
            self.notifier.send_alert(alert_id, transaction, detection, contact)
        except RuntimeError:
            logger.exception("Alert delivery failed; using console fallback")
            ConsoleNotifier().send_alert(alert_id, transaction, detection, contact)

    def _escalate(
        self,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
        second_contacts: list[dict[str, object]],
    ) -> None:
        with closing(sqlite3.connect(self.database_path)) as database:
            cursor = database.execute(
                """
                UPDATE alerts SET status = 'escalated'
                WHERE id = ? AND status = 'pending'
                """,
                (alert_id,),
            )
            if cursor.rowcount == 0:
                return
            database.commit()

        second_contact = second_contacts[0] if second_contacts else None
        if second_contact is None:
            logger.warning(
                "Alert %s timed out without a configured second contact", alert_id
            )
        else:
            self._send(alert_id, transaction, detection, second_contact)
        self.voice_escalation.escalate(
            f"Unanswered Monetra alert {alert_id}: {detection.reason}",
            second_contact,
        )
