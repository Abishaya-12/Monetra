"""Tests for the authenticated WhatsApp demo messenger."""

import hashlib
import hmac
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import create_app
from tests.helpers import csrf_post


class WhatsAppDemoTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = Path(self.temp_dir.name) / "whatsapp-demo.sqlite"
        self.app_secret = "test-meta-app-secret"
        self.app = create_app(
            {
                "TESTING": True,
                "DEBUG": True,
                "DATABASE": str(self.database_path),
                "WHATSAPP_ACCESS_TOKEN": "test-access-token",
                "WHATSAPP_PHONE_NUMBER_ID": "test-phone-number-id",
                "WHATSAPP_APP_SECRET": self.app_secret,
            }
        )
        with closing(sqlite3.connect(self.database_path)) as database:
            user = database.execute(
                """
                INSERT INTO users (
                    email, password_hash, email_verified_at,
                    onboarding_completed_at, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    "demo@example.com",
                    "unused-test-hash",
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                ),
            )
            self.user_id = int(user.lastrowid)
            contact = database.execute(
                """
                INSERT INTO contacts (
                    user_id, name, whatsapp_number
                ) VALUES (?, ?, ?)
                """,
                (self.user_id, "Demo contact", "919876543210"),
            )
            self.contact_id = int(contact.lastrowid)
            database.commit()

        self.client = self.app.test_client()
        with self.client.session_transaction() as user_session:
            user_session["user_id"] = self.user_id

    def test_test_messenger_sends_the_approved_template_to_saved_contact(self):
        response_context = MagicMock()
        response_context.__enter__.return_value.read.return_value = (
            b'{"messages":[{"id":"wamid.test"}]}'
        )
        with patch(
            "app.alerts.urlopen", return_value=response_context
        ) as urlopen:
            response = csrf_post(
                self.client,
                "/whatsapp/test",
                data={"contact_id": str(self.contact_id)},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Meta accepted the test template", response.data)
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://graph.facebook.com/v21.0/test-phone-number-id/messages",
        )
        self.assertEqual(
            request.get_header("Authorization"), "Bearer test-access-token"
        )
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["to"], "919876543210")
        self.assertEqual(payload["type"], "template")
        self.assertEqual(
            payload["template"]["components"][0]["parameters"][0]["text"],
            "TEST",
        )

        with closing(sqlite3.connect(self.database_path)) as database:
            test_alert = database.execute(
                """
                SELECT alerts.id, alerts.status, transactions.scenario,
                       transactions.risk_reason
                FROM alerts
                JOIN transactions ON transactions.id = alerts.transaction_id
                WHERE transactions.user_id = ?
                """,
                (self.user_id,),
            ).fetchone()
        self.assertEqual(test_alert[1], "pending")
        self.assertEqual(test_alert[2], "whatsapp_test")
        self.assertIn("no bank transaction occurred", test_alert[3])

    def test_test_messenger_uses_interactive_message_after_recent_inbound(self):
        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute(
                "UPDATE contacts SET last_inbound_at = ? WHERE id = ?",
                (
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    self.contact_id,
                ),
            )
            database.commit()

        response_context = MagicMock()
        response_context.__enter__.return_value.read.return_value = (
            b'{"messages":[{"id":"wamid.interactive"}]}'
        )
        with patch(
            "app.alerts.urlopen", return_value=response_context
        ) as urlopen:
            response = csrf_post(
                self.client,
                "/whatsapp/test",
                data={"contact_id": str(self.contact_id)},
            )

        self.assertEqual(response.status_code, 200)
        payload = json.loads(urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertEqual(payload["type"], "interactive")
        titles = [
            button["reply"]["title"]
            for button in payload["interactive"]["action"]["buttons"]
        ]
        self.assertEqual(titles, ["Block", "It's me"])

    def test_delivery_failures_are_reported_without_server_error(self):
        failures = (
            ValueError("invalid request value"),
            UnicodeError("invalid response encoding"),
            HTTPException("HTTP protocol failure"),
            OSError("network unavailable"),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                with patch("app.alerts.urlopen", side_effect=failure):
                    response = csrf_post(
                        self.client,
                        "/whatsapp/test",
                        data={"contact_id": str(self.contact_id)},
                    )

                self.assertEqual(response.status_code, 502)
                self.assertIn(b"delivery failed:", response.data)
                self.assertIn(str(failure).encode(), response.data)

    def test_test_messenger_requires_meta_credentials(self):
        self.app.config["WHATSAPP_ACCESS_TOKEN"] = ""

        response = csrf_post(
            self.client,
            "/whatsapp/test",
            data={"contact_id": str(self.contact_id)},
        )

        self.assertEqual(response.status_code, 503)
        self.assertIn(b"WhatsApp is not configured", response.data)
        with closing(sqlite3.connect(self.database_path)) as database:
            count = database.execute(
                "SELECT COUNT(*) FROM transactions"
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_test_alert_buttons_update_status_through_signed_webhook(self):
        response_context = MagicMock()
        response_context.__enter__.return_value.read.return_value = (
            b'{"messages":[{"id":"wamid.test"}]}'
        )
        with patch("app.alerts.urlopen", return_value=response_context):
            csrf_post(
                self.client,
                "/whatsapp/test",
                data={"contact_id": str(self.contact_id)},
            )
        with closing(sqlite3.connect(self.database_path)) as database:
            alert_id = database.execute(
                "SELECT id FROM alerts ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]

        body = json.dumps(
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "messages": [
                                        {
                                            "type": "button",
                                            "button": {
                                                "payload": f"alert:{alert_id}:blocked"
                                            },
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ]
            },
            separators=(",", ":"),
        ).encode("utf-8")
        signature = "sha256=" + hmac.new(
            self.app_secret.encode("utf-8"), body, hashlib.sha256
        ).hexdigest()
        webhook = self.client.post(
            "/whatsapp/webhook",
            data=body,
            content_type="application/json",
            headers={"X-Hub-Signature-256": signature},
        )

        self.assertEqual(webhook.status_code, 200)
        with closing(sqlite3.connect(self.database_path)) as database:
            status = database.execute(
                "SELECT status FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()[0]
        self.assertEqual(status, "blocked")


if __name__ == "__main__":
    unittest.main()
