"""Alert delivery, escalation, and Telegram callback handling."""

import json
import logging
import re
import unicodedata
import sqlite3
import time
from abc import ABC, abstractmethod
from base64 import b64encode
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from html import escape
from http.client import HTTPException
from threading import Timer
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .detector import Detection

logger = logging.getLogger(__name__)
_CALLBACK_RE = re.compile(r"alert:(\d+):(blocked|confirmed)\Z")
SANDBOX_AWAITING_REPLY_NOTE = (
    "Sandbox: family can message the sandbox number to see this alert"
)


class AwaitingReplyError(RuntimeError):
    """Signal that the Twilio sandbox is waiting for an inbound family message."""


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


def _clean_setting(value: object) -> str:
    """Remove invisible Unicode format characters and surrounding whitespace."""
    return "".join(
        ch for ch in str(value or "") if unicodedata.category(ch) != "Cf"
    ).strip()


def _template_text(value: object, max_length: int) -> str:
    """Make a bounded WhatsApp template parameter safe for one text field."""
    sanitized = re.sub(r"\s+", " ", str(value)).strip()
    return sanitized[:max_length]


class WhatsAppNotifier(Notifier):
    """Deliver approved template messages through Meta's WhatsApp Cloud API."""

    def __init__(
        self,
        access_token: str,
        phone_number_id: str,
        template_name: str = "monetra_alert",
        template_language: str = "en",
        api_version: str = "v21.0",
        timeout_seconds: float = 10,
    ) -> None:
        if not access_token or not phone_number_id:
            raise ValueError("WhatsApp access token and phone number ID are required")
        if timeout_seconds <= 0:
            raise ValueError("WhatsApp timeout must be positive")
        self.access_token = _clean_setting(access_token)
        self.phone_number_id = _clean_setting(phone_number_id)
        self.template_name = _clean_setting(template_name)
        self.template_language = _clean_setting(template_language)
        self.api_version = _clean_setting(api_version)
        self.timeout_seconds = timeout_seconds

    def send_alert(
        self,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
        contact: Mapping[str, object] | None,
    ) -> None:
        number = str(contact.get("whatsapp_number", "")) if contact else ""
        if not re.fullmatch(r"[0-9]{8,15}", number):
            raise RuntimeError("A valid WhatsApp contact number is required")

        last_inbound_at = contact.get("last_inbound_at") if contact else None
        if last_inbound_at and self._received_within_24_hours(last_inbound_at):
            self._send_interactive(number, alert_id, transaction, detection)
        else:
            self._send_template(number, alert_id, transaction, detection)

    @staticmethod
    def _received_within_24_hours(value: object) -> bool:
        if not isinstance(value, str) or not value:
            return False
        try:
            inbound = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if inbound.tzinfo is None:
                inbound = inbound.replace(tzinfo=timezone.utc)
            return 0 <= (datetime.now(timezone.utc) - inbound.astimezone(timezone.utc)).total_seconds() <= 86400
        except (TypeError, ValueError):
            return False

    def _send_template(
        self,
        number: str,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
    ) -> None:
        parameters = [
            _template_text(transaction["direction"], 32),
            _template_text(transaction["amount"], 32),
            _template_text(transaction["receiver"], 120),
            f"{detection.risk_score:.2f}",
            _template_text(detection.reason, 240),
        ]
        payload = {
            "messaging_product": "whatsapp",
            "to": number,
            "type": "template",
            "template": {
                "name": self.template_name,
                "language": {"code": self.template_language},
                "components": [
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": value}
                            for value in parameters
                        ],
                    },
                    {
                        "type": "button",
                        "sub_type": "quick_reply",
                        "index": "0",
                        "parameters": [
                            {
                                "type": "payload",
                                "payload": f"alert:{alert_id}:blocked",
                            }
                        ],
                    },
                    {
                        "type": "button",
                        "sub_type": "quick_reply",
                        "index": "1",
                        "parameters": [
                            {
                                "type": "payload",
                                "payload": f"alert:{alert_id}:confirmed",
                            }
                        ],
                    },
                ],
            },
        }
        self._post_message(payload)

    def _send_interactive(
        self,
        number: str,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
    ) -> None:
        body = (
            f"Monetra alert: {_template_text(transaction['direction'], 32)} "
            f"{_template_text(transaction['amount'], 32)} to "
            f"{_template_text(transaction['receiver'], 120)}. "
            f"Risk: {detection.risk_score:.2f}. {_template_text(detection.reason, 240)}"
        )
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": number,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body},
                "action": {
                    "buttons": [
                        {
                            "type": "reply",
                            "reply": {
                                "id": f"alert:{alert_id}:blocked",
                                "title": "Block",
                            },
                        },
                        {
                            "type": "reply",
                            "reply": {
                                "id": f"alert:{alert_id}:confirmed",
                                "title": "It's me",
                            },
                        },
                    ]
                },
            },
        }
        self._post_message(payload)

    def send_confirmation(self, number: str, alert_id: int, status: str) -> None:
        """Send a short confirmation after a WhatsApp button reply."""
        if not re.fullmatch(r"[0-9]{8,15}", number):
            raise RuntimeError("A valid WhatsApp contact number is required")
        response = "blocked" if status == "blocked" else "confirmed as safe"
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": number,
            "type": "text",
            "text": {"body": f"Thanks. Monetra alert #{alert_id} was {response}."},
        }
        self._post_message(payload)

    def _post_message(self, payload: Mapping[str, object]) -> None:
        try:
            request = Request(
                (
                    "https://graph.facebook.com/"
                    f"{self.api_version}/{self.phone_number_id}/messages"
                ),
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self.access_token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urlopen(request, timeout=self.timeout_seconds) as response:
                result = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            try:
                detail = json.loads(error.read().decode("utf-8"))
                message = detail.get("error", {}).get("message")
            except (ValueError, UnicodeError, HTTPException, OSError, AttributeError):
                message = None
            reason = str(message or error.reason or "Meta API rejected the message")
            raise RuntimeError(reason) from error
        except (ValueError, UnicodeError, HTTPException, OSError) as error:
            raise RuntimeError(
                f"WhatsApp alert delivery failed: {error}"
            ) from error
        messages = result.get("messages") if isinstance(result, dict) else None
        if not isinstance(messages, list) or not messages:
            raise RuntimeError("WhatsApp did not accept the alert message")


class TwilioWhatsAppNotifier(Notifier):
    """Send WhatsApp text messages through Twilio's sandbox/API."""

    endpoint = "https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"

    def __init__(
        self,
        account_sid: str,
        auth_token: str,
        from_number: str = "whatsapp:+14155238886",
        content_sid: str = "",
        timeout_seconds: float = 10,
    ) -> None:
        if not account_sid.strip() or not auth_token.strip() or not from_number.strip():
            raise ValueError("Twilio account SID, auth token, and WhatsApp sender are required")
        if timeout_seconds <= 0:
            raise ValueError("Twilio timeout must be positive")
        self.account_sid = _clean_setting(account_sid)
        self.auth_token = _clean_setting(auth_token)
        self.from_number = _clean_setting(from_number)
        self.content_sid = _clean_setting(content_sid)
        self.timeout_seconds = timeout_seconds

    def send_alert(
        self,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
        contact: Mapping[str, object] | None,
    ) -> None:
        digits = str(contact.get("whatsapp_number", "")) if contact else ""
        if not re.fullmatch(r"[0-9]{8,15}", digits):
            raise RuntimeError("A valid WhatsApp contact number is required")
        if not self.content_sid:
            raise AwaitingReplyError(SANDBOX_AWAITING_REPLY_NOTE)
        summary = (
            f"SilverShield alert #{alert_id}: "
            f"{_template_text(transaction['direction'], 24)} "
            f"{_template_text(transaction['amount'], 24)} to "
            f"{_template_text(transaction['receiver'], 80)}. "
            f"Risk {detection.risk_score:.2f}. "
            f"{_template_text(detection.reason, 120)}."
        )
        self._post_message(
            {
                "From": self.from_number,
                "To": f"whatsapp:+{digits}",
                "ContentSid": self.content_sid,
                "ContentVariables": json.dumps(
                    {
                        "1": _template_text(summary, 300),
                        "2": "Reply 1 to block, 2 if it was you",
                    }
                ),
            }
        )

    def send_confirmation(self, number: str, alert_id: int, status: str) -> None:
        """TwiML has already replied synchronously to the inbound message."""
        return None

    def _post_message(self, fields: Mapping[str, str]) -> None:
        data = urlencode(fields).encode("utf-8")
        credentials = b64encode(
            f"{self.account_sid}:{self.auth_token}".encode("utf-8")
        ).decode("ascii")
        request = Request(
            self.endpoint.format(account_sid=self.account_sid),
            data=data,
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                result = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            try:
                result = json.loads(error.read().decode("utf-8"))
                message = result.get("message") if isinstance(result, dict) else None
            except (ValueError, UnicodeError, OSError, HTTPException):
                message = None
            raise RuntimeError(
                str(message or f"Twilio WhatsApp delivery failed with HTTP {error.code}")
            ) from error
        except (ValueError, UnicodeError, HTTPException, OSError, URLError) as error:
            raise RuntimeError(f"Twilio WhatsApp delivery failed: {error}") from error

        if not isinstance(result, dict) or not result.get("sid"):
            message = result.get("message") if isinstance(result, dict) else None
            raise RuntimeError(
                str(message or "Twilio did not accept the WhatsApp message")
            )


class RoutingNotifier(Notifier):
    """Choose the best configured channel for each contact."""

    def __init__(
        self,
        whatsapp_notifier: Notifier | None = None,
        telegram_notifier: Notifier | None = None,
    ) -> None:
        self.whatsapp_notifier = whatsapp_notifier
        self.telegram_notifier = telegram_notifier

    def send_alert(
        self,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
        contact: Mapping[str, object] | None,
    ) -> None:
        notifier: Notifier = ConsoleNotifier()
        if contact:
            if self.whatsapp_notifier and contact.get("whatsapp_number"):
                notifier = self.whatsapp_notifier
            elif self.telegram_notifier and contact.get("telegram_chat_id"):
                notifier = self.telegram_notifier
        notifier.send_alert(alert_id, transaction, detection, contact)


class VoiceProvider(ABC):
    """Interface for voice-call escalation providers."""

    @abstractmethod
    def escalate(self, message: str, contact: Mapping[str, object] | None) -> None:
        """Deliver a short spoken escalation message."""


class LogVoiceProvider(VoiceProvider):
    """Log the message that a configured voice provider would speak."""

    def escalate(self, message: str, contact: Mapping[str, object] | None) -> None:
        recipient = str(contact["name"]) if contact else "configured contact"
        logger.warning("Voice escalation for %s: %s", recipient, message)


class TwilioVoiceProvider(VoiceProvider):
    """Place a call through the Twilio Calls API."""

    def __init__(
        self,
        account_sid: str,
        auth_token: str,
        from_number: str,
        to_number: str,
        timeout_seconds: float = 10,
    ) -> None:
        values = (account_sid, auth_token, from_number, to_number)
        if not all(value.strip() for value in values):
            raise ValueError("All TWILIO_* voice settings are required")
        if timeout_seconds <= 0:
            raise ValueError("Twilio timeout must be positive")
        self.account_sid = account_sid
        self.auth_token = auth_token
        self.from_number = from_number
        self.to_number = to_number
        self.timeout_seconds = timeout_seconds

    def escalate(self, message: str, contact: Mapping[str, object] | None) -> None:
        spoken_message = escape(message[:300])
        destination = (
            str(contact["phone_number"])
            if contact and contact.get("phone_number")
            else self.to_number
        )
        twiml = f"<Response><Say>{spoken_message}</Say></Response>"
        payload = urlencode(
            {
                "To": destination,
                "From": self.from_number,
                "Twiml": twiml,
            }
        ).encode("utf-8")
        credentials = b64encode(
            f"{self.account_sid}:{self.auth_token}".encode("utf-8")
        ).decode("ascii")
        request = Request(
            (
                "https://api.twilio.com/2010-04-01/Accounts/"
                f"{self.account_sid}/Calls.json"
            ),
            data=payload,
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (URLError, TimeoutError, json.JSONDecodeError) as error:
            raise RuntimeError("Twilio voice call failed") from error
        if not isinstance(result, dict) or not result.get("sid"):
            raise RuntimeError("Twilio rejected the voice call")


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
        WHERE id = ? AND status IN ('pending', 'escalated', 'awaiting_reply')
        """,
        (status, alert_id),
    )
    if cursor.rowcount:
        database.commit()
        return True
    return False


def create_whatsapp_notifier(
    config: Mapping[str, object],
) -> WhatsAppNotifier | TwilioWhatsAppNotifier | None:
    """Create the configured WhatsApp provider when all its credentials exist."""
    provider = _clean_setting(config.get("WHATSAPP_PROVIDER", "meta")).lower()
    if provider == "meta":
        access_token = _clean_setting(config.get("WHATSAPP_ACCESS_TOKEN"))
        phone_number_id = _clean_setting(config.get("WHATSAPP_PHONE_NUMBER_ID"))
        if not access_token or not phone_number_id:
            return None
        return WhatsAppNotifier(
            access_token=access_token,
            phone_number_id=phone_number_id,
            template_name=_clean_setting(
                config.get("WHATSAPP_TEMPLATE_NAME", "monetra_alert")
            ),
            template_language=_clean_setting(
                config.get("WHATSAPP_TEMPLATE_LANGUAGE", "en")
            ),
            api_version=_clean_setting(config.get("WHATSAPP_API_VERSION", "v21.0")),
        )
    if provider == "twilio":
        account_sid = _clean_setting(config.get("TWILIO_ACCOUNT_SID"))
        auth_token = _clean_setting(config.get("TWILIO_AUTH_TOKEN"))
        from_number = _clean_setting(
            config.get("TWILIO_WHATSAPP_FROM", "whatsapp:+14155238886")
        )
        content_sid = _clean_setting(config.get("TWILIO_CONTENT_SID"))
        if not account_sid or not auth_token or not from_number:
            return None
        return TwilioWhatsAppNotifier(
            account_sid,
            auth_token,
            from_number,
            content_sid=content_sid,
        )
    raise ValueError("WHATSAPP_PROVIDER must be 'meta' or 'twilio'")


def create_alert_dispatcher(config: Mapping[str, object]) -> "AlertDispatcher":
    """Build a dispatcher with per-contact WhatsApp, Telegram, or console routing."""
    telegram_token = str(config.get("TELEGRAM_BOT_TOKEN") or "")
    telegram_notifier = (
        TelegramNotifier(telegram_token) if telegram_token else None
    )
    whatsapp_notifier = create_whatsapp_notifier(config)
    voice_provider_name = str(config.get("VOICE_PROVIDER", "log")).lower()
    if voice_provider_name == "log":
        voice_provider = LogVoiceProvider()
    elif voice_provider_name == "twilio":
        voice_provider = TwilioVoiceProvider(
            str(config.get("TWILIO_ACCOUNT_SID", "")),
            str(config.get("TWILIO_AUTH_TOKEN", "")),
            str(config.get("TWILIO_FROM_NUMBER", "")),
            str(config.get("TWILIO_TO_NUMBER", "")),
        )
    else:
        raise ValueError("VOICE_PROVIDER must be 'log' or 'twilio'")
    return AlertDispatcher(
        str(config["DATABASE"]),
        notifier=RoutingNotifier(whatsapp_notifier, telegram_notifier),
        response_timeout_seconds=float(
            config.get("ALERT_RESPONSE_TIMEOUT_SECONDS", 20)
        ),
        voice_provider=voice_provider,
    )


class AlertDispatcher:
    """Persist alerts, notify the primary contact, and escalate if unanswered."""

    def __init__(
        self,
        database_path: str,
        notifier: Notifier | None = None,
        response_timeout_seconds: float = 20,
        voice_provider: VoiceProvider | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if response_timeout_seconds < 0:
            raise ValueError("response_timeout_seconds cannot be negative")
        self.database_path = database_path
        self.notifier = notifier or ConsoleNotifier()
        self.response_timeout_seconds = response_timeout_seconds
        self.voice_provider = voice_provider or LogVoiceProvider()
        self.clock = clock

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
            """
            SELECT * FROM contacts
            WHERE enabled = 1
              AND user_id IS (
                  SELECT user_id FROM transactions WHERE id = ?
              )
            ORDER BY priority, id
            """,
            (transaction_id,),
        )
        contact_columns = [column[0] for column in contact_cursor.description]
        contacts = [
            dict(zip(contact_columns, row)) for row in contact_cursor.fetchall()
        ]
        database.commit()

        primary = contacts[0] if contacts else None
        self._send(alert_id, transaction, detection, primary)
        deadline = self.clock() + self.response_timeout_seconds
        self._schedule_escalation(
            self.response_timeout_seconds,
            alert_id,
            transaction,
            detection,
            contacts[1:],
            deadline,
        )
        return alert_id

    def _schedule_escalation(
        self,
        delay: float,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
        remaining_contacts: list[dict[str, object]],
        deadline: float,
    ) -> None:
        timer = Timer(
            delay,
            self._escalate,
            args=(alert_id, transaction, detection, remaining_contacts, deadline),
        )
        timer.daemon = True
        timer.start()

    def _send(
        self,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
        contact: Mapping[str, object] | None,
    ) -> None:
        try:
            self.notifier.send_alert(alert_id, transaction, detection, contact)
        except AwaitingReplyError as waiting:
            with closing(sqlite3.connect(self.database_path)) as database:
                database.execute(
                    """
                    UPDATE alerts
                    SET status = 'awaiting_reply', delivery_note = ?,
                        delivery_error = NULL
                    WHERE id = ?
                    """,
                    (str(waiting), alert_id),
                )
                database.commit()
        except RuntimeError as error:
            logger.exception("Alert delivery failed; using console fallback")
            with closing(sqlite3.connect(self.database_path)) as database:
                database.execute(
                    "UPDATE alerts SET delivery_error = ? WHERE id = ?",
                    (str(error), alert_id),
                )
                database.commit()
            ConsoleNotifier().send_alert(alert_id, transaction, detection, contact)
        else:
            with closing(sqlite3.connect(self.database_path)) as database:
                database.execute(
                    """
                    UPDATE alerts
                    SET delivery_error = NULL, delivery_note = NULL
                    WHERE id = ?
                    """,
                    (alert_id,),
                )
                database.commit()

    def _escalate(
        self,
        alert_id: int,
        transaction: Mapping[str, object],
        detection: Detection,
        remaining_contacts: list[dict[str, object]],
        deadline: float,
    ) -> None:
        remaining = deadline - self.clock()
        if remaining > 0:
            self._schedule_escalation(
                remaining,
                alert_id,
                transaction,
                detection,
                remaining_contacts,
                deadline,
            )
            return

        with closing(sqlite3.connect(self.database_path)) as database:
            cursor = database.execute(
                """
                UPDATE alerts SET status = 'escalated'
                WHERE id = ? AND status IN ('pending', 'escalated')
                """,
                (alert_id,),
            )
            if cursor.rowcount == 0:
                return
            database.commit()

        contact = remaining_contacts[0] if remaining_contacts else None
        if contact is None:
            logger.warning(
                "Alert %s timed out without another configured contact", alert_id
            )
        else:
            self._send(alert_id, transaction, detection, contact)
            next_contacts = remaining_contacts[1:]
            if next_contacts:
                self._schedule_escalation(
                    self.response_timeout_seconds,
                    alert_id,
                    transaction,
                    detection,
                    next_contacts,
                    self.clock() + self.response_timeout_seconds,
                )
                return
        try:
            self.voice_provider.escalate(
                f"Unanswered Monetra alert {alert_id}: {detection.reason}",
                contact,
            )
        except RuntimeError:
            logger.exception("Voice escalation failed")
