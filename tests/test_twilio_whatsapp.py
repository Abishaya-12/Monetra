"""Tests for Twilio WhatsApp sending and inbound replies."""

import base64
import hashlib
import hmac
import io
import json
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
    AlertDispatcher,
    AwaitingReplyError,
    SANDBOX_AWAITING_REPLY_NOTE,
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
            content_sid="HX123456789",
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
        self.assertEqual(fields["ContentSid"], ["HX123456789"])
        variables = json.loads(fields["ContentVariables"][0])
        self.assertIn(
            "SilverShield alert #42: debit 125 to Example Store",
            variables["1"],
        )
        self.assertEqual(
            variables["2"], "Reply 1 to block, 2 if it was you"
        )
        self.assertNotIn("Body", fields)
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 10)

    def test_twilio_error_message_becomes_runtime_error(self):
        error = HTTPError(
            "https://api.twilio.com",
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"message":"Invalid To number"}'),
        )
        notifier = TwilioWhatsAppNotifier(
            "AC123456789", self.auth_token, content_sid="HX123456789"
        )

        with patch("app.alerts.urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "Invalid To number"):
                notifier.send_alert(
                    1,
                    {"direction": "debit", "amount": 1, "receiver": "Shop"},
                    Detection(0.5, "Risk", True),
                    {"whatsapp_number": "919876543210"},
                )

    def test_sandbox_without_content_sid_waits_without_rest_send(self):
        notifier = TwilioWhatsAppNotifier("AC123456789", self.auth_token)
        with patch("app.alerts.urlopen") as urlopen:
            with self.assertRaises(AwaitingReplyError):
                notifier.send_alert(
                    1,
                    {"direction": "debit", "amount": 1, "receiver": "Shop"},
                    Detection(0.5, "Risk", True),
                    {"whatsapp_number": "919876543210"},
                )
            notifier.send_confirmation("919876543210", 1, "blocked")
        urlopen.assert_not_called()

    def test_alert_dispatcher_records_sandbox_waiting_without_delivery_error(self):
        alert_id = self._create_alert()
        with closing(sqlite3.connect(self.database_path)) as database:
            transaction_id = database.execute(
                "SELECT transaction_id FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()[0]
            transaction = {
                "direction": "debit",
                "amount": 50,
                "receiver": "Shop",
            }
            dispatcher = AlertDispatcher(
                str(self.database_path),
                notifier=TwilioWhatsAppNotifier("AC123456789", self.auth_token),
            )
            with (
                patch("app.alerts.Timer") as timer,
                patch("app.alerts.urlopen") as urlopen,
            ):
                timer.return_value.start.return_value = None
                dispatched_id = dispatcher.dispatch(
                    database,
                    transaction_id,
                    transaction,
                    Detection(0.9, "Unusual activity", True),
                )

        self.assertNotEqual(dispatched_id, alert_id)
        urlopen.assert_not_called()
        with closing(sqlite3.connect(self.database_path)) as database:
            status, note, error = database.execute(
                """
                SELECT status, delivery_note, delivery_error
                FROM alerts WHERE id = ?
                """,
                (dispatched_id,),
            ).fetchone()
        self.assertEqual(status, "awaiting_reply")
        self.assertEqual(note, SANDBOX_AWAITING_REPLY_NOTE)
        self.assertIsNone(error)

    def test_existing_alert_table_migrates_to_accept_awaiting_reply(self):
        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute("PRAGMA foreign_keys = OFF")
            database.execute("DROP TABLE alerts")
            database.execute(
                """
                CREATE TABLE alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    transaction_id INTEGER NOT NULL REFERENCES transactions(id),
                    created_at TEXT NOT NULL,
                    delivery_error TEXT,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN (
                            'pending', 'confirmed', 'blocked', 'escalated'
                        ))
                )
                """
            )
            database.commit()

        create_app({"TESTING": True, "DATABASE": str(self.database_path)})

        with closing(sqlite3.connect(self.database_path)) as database:
            user = database.execute(
                """
                INSERT INTO users (email, password_hash, created_at)
                VALUES ('migration@example.com', 'unused-test-hash', '2026-01-01')
                """
            )
            transaction = database.execute(
                """
                INSERT INTO transactions (
                    user_id, timestamp, amount, direction, receiver, account_last4
                ) VALUES (?, '2026-01-01', 50, 'debit', 'Shop', '1234')
                """,
                (user.lastrowid,),
            )
            alert = database.execute(
                """
                INSERT INTO alerts (transaction_id, created_at, status, delivery_note)
                VALUES (?, '2026-01-01', 'awaiting_reply', ?)
                """,
                (transaction.lastrowid, SANDBOX_AWAITING_REPLY_NOTE),
            )
            database.commit()
        self.assertIsNotNone(alert.lastrowid)

    def test_webhook_accepts_signature_and_rejects_bad_or_missing_signature(self):
        self._create_alert()
        valid = self._post_signed_reply("919876543210", " 1 ")
        self.assertEqual(valid.status_code, 200)
        self.assertEqual(valid.mimetype, "text/xml")
        self.assertEqual(
            valid.get_data(as_text=True),
            "<Response><Message>Alert #1 blocked. "
            "SilverShield will keep watching.</Message></Response>",
        )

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

    def test_numeric_replies_update_oldest_open_alert_with_twiML_confirmation(self):
        replies = (
            (
                "1",
                "blocked",
                "Alert #{alert_id} blocked. SilverShield will keep watching.",
            ),
            ("2", "confirmed", "Alert #{alert_id} marked as you. Thanks."),
        )
        for index, (reply, expected_status, expected_text) in enumerate(replies):
            number = f"91987654321{index}"
            alert_id = self._create_alert(number)
            response = self._post_signed_reply(number, reply)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.get_data(as_text=True),
                f"<Response><Message>{expected_text.format(alert_id=alert_id)}"
                "</Message></Response>",
            )
            with closing(sqlite3.connect(self.database_path)) as database:
                actual_status = database.execute(
                    "SELECT status FROM alerts WHERE id = ?", (alert_id,)
                ).fetchone()[0]
            self.assertEqual(actual_status, expected_status)

    def test_reply_updates_the_oldest_open_alert_for_the_contact_user(self):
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

        response = self._post_signed_reply("919876543210", "1")

        self.assertEqual(response.status_code, 200)
        with closing(sqlite3.connect(self.database_path)) as database:
            statuses = database.execute(
                "SELECT id, status FROM alerts ORDER BY id"
            ).fetchall()
        self.assertEqual(
            statuses,
            [(older_alert_id, "blocked"), (newest_alert_id, "escalated")],
        )

    def test_gibberish_and_unknown_sender_return_twiml_without_changing_alerts(self):
        alert_id = self._create_alert()
        gibberish = self._post_signed_reply("919876543210", "hi")
        unknown = self._post_signed_reply("919000000000", "1")

        self.assertEqual(gibberish.status_code, 200)
        self.assertIn(b"Latest alert: 50.00 to Shop.", gibberish.data)
        self.assertIn(b"Reply 1 to BLOCK or 2 if it was YOU.", gibberish.data)
        self.assertEqual(
            unknown.get_data(as_text=True),
            "<Response><Message>This number is not linked to a SilverShield account.</Message></Response>",
        )
        for response in (gibberish, unknown):
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "text/xml")
        with closing(sqlite3.connect(self.database_path)) as database:
            status = database.execute(
                "SELECT status FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()[0]
        self.assertEqual(status, "pending")

    def test_status_reply_escapes_alert_content_in_twiML(self):
        alert_id = self._create_alert()
        with closing(sqlite3.connect(self.database_path)) as database:
            transaction_id = database.execute(
                "SELECT transaction_id FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()[0]
            database.execute(
                """
                UPDATE transactions
                SET receiver = ?, risk_reason = ?
                WHERE id = ?
                """,
                ("Shop & <Mall>", "Possible <transfer> & review", transaction_id),
            )
            database.commit()

        response = self._post_signed_reply("919876543210", "status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "text/xml")
        self.assertIn(b"Shop &amp; &lt;Mall&gt;", response.data)
        self.assertIn(b"Possible &lt;transfer&gt; &amp; review", response.data)
        self.assertNotIn(b"Shop & <Mall>", response.data)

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
        with patch("app.alerts.urlopen") as urlopen:
            response = csrf_post(
                self.client,
                "/whatsapp/test",
                data={"contact_id": str(contact.lastrowid)},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b"Waiting for family to message +1 415 523 8886 (send 'status')",
            response.data,
        )
        self.assertNotIn(b"delivery failed", response.data)
        urlopen.assert_not_called()
        with closing(sqlite3.connect(self.database_path)) as database:
            status, note = database.execute(
                """
                SELECT alerts.status, alerts.delivery_note
                FROM alerts JOIN transactions
                  ON transactions.id = alerts.transaction_id
                WHERE transactions.scenario = 'whatsapp_test'
                """
            ).fetchone()
        self.assertEqual(status, "awaiting_reply")
        self.assertEqual(
            note,
            "Sandbox: family can message the sandbox number to see this alert",
        )

    def test_new_twilio_settings_are_cleaned_from_environment(self):
        environment = {
            "WHATSAPP_PROVIDER": "\u2066twilio\u2069",
            "TWILIO_ACCOUNT_SID": "\u2066AC123\u2069",
            "TWILIO_AUTH_TOKEN": "\u2066clean-token\n",
            "TWILIO_WHATSAPP_FROM": "\u2066whatsapp:+14155238886\u2069",
            "TWILIO_CONTENT_SID": "\u2066HX123\u2069",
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
        self.assertEqual(app.config["TWILIO_CONTENT_SID"], "HX123")
        self.assertEqual(
            app.config["TWILIO_WEBHOOK_URL"], "https://example.test/hook"
        )


if __name__ == "__main__":
    unittest.main()
