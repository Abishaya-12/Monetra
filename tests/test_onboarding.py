"""Tests for the mock onboarding flow and family contact persistence."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from app import create_app
from tests.helpers import csrf_post


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = Path(self.temp_dir.name) / "onboarding.sqlite"
        self.app = create_app(
            {"TESTING": True, "DATABASE": str(self.database_path)}
        )
        self.client = self.app.test_client()
        csrf_post(
            self.client,
            "/signup",
            data={"email": "alex@example.com", "password": "long-password"},
        )
        csrf_post(
            self.client,
            "/login",
            data={"email": "alex@example.com", "password": "long-password"},
        )
        with self.client.session_transaction() as user_session:
            self.user_id = user_session["user_id"]
        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute(
                "UPDATE users SET email_verified_at = ? WHERE id = ?",
                ("2026-01-01T00:00:00+00:00", self.user_id),
            )
            database.commit()

    def test_onboarding_collects_contact_before_showing_dashboard(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/onboarding/1")

        consent = self.client.get("/onboarding/1")
        self.assertEqual(consent.status_code, 200)
        self.assertIn(b"Connect your inbox", consent.data)
        self.assertIn(b"Private bank-alert monitoring", consent.data)
        self.assertIn(
            b"SilverShield reads only bank alert emails from the inbox you connect",
            consent.data,
        )
        self.assertIn(b"This demo uses a demo inbox.", consent.data)
        self.assertNotIn(b"will not", consent.data)
        inbox = self.client.get("/inbox")
        self.assertEqual(inbox.status_code, 200)
        self.assertIn(b"Continue setup", inbox.data)

        response = csrf_post(self.client, "/onboarding/1")
        self.assertEqual(response.headers["Location"], "/onboarding/2")
        self.assertIn(b"WhatsApp number", self.client.get("/onboarding/2").data)

        invalid_contact = csrf_post(
            self.client,
            "/onboarding/2",
            data={"name": "Alex", "telegram_chat_id": ""},
        )
        self.assertEqual(invalid_contact.status_code, 400)
        self.assertIn(
            b"Enter a WhatsApp number",
            invalid_contact.data,
        )

        response = csrf_post(
            self.client,
            "/onboarding/2",
            data={"name": "Alex", "whatsapp_number": "919876543210"},
        )
        self.assertEqual(response.headers["Location"], "/onboarding/3")
        confirmation = self.client.get("/onboarding/3")
        self.assertIn(b"Protection is ON", confirmation.data)

        with closing(sqlite3.connect(self.database_path)) as database:
            contact = database.execute(
                "SELECT name, whatsapp_number FROM contacts WHERE user_id = ?",
                (self.user_id,),
            ).fetchone()
            complete = database.execute(
                "SELECT onboarding_completed_at FROM users WHERE id = ?",
                (self.user_id,),
            ).fetchone()
        self.assertEqual(contact, ("Alex", "919876543210"))
        self.assertIsNone(complete[0])

        response = csrf_post(self.client, "/onboarding/3")
        self.assertEqual(response.headers["Location"], "/")
        with closing(sqlite3.connect(self.database_path)) as database:
            complete = database.execute(
                "SELECT onboarding_completed_at FROM users WHERE id = ?",
                (self.user_id,),
            ).fetchone()[0]
        self.assertTrue(complete)
        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"Risk over time", dashboard.data)
        completed_setup = self.client.get("/onboarding/1")
        self.assertEqual(completed_setup.status_code, 302)
        self.assertEqual(completed_setup.headers["Location"], "/")

    def test_onboarding_accepts_whatsapp_and_optional_telegram(self):
        cases = (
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
                    {
                        "TESTING": True,
                        "DATABASE": str(database_path),
                        "TELEGRAM_BOT_TOKEN": (
                            "test-token" if suffix == "both" else ""
                        ),
                    }
                )
                client = app.test_client()
                csrf_post(
                    client,
                    "/signup",
                    data={
                        "email": f"{suffix}@example.com",
                        "password": "long-password",
                    },
                )
                csrf_post(
                    client,
                    "/login",
                    data={
                        "email": f"{suffix}@example.com",
                        "password": "long-password",
                    },
                )
                with closing(sqlite3.connect(database_path)) as database:
                    database.execute(
                        """
                        UPDATE users SET email_verified_at = ?
                        WHERE email = ?
                        """,
                        ("2026-01-01T00:00:00+00:00", f"{suffix}@example.com"),
                    )
                    database.commit()
                csrf_post(client, "/onboarding/1")
                response = csrf_post(
                    client,
                    "/onboarding/2",
                    data={"name": "Alex", **contact_fields},
                )

                self.assertEqual(response.status_code, 302)
                with closing(sqlite3.connect(database_path)) as database:
                    contact = database.execute(
                        """
                        SELECT telegram_chat_id, whatsapp_number FROM contacts
                        WHERE user_id = (
                            SELECT id FROM users WHERE email = ?
                        )
                        """,
                        (f"{suffix}@example.com",),
                    ).fetchone()
                self.assertEqual(contact, (expected_telegram, expected_whatsapp))

    def test_onboarding_rejects_invalid_whatsapp_number(self):
        csrf_post(self.client, "/onboarding/1")

        response = csrf_post(
            self.client,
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

        csrf_post(self.client, "/onboarding/1")
        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute(
                """
                INSERT INTO contacts (user_id, name, whatsapp_number)
                VALUES (?, 'Existing contact', '919876543210')
                """,
                (self.user_id,),
            )
            database.commit()
        duplicate = csrf_post(
            self.client,
            "/onboarding/2",
            data={"name": "Alex", "whatsapp_number": "919876543210"},
        )
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn(b"already saved", duplicate.data)

        with closing(sqlite3.connect(self.database_path)) as database:
            count = database.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
            step = database.execute(
                "SELECT onboarding_step FROM users WHERE id = ?",
                (self.user_id,),
            ).fetchone()[0]
        self.assertEqual(count, 1)
        self.assertEqual(step, 2)


if __name__ == "__main__":
    unittest.main()
