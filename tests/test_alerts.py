"""Tests for alert delivery and Telegram response handling."""

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import Mock, patch

from app import create_app
from app.alerts import (
    AlertDispatcher,
    LogVoiceProvider,
    Notifier,
    TelegramNotifier,
    TwilioVoiceProvider,
    WhatsAppNotifier,
    create_alert_dispatcher,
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

    def test_dispatch_escalates_through_all_contacts_in_order(self):
        transaction_id = self._create_transaction_and_contacts()
        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute(
                """
                INSERT INTO contacts (name, telegram_chat_id, priority)
                VALUES ('Final', '333', 3)
                """
            )
            database.commit()

        notifier = _RecordingNotifier()
        voice = Mock()
        dispatcher = AlertDispatcher(
            self.database_path,
            notifier=notifier,
            response_timeout_seconds=0,
            voice_provider=voice,
        )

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
                    database,
                    transaction_id,
                    {"amount": 100, "direction": "debit", "receiver": "Shop"},
                    Detection(0.9, "Unusual transaction pattern", True),
                )

        self.assertEqual(
            notifier.deliveries,
            [
                (alert_id, "Primary"),
                (alert_id, "Backup"),
                (alert_id, "Final"),
            ],
        )
        voice.escalate.assert_called_once()
        self.assertEqual(voice.escalate.call_args.args[1]["name"], "Final")

    def test_alert_dispatch_only_uses_contacts_owned_by_transaction_user(self):
        with closing(sqlite3.connect(self.database_path)) as database:
            first_user = database.execute(
                """
                INSERT INTO users (email, password_hash, created_at)
                VALUES ('first@example.com', 'unused-hash', '2026-01-01T00:00:00+00:00')
                """
            )
            second_user = database.execute(
                """
                INSERT INTO users (email, password_hash, created_at)
                VALUES ('second@example.com', 'unused-hash', '2026-01-01T00:00:00+00:00')
                """
            )
            transaction = database.execute(
                """
                INSERT INTO transactions (
                    user_id, timestamp, amount, direction, receiver, account_last4
                ) VALUES (?, '2026-01-01T10:00:00+00:00', 50, 'debit', 'Shop', '1234')
                """,
                (int(first_user.lastrowid),),
            )
            database.executemany(
                """
                INSERT INTO contacts (user_id, name, telegram_chat_id)
                VALUES (?, ?, ?)
                """,
                (
                    (int(first_user.lastrowid), "Owner", "111"),
                    (int(second_user.lastrowid), "Other user", "222"),
                ),
            )
            database.commit()

        notifier = _RecordingNotifier()
        dispatcher = AlertDispatcher(
            self.database_path,
            notifier=notifier,
            response_timeout_seconds=0,
        )

        class NoopTimer:
            def __init__(self, _interval, _function, args):
                self.daemon = False

            def start(self):
                return None

        with closing(sqlite3.connect(self.database_path)) as database:
            with patch("app.alerts.Timer", NoopTimer):
                dispatcher.dispatch(
                    database,
                    int(transaction.lastrowid),
                    {"amount": 50, "direction": "debit", "receiver": "Shop"},
                    Detection(0.9, "Unusual transaction pattern", True),
                )

        self.assertEqual(notifier.deliveries[0][1], "Owner")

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

    def test_whatsapp_message_uses_template_and_sanitized_parameters(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return b'{"messages": [{"id": "wamid.test"}]}'

        notifier = WhatsAppNotifier(
            "secret-token",
            "123456789",
            template_name="monetra_alert",
            template_language="en",
            api_version="v21.0",
        )
        with patch("app.alerts.urlopen", return_value=FakeResponse()) as urlopen_mock:
            notifier.send_alert(
                17,
                {
                    "direction": "debit",
                    "amount": 1250,
                    "receiver": "New\t  receiver\nname",
                },
                Detection(0.87, "Risk    reason\nwith\ttabs" + "x" * 300, True),
                {"whatsapp_number": "919876543210"},
            )

        request = urlopen_mock.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://graph.facebook.com/v21.0/123456789/messages",
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-token")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        payload = json.loads(request.data)
        self.assertEqual(payload["messaging_product"], "whatsapp")
        self.assertEqual(payload["to"], "919876543210")
        self.assertEqual(payload["type"], "template")
        template = payload["template"]
        self.assertEqual(template["name"], "monetra_alert")
        self.assertEqual(template["language"], {"code": "en"})
        components = template["components"]
        body_parameters = components[0]["parameters"]
        values = [parameter["text"] for parameter in body_parameters]
        self.assertEqual(values[:4], ["debit", "1250", "New receiver name", "0.87"])
        self.assertEqual(len(values[4]), 240)
        self.assertTrue(
            all(
                not any(character in value for character in "\r\n\t")
                and "    " not in value
                for value in values
            )
        )
        self.assertEqual(
            [component["parameters"][0]["payload"] for component in components[1:]],
            ["alert:17:blocked", "alert:17:confirmed"],
        )
        self.assertEqual(
            [component["index"] for component in components[1:]], ["0", "1"]
        )

    def test_whatsapp_notifier_rejects_missing_contact_http_errors_and_bad_responses(self):
        notifier = WhatsAppNotifier("secret-token", "123456789")
        transaction = {"direction": "debit", "amount": 50, "receiver": "Shop"}
        detection = Detection(0.8, "Unusual pattern", True)
        with patch("app.alerts.urlopen") as urlopen_mock:
            with self.assertRaises(RuntimeError):
                notifier.send_alert(1, transaction, detection, None)
            urlopen_mock.assert_not_called()

        http_error = HTTPError(
            "https://graph.facebook.com/", 400, "Bad Request", {}, io.BytesIO(b"")
        )
        for response, error in (
            (None, http_error),
            (b'{"messages": []}', None),
            (b'{"error": "rejected"}', None),
        ):
            with self.subTest(response=response, http_error=error is not None):
                if error is not None:
                    patcher = patch("app.alerts.urlopen", side_effect=error)
                else:
                    class EmptyResponse:
                        def __enter__(self):
                            return self

                        def __exit__(self, *_args):
                            return None

                        def read(self):
                            return response

                    patcher = patch(
                        "app.alerts.urlopen", return_value=EmptyResponse()
                    )
                with patcher:
                    with self.assertRaises(RuntimeError):
                        notifier.send_alert(
                            1,
                            transaction,
                            detection,
                            {"whatsapp_number": "919876543210"},
                        )

    def test_alert_dispatcher_routes_to_whatsapp_telegram_or_console(self):
        transaction = {"direction": "debit", "amount": 50, "receiver": "Shop"}
        detection = Detection(0.8, "Unusual pattern", True)
        with (
            patch("app.alerts.create_whatsapp_notifier") as whatsapp_factory,
            patch("app.alerts.TelegramNotifier") as telegram_factory,
            patch("builtins.print") as console_print,
        ):
            whatsapp = whatsapp_factory.return_value
            telegram = telegram_factory.return_value
            dispatcher = create_alert_dispatcher(
                {
                    "DATABASE": self.database_path,
                    "WHATSAPP_PROVIDER": "meta",
                    "WHATSAPP_ACCESS_TOKEN": "whatsapp-token",
                    "WHATSAPP_PHONE_NUMBER_ID": "phone-id",
                    "TELEGRAM_BOT_TOKEN": "telegram-token",
                }
            )
            router = dispatcher.notifier
            router.send_alert(
                1,
                transaction,
                detection,
                {
                    "name": "Both",
                    "whatsapp_number": "919876543210",
                    "telegram_chat_id": "123",
                },
            )
            whatsapp.send_alert.assert_called_once()
            telegram.send_alert.assert_not_called()

            router.send_alert(
                2,
                transaction,
                detection,
                {"name": "Telegram", "telegram_chat_id": "123"},
            )
            telegram.send_alert.assert_called_once()

            router.send_alert(3, transaction, detection, {"name": "Console"})
            console_print.assert_called_once()

    def test_routing_uses_telegram_when_whatsapp_is_not_configured(self):
        with patch("app.alerts.TelegramNotifier") as telegram_factory:
            dispatcher = create_alert_dispatcher(
                {"DATABASE": self.database_path, "TELEGRAM_BOT_TOKEN": "telegram"}
            )
            dispatcher.notifier.send_alert(
                1,
                {"direction": "debit", "amount": 20, "receiver": "Shop"},
                Detection(0.7, "Risk", True),
                {"name": "Contact", "telegram_chat_id": "123"},
            )
        telegram_factory.return_value.send_alert.assert_called_once()

    def test_invalid_callback_payload_is_rejected(self):
        with closing(sqlite3.connect(":memory:")) as database:
            with self.assertRaises(ValueError):
                update_alert_status(database, "alert:1:ignore")


if __name__ == "__main__":
    unittest.main()
