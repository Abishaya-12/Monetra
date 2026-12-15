"""Tests for Meta WhatsApp webhook verification and button callbacks."""

import hashlib
import hmac
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import create_app


class WhatsAppWebhookTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = Path(self.temp_dir.name) / "whatsapp.sqlite"
        self.secret = "meta-app-secret"
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": str(self.database_path),
                "WHATSAPP_VERIFY_TOKEN": "verify-me",
                "WHATSAPP_APP_SECRET": self.secret,
            }
        )
        self.client = self.app.test_client()

    def _create_alert(self) -> int:
        with closing(sqlite3.connect(self.database_path)) as database:
            transaction = database.execute(
                """
                INSERT INTO transactions
                    (timestamp, amount, direction, receiver, account_last4)
                VALUES ('2026-01-01T10:00:00+00:00', 50, 'debit', 'Shop', '1234')
                """
            )
            alert = database.execute(
                "INSERT INTO alerts (transaction_id, created_at) VALUES (?, ?)",
                (transaction.lastrowid, "2026-01-01T10:00:00+00:00"),
            )
            database.commit()
        return int(alert.lastrowid)

    def _post_signed(self, payload, signature=None):
        raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if signature is None:
            digest = hmac.new(
                self.secret.encode("utf-8"), raw_body, hashlib.sha256
            ).hexdigest()
            signature = f"sha256={digest}"
        return self.client.post(
            "/whatsapp/webhook",
            data=raw_body,
            content_type="application/json",
            headers={"X-Hub-Signature-256": signature},
        )

    def test_get_verification_succeeds_or_rejects_bad_configuration(self):
        success = self.client.get(
            "/whatsapp/webhook",
            query_string={
                "hub.mode": "subscribe",
                "hub.verify_token": "verify-me",
                "hub.challenge": "challenge-value",
            },
        )
        self.assertEqual(success.status_code, 200)
        self.assertEqual(success.get_data(as_text=True), "challenge-value")
        self.assertEqual(success.mimetype, "text/plain")

        rejected = self.client.get(
            "/whatsapp/webhook",
            query_string={
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong",
                "hub.challenge": "challenge-value",
            },
        )
        self.assertEqual(rejected.status_code, 403)

        self.app.config["WHATSAPP_VERIFY_TOKEN"] = ""
        unconfigured = self.client.get("/whatsapp/webhook")
        self.assertEqual(unconfigured.status_code, 503)

    def test_signed_button_callbacks_update_alerts_and_ignore_other_messages(self):
        blocked_id = self._create_alert()
        confirmed_id = self._create_alert()
        payload = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "type": "button",
                                        "button": {
                                            "payload": f"alert:{blocked_id}:blocked"
                                        },
                                    },
                                    {
                                        "type": "button",
                                        "button": {
                                            "payload": f"alert:{confirmed_id}:confirmed"
                                        },
                                    },
                                    {"type": "text", "text": {"body": "Hello"}},
                                ],
                                "statuses": [{"status": "delivered"}],
                            }
                        }
                    ]
                }
            ]
        }

        response = self._post_signed(payload)

        self.assertEqual(response.status_code, 200)
        with closing(sqlite3.connect(self.database_path)) as database:
            statuses = database.execute(
                "SELECT id, status FROM alerts ORDER BY id"
            ).fetchall()
        self.assertEqual(
            statuses, [(blocked_id, "blocked"), (confirmed_id, "confirmed")]
        )

    def test_interactive_reply_records_inbound_and_sends_confirmation(self):
        alert_id = self._create_alert()
        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute(
                """
                INSERT INTO contacts (name, whatsapp_number)
                VALUES ('Reply contact', '919876543210')
                """
            )
            database.commit()

        self.app.config["WHATSAPP_ACCESS_TOKEN"] = "test-token"
        self.app.config["WHATSAPP_PHONE_NUMBER_ID"] = "test-phone"
        payload = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "from": "919876543210",
                                        "type": "interactive",
                                        "interactive": {
                                            "button_reply": {
                                                "id": f"alert:{alert_id}:confirmed"
                                            }
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        }
        response_context = MagicMock()
        response_context.__enter__.return_value.read.return_value = (
            b'{"messages":[{"id":"wamid.confirmation"}]}'
        )
        with patch("app.alerts.urlopen", return_value=response_context):
            response = self._post_signed(payload)

        self.assertEqual(response.status_code, 200)
        with closing(sqlite3.connect(self.database_path)) as database:
            status, inbound = database.execute(
                """
                SELECT
                    (SELECT status FROM alerts WHERE id = ?),
                    last_inbound_at
                FROM contacts WHERE whatsapp_number = '919876543210'
                """,
                (alert_id,),
            ).fetchone()
        self.assertEqual(status, "confirmed")
        self.assertIsNotNone(inbound)

    def test_invalid_signature_and_garbage_payloads_are_handled(self):
        alert_id = self._create_alert()
        payload = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {"type": "button", "button": {"payload": "bad"}},
                                    {
                                        "type": "button",
                                        "button": {"payload": ["not", "text"]},
                                    },
                                    None,
                                ]
                            }
                        },
                        None,
                    ]
                },
                None,
            ]
        }

        invalid_signature = self._post_signed(payload, "sha256=invalid")
        self.assertEqual(invalid_signature.status_code, 403)
        valid_garbage = self._post_signed(payload)
        self.assertEqual(valid_garbage.status_code, 200)

        self.app.config["WHATSAPP_APP_SECRET"] = ""
        unconfigured = self._post_signed(payload)
        self.assertEqual(unconfigured.status_code, 403)
        with closing(sqlite3.connect(self.database_path)) as database:
            status = database.execute(
                "SELECT status FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()[0]
        self.assertEqual(status, "pending")


if __name__ == "__main__":
    unittest.main()
