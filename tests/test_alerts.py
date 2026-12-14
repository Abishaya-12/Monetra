"""Tests for alert delivery and Telegram response handling."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from app import create_app
from app.alerts import (
    AlertDispatcher,
    LogVoiceProvider,
    Notifier,
    TelegramNotifier,
    TwilioVoiceProvider,
    update_alert_status,
)
from app.detector import Detection


class _RecordingNotifier(Notifier):
    def __init__(self):
        self.deliveries = []

    def send_alert(self, alert_id, transaction, detection, contact):
        self.deliveries.append((alert_id, contact["name"] if contact else None))


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = str(Path(self.temp_dir.name) / "alerts.sqlite")
        app = create_app({"TESTING": True, "DATABASE": self.database_path})
        self.app = app

    def _create_transaction_and_contacts(self):
        with closing(sqlite3.connect(self.database_path)) as database:
            cursor = database.execute(
                """
                INSERT INTO transactions
                    (timestamp, amount, direction, receiver, account_last4)
                VALUES ('2026-01-01T10:00:00+00:00', 100, 'debit', 'Shop', '1234')
                """
            )
            transaction_id = cursor.lastrowid
            database.executemany(
                """
                INSERT INTO contacts (name, telegram_chat_id, priority)
                VALUES (?, ?, ?)
                """,
                (("Primary", "111", 1), ("Backup", "222", 2)),
            )
            database.commit()
        return transaction_id

    def test_telegram_callbacks_update_pending_alerts(self):
        transaction_id = self._create_transaction_and_contacts()
        with closing(sqlite3.connect(self.database_path)) as database:
            cursor = database.execute(
                "INSERT INTO alerts (transaction_id, created_at) VALUES (?, ?)",
                (transaction_id, "2026-01-01T10:00:00+00:00"),
            )
            alert_id = cursor.lastrowid
            database.commit()

        client = self.app.test_client()
        response = client.post(
            "/telegram/webhook",
            json={"callback_query": {"data": f"alert:{alert_id}:blocked"}},
            headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"},
        )
        self.assertEqual(response.status_code, 503)

        self.app.config["TELEGRAM_WEBHOOK_SECRET"] = "test-secret"
        response = client.post(
            "/telegram/webhook",
            json={"callback_query": {"data": f"alert:{alert_id}:blocked"}},
            headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"},
        )
        self.assertEqual(response.status_code, 200)
        with closing(sqlite3.connect(self.database_path)) as database:
            status = database.execute(
                "SELECT status FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()[0]
        self.assertEqual(status, "blocked")

    def test_dispatch_escalates_to_second_contact_and_logs_voice_message(self):
        transaction_id = self._create_transaction_and_contacts()
        notifier = _RecordingNotifier()
        voice = Mock()
        dispatcher = AlertDispatcher(
            self.database_path,
            notifier=notifier,
            response_timeout_seconds=0,
            voice_provider=voice,
        )
        transaction = {
            "amount": 100,
            "direction": "debit",
            "receiver": "Shop",
        }
        detection = Detection(0.9, "Unusual transaction pattern", True)

        class ImmediateTimer:
            def __init__(self, _interval, function, args):
                self.function = function
                self.args = args
                self.daemon = False

            def start(self):
                self.function(*self.args)

        with closing(sqlite3.connect(self.database_path)) as database:
            with patch("app.alerts.Timer", ImmediateTimer):
                alert_id = dispatcher.dispatch(
                    database, transaction_id, transaction, detection
                )

        self.assertEqual(
            notifier.deliveries,
            [(alert_id, "Primary"), (alert_id, "Backup")],
        )
        voice.escalate.assert_called_once()
        with closing(sqlite3.connect(self.database_path)) as database:
            status = database.execute(
                "SELECT status FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()[0]
        self.assertEqual(status, "escalated")

    def test_alert_escalates_at_twenty_seconds_using_a_mock_clock(self):
        transaction_id = self._create_transaction_and_contacts()
        clock = Mock()
        clock.return_value = 100.0
        voice = Mock()
        timers = []

        class FakeTimer:
            def __init__(self, _interval, function, args):
                self.function = function
                self.args = args
                self.daemon = False

            def start(self):
                timers.append(self)

            def fire(self):
                self.function(*self.args)

        dispatcher = AlertDispatcher(
            self.database_path,
            notifier=_RecordingNotifier(),
            response_timeout_seconds=20,
            voice_provider=voice,
            clock=clock,
        )
        with closing(sqlite3.connect(self.database_path)) as database:
            with patch("app.alerts.Timer", FakeTimer):
                alert_id = dispatcher.dispatch(
                    database,
                    transaction_id,
                    {"amount": 100, "direction": "debit", "receiver": "Shop"},
                    Detection(0.9, "Unusual transaction pattern", True),
                )
                clock.return_value = 119.0
                timers[0].fire()
                status = database.execute(
                    "SELECT status FROM alerts WHERE id = ?", (alert_id,)
                ).fetchone()[0]
                self.assertEqual(status, "pending")
                clock.return_value = 120.0
                timers[1].fire()

        with closing(sqlite3.connect(self.database_path)) as database:
            status = database.execute(
                "SELECT status FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()[0]
        self.assertEqual(status, "escalated")
        voice.escalate.assert_called_once()

    def test_voice_provider_configuration_defaults_to_log_and_accepts_twilio(self):
        self.assertIsInstance(
            create_app(
                {
                    "TESTING": True,
                    "DATABASE": self.database_path,
                    "VOICE_PROVIDER": "log",
                }
            ).extensions["replay_manager"].alert_dispatcher.voice_provider,
            LogVoiceProvider,
        )
        provider = TwilioVoiceProvider("AC123", "secret", "+10000000000", "+10000000001")
        with patch("app.alerts.urlopen") as urlopen_mock:
            class FakeResponse:
                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return None

                def read(self):
                    return b'{"sid": "CA123"}'

            urlopen_mock.return_value = FakeResponse()
            provider.escalate("Unanswered alert", None)
        self.assertEqual(urlopen_mock.call_count, 1)

    def test_telegram_message_includes_callback_buttons(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return b'{"ok": true}'

        detection = Detection(0.9, "Large transfer to a new receiver", True)
        with patch("app.alerts.urlopen", return_value=FakeResponse()) as urlopen_mock:
            TelegramNotifier("token").send_alert(
                7,
                {"amount": 30000, "direction": "debit", "receiver": "New"},
                detection,
                {"telegram_chat_id": "123"},
            )
        payload = urlopen_mock.call_args.args[0].data
        buttons = json.loads(payload)["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([button["text"] for button in buttons], ["Block", "It's me"])
        self.assertEqual(
            [button["callback_data"] for button in buttons],
            ["alert:7:blocked", "alert:7:confirmed"],
        )

    def test_invalid_callback_payload_is_rejected(self):
        with closing(sqlite3.connect(":memory:")) as database:
            with self.assertRaises(ValueError):
                update_alert_status(database, "alert:1:ignore")


if __name__ == "__main__":
    unittest.main()
