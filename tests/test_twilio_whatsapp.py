"""Tests for Twilio WhatsApp sending and inbound replies."""

import base64
import hashlib
import hmac
import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs
from unittest.mock import MagicMock, patch

from app import create_app
from app.alerts import (
    TwilioWhatsAppNotifier,
    WhatsAppNotifier,
    create_whatsapp_notifier,
)
from app.detector import Detection
from tests.helpers import csrf_post


class TwilioWhatsAppTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = Path(self.temp_dir.name) / "twilio-whatsapp.sqlite"
        self.auth_token = "test-twilio-auth-token"
        self.webhook_url = "https://example.test/twilio/whatsapp/webhook"
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": str(self.database_path),
                "WHATSAPP_PROVIDER": "twilio",
                "TWILIO_ACCOUNT_SID": "AC123456789",
                "TWILIO_AUTH_TOKEN": self.auth_token,
                "TWILIO_WHATSAPP_FROM": "whatsapp:+14155238886",
                "TWILIO_WEBHOOK_URL": self.webhook_url,
            }
        )
        self.client = self.app.test_client()

    def _create_alert(self, number="919876543210"):
        with closing(sqlite3.connect(self.database_path)) as database:
            user = database.execute(
                """
                INSERT INTO users (email, password_hash, created_at)
                VALUES (?, 'unused-test-hash', '2026-01-01T00:00:00+00:00')
                """,
                (f"{number}-{database.execute('SELECT COUNT(*) FROM users').fetchone()[0]}@example.com",),
            )
            user_id = int(user.lastrowid)
            transaction = database.execute(
                """
                INSERT INTO transactions (
                    user_id, timestamp, amount, direction, receiver, account_last4
                ) VALUES (?, '2026-01-01T10:00:00+00:00', 50, 'debit', 'Shop', '1234')
                """,
                (user_id,),
            )
            alert = database.execute(
                "INSERT INTO alerts (transaction_id, created_at) VALUES (?, ?)",
                (transaction.lastrowid, "2026-01-01T10:00:00+00:00"),
            )
            database.execute(
                """
                INSERT INTO contacts (user_id, name, whatsapp_number)
                VALUES (?, 'Reply contact', ?)
                """,
                (user_id, number),
            )
            database.commit()
        return int(alert.lastrowid)

    def _signature(self, form_fields, url=None):
        signed = (url or self.webhook_url) + "".join(
            f"{key}{form_fields[key]}" for key in sorted(form_fields)
        )
        digest = hmac.new(
            self.auth_token.encode("utf-8"), signed.encode("utf-8"), hashlib.sha1
        ).digest()
        return base64.b64encode(digest).decode("ascii")

    def _post_signed_reply(self, number, body, signature=None):
        fields = {"From": f"whatsapp:+{number}", "Body": body}
        return self.client.post(
            "/twilio/whatsapp/webhook",
            data=fields,
            headers={
                "X-Twilio-Signature": signature or self._signature(fields)
            },
        )

    def test_notifier_builds_expected_twilio_request(self):
        response_context = MagicMock()
        response_context.__enter__.return_value.read.return_value = (
            b'{"sid":"SM123"}'
        )
        notifier = TwilioWhatsAppNotifier(
            "AC123456789",
            self.auth_token,
            "whatsapp:+14155238886",
        )
        with patch("app.alerts.urlopen", return_value=response_context) as urlopen:
            notifier.send_alert(
                42,
                {
                    "direction": "debit",
                    "amount": 125,
                    "receiver": "Example Store",
                },
                Detection(0.91, "Unusual transfer", True),
                {"whatsapp_number": "919876543210"},
            )

        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://api.twilio.com/2010-04-01/Accounts/AC123456789/Messages.json",
        )
        expected_auth = base64.b64encode(
            f"AC123456789:{self.auth_token}".encode("utf-8")
        ).decode("ascii")
        self.assertEqual(request.get_header("Authorization"), f"Basic {expected_auth}")
        fields = parse_qs(request.data.decode("utf-8"))
        self.assertEqual(fields["From"], ["whatsapp:+14155238886"])
        self.assertEqual(fields["To"], ["whatsapp:+919876543210"])
        self.assertIn("Monetra alert #42: a debit of 125 to Example Store", fields["Body"][0])
        self.assertIn("Risk 0.91. Unusual transfer.", fields["Body"][0])
        self.assertIn("Reply 1 to BLOCK or 2 if it was YOU.", fields["Body"][0])
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 10)

    def test_twilio_error_message_becomes_runtime_error(self):
        error = HTTPError(
            "https://api.twilio.com",
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"message":"Invalid To number"}'),
        )
        notifier = TwilioWhatsAppNotifier("AC123456789", self.auth_token)

        with patch("app.alerts.urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "Invalid To number"):
                notifier.send_alert(
                    1,
                    {"direction": "debit", "amount": 1, "receiver": "Shop"},
                    Detection(0.5, "Risk", True),
                    {"whatsapp_number": "919876543210"},
                )

    def test_webhook_accepts_signature_and_rejects_bad_or_missing_signature(self):
        self._create_alert()
        with patch("app.routes.create_whatsapp_notifier") as notifier_factory:
            valid = self._post_signed_reply("919876543210", "BLOCK")
        notifier_factory.return_value.send_confirmation.assert_called_once_with(
            "919876543210",
            1,
            "blocked",
        )
        self.assertEqual(valid.status_code, 200)
        self.assertEqual(valid.mimetype, "text/xml")
        self.assertEqual(valid.get_data(as_text=True), "<Response></Response>")

        fields = {"From": "whatsapp:+919876543210", "Body": "1"}
        invalid = self.client.post(
            "/twilio/whatsapp/webhook",
            data=fields,
            headers={"X-Twilio-Signature": "invalid"},
        )
        missing = self.client.post("/twilio/whatsapp/webhook", data=fields)
        self.assertEqual(invalid.status_code, 403)
        self.assertEqual(missing.status_code, 403)

        self.app.config["TWILIO_AUTH_TOKEN"] = ""
        unauthenticated = self.client.post(
            "/twilio/whatsapp/webhook",
            data=fields,
            headers={"X-Twilio-Signature": self._signature(fields)},
        )
        self.assertEqual(unauthenticated.status_code, 403)

    def test_text_replies_update_latest_open_alert_and_send_confirmation(self):
        replies = (
            ("1", "blocked"),
            ("BLOCK", "blocked"),
            ("2", "confirmed"),
            ("It's me", "confirmed"),
        )
        with patch("app.routes.create_whatsapp_notifier") as notifier_factory:
            for index, (reply, expected_status) in enumerate(replies):
                number = f"91987654321{index}"
                alert_id = self._create_alert(number)
                response = self._post_signed_reply(number, reply)
                self.assertEqual(response.status_code, 200)
                with closing(sqlite3.connect(self.database_path)) as database:
                    actual_status = database.execute(
                        "SELECT status FROM alerts WHERE id = ?", (alert_id,)
                    ).fetchone()[0]
                self.assertEqual(actual_status, expected_status)
                notifier_factory.return_value.send_confirmation.assert_called_with(
                    number, alert_id, expected_status
                )

    def test_reply_updates_the_newest_open_alert_for_the_contact_user(self):
        older_alert_id = self._create_alert()
        with closing(sqlite3.connect(self.database_path)) as database:
            user_id = database.execute(
                "SELECT user_id FROM contacts WHERE whatsapp_number = ?",
                ("919876543210",),
            ).fetchone()[0]
            transaction = database.execute(
                """
                INSERT INTO transactions (
                    user_id, timestamp, amount, direction, receiver, account_last4
                ) VALUES (?, '2026-02-01T10:00:00+00:00', 75, 'debit', 'New Shop', '5678')
                """,
                (user_id,),
            )
            newest_alert = database.execute(
                """
                INSERT INTO alerts (transaction_id, created_at, status)
                VALUES (?, '2026-02-01T10:00:00+00:00', 'escalated')
                """,
                (transaction.lastrowid,),
            )
            newest_alert_id = int(newest_alert.lastrowid)
            database.commit()

        with patch("app.routes.create_whatsapp_notifier"):
            response = self._post_signed_reply("919876543210", "1")

        self.assertEqual(response.status_code, 200)
        with closing(sqlite3.connect(self.database_path)) as database:
            statuses = database.execute(
                "SELECT id, status FROM alerts ORDER BY id"
            ).fetchall()
        self.assertEqual(
            statuses,
            [(older_alert_id, "pending"), (newest_alert_id, "blocked")],
        )

    def test_gibberish_and_unknown_sender_return_twiml_without_changing_alerts(self):
        alert_id = self._create_alert()
        with patch("app.routes.create_whatsapp_notifier") as notifier_factory:
            gibberish = self._post_signed_reply("919876543210", "perhaps")
            unknown = self._post_signed_reply("919000000000", "1")

        for response in (gibberish, unknown):
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "text/xml")
            self.assertEqual(response.get_data(as_text=True), "<Response></Response>")
        notifier_factory.assert_not_called()
        with closing(sqlite3.connect(self.database_path)) as database:
            status = database.execute(
                "SELECT status FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()[0]
        self.assertEqual(status, "pending")

    def test_route_is_csrf_exempt(self):
        self._create_alert()
        response = self._post_signed_reply("919876543210", "unknown")
        self.assertEqual(response.status_code, 200)
        self.assertIn("main.twilio_whatsapp_webhook", self.app.view_functions)

    def test_meta_provider_remains_available(self):
        notifier = create_whatsapp_notifier(
            {
                "WHATSAPP_PROVIDER": "meta",
                "WHATSAPP_ACCESS_TOKEN": "meta-token",
                "WHATSAPP_PHONE_NUMBER_ID": "123456789",
            }
        )
        self.assertIsInstance(notifier, WhatsAppNotifier)

    def test_whatsapp_test_route_uses_configured_twilio_provider(self):
        with closing(sqlite3.connect(self.database_path)) as database:
            user = database.execute(
                """
                INSERT INTO users (
                    email, password_hash, email_verified_at,
                    onboarding_completed_at, created_at
                ) VALUES (
                    'onboarded@example.com', 'unused-test-hash',
                    '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00'
                )
                """
            )
            contact = database.execute(
                """
                INSERT INTO contacts (user_id, name, whatsapp_number)
                VALUES (?, 'Twilio contact', '919876543210')
                """,
                (user.lastrowid,),
            )
            database.commit()

        with self.client.session_transaction() as user_session:
            user_session["user_id"] = int(user.lastrowid)
        response_context = MagicMock()
        response_context.__enter__.return_value.read.return_value = (
            b'{"sid":"SM123"}'
        )
        with patch("app.alerts.urlopen", return_value=response_context) as urlopen:
            response = csrf_post(
                self.client,
                "/whatsapp/test",
                data={"contact_id": str(contact.lastrowid)},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Twilio accepted the test message", response.data)
        request = urlopen.call_args.args[0]
        self.assertIn("api.twilio.com", request.full_url)

    def test_new_twilio_settings_are_cleaned_from_environment(self):
        environment = {
            "WHATSAPP_PROVIDER": "\u2066twilio\u2069",
            "TWILIO_ACCOUNT_SID": "\u2066AC123\u2069",
            "TWILIO_AUTH_TOKEN": "\u2066clean-token\n",
            "TWILIO_WHATSAPP_FROM": "\u2066whatsapp:+14155238886\u2069",
            "TWILIO_WEBHOOK_URL": "\u2066https://example.test/hook\u2069",
        }
        with patch.dict("os.environ", environment):
            app = create_app(
                {
                    "TESTING": True,
                    "DATABASE": str(self.database_path.parent / "clean-env.sqlite"),
                }
            )

        self.assertEqual(app.config["WHATSAPP_PROVIDER"], "twilio")
        self.assertEqual(app.config["TWILIO_ACCOUNT_SID"], "AC123")
        self.assertEqual(app.config["TWILIO_AUTH_TOKEN"], "clean-token")
        self.assertEqual(
            app.config["TWILIO_WHATSAPP_FROM"], "whatsapp:+14155238886"
        )
        self.assertEqual(
            app.config["TWILIO_WEBHOOK_URL"], "https://example.test/hook"
        )


if __name__ == "__main__":
    unittest.main()
