"""Tests for the mock onboarding flow and family contact persistence."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from app import create_app


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = Path(self.temp_dir.name) / "onboarding.sqlite"
        self.app = create_app(
            {"TESTING": True, "DATABASE": str(self.database_path)}
        )
        self.client = self.app.test_client()

    def test_onboarding_collects_contact_before_showing_dashboard(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/onboarding/1")

        consent = self.client.get("/onboarding/1")
        self.assertEqual(consent.status_code, 200)
        self.assertIn(b"Connect your email", consent.data)
        self.assertIn(b"will not sign in, connect to Gmail, or read any email", consent.data)

        response = self.client.post("/onboarding/1")
        self.assertEqual(response.headers["Location"], "/onboarding/2")
        self.assertIn(b"WhatsApp number", self.client.get("/onboarding/2").data)

        invalid_contact = self.client.post(
            "/onboarding/2",
            data={"name": "Alex", "telegram_chat_id": ""},
        )
        self.assertEqual(invalid_contact.status_code, 400)
        self.assertIn(
            b"Enter a Telegram chat ID or a WhatsApp number",
            invalid_contact.data,
        )

        response = self.client.post(
            "/onboarding/2",
            data={"name": "Alex", "telegram_chat_id": "123456789"},
        )
        self.assertEqual(response.headers["Location"], "/onboarding/3")
        confirmation = self.client.get("/onboarding/3")
        self.assertIn(b"Protection is ON", confirmation.data)

        with closing(sqlite3.connect(self.database_path)) as database:
            contact = database.execute(
                "SELECT name, telegram_chat_id FROM contacts"
            ).fetchone()
            complete = database.execute(
                "SELECT value FROM app_settings WHERE key = 'onboarding_complete'"
            ).fetchone()
        self.assertEqual(contact, ("Alex", "123456789"))
        self.assertIsNone(complete)

        response = self.client.post("/onboarding/3")
        self.assertEqual(response.headers["Location"], "/")
        with closing(sqlite3.connect(self.database_path)) as database:
            complete = database.execute(
                "SELECT value FROM app_settings WHERE key = 'onboarding_complete'"
            ).fetchone()
        self.assertEqual(complete, ("1",))
        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"Risk over time", dashboard.data)

    def test_onboarding_accepts_telegram_whatsapp_or_both(self):
        cases = (
            ("telegram", {"telegram_chat_id": "123456789"}, "123456789", None),
            (
                "whatsapp",
                {"whatsapp_number": "+91 98765-43210"},
                None,
                "919876543210",
            ),
            (
                "both",
                {
                    "telegram_chat_id": "987654321",
                    "whatsapp_number": " +1-202-555-0123 ",
                },
                "987654321",
                "12025550123",
            ),
        )
        for suffix, contact_fields, expected_telegram, expected_whatsapp in cases:
            with self.subTest(channel=suffix):
                database_path = Path(self.temp_dir.name) / f"{suffix}.sqlite"
                app = create_app(
                    {"TESTING": True, "DATABASE": str(database_path)}
                )
                client = app.test_client()
                client.post("/onboarding/1")
                response = client.post(
                    "/onboarding/2",
                    data={"name": "Alex", **contact_fields},
                )

                self.assertEqual(response.status_code, 302)
                with closing(sqlite3.connect(database_path)) as database:
                    contact = database.execute(
                        """
                        SELECT telegram_chat_id, whatsapp_number FROM contacts
                        """
                    ).fetchone()
                self.assertEqual(contact, (expected_telegram, expected_whatsapp))

    def test_onboarding_rejects_invalid_whatsapp_number(self):
        self.client.post("/onboarding/1")

        response = self.client.post(
            "/onboarding/2",
            data={"name": "Alex", "whatsapp_number": "+91 12abc"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"8 to 15 digits", response.data)
        with closing(sqlite3.connect(self.database_path)) as database:
            count = database.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
        self.assertEqual(count, 0)

    def test_onboarding_enforces_step_order_and_rejects_duplicate_contact(self):
        response = self.client.get("/onboarding/2")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/onboarding/1")

        self.client.post("/onboarding/1")
        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute(
                """
                INSERT INTO contacts (name, telegram_chat_id)
                VALUES ('Existing contact', '123456789')
                """
            )
            database.commit()
        duplicate = self.client.post(
            "/onboarding/2",
            data={"name": "Alex", "telegram_chat_id": "123456789"},
        )
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn(b"already saved", duplicate.data)

        with closing(sqlite3.connect(self.database_path)) as database:
            count = database.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
            step = database.execute(
                "SELECT value FROM app_settings WHERE key = 'onboarding_step'"
            ).fetchone()[0]
        self.assertEqual(count, 1)
        self.assertEqual(step, "2")


if __name__ == "__main__":
    unittest.main()
