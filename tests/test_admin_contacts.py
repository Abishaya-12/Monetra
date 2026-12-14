"""Tests for admin-only WhatsApp alert contact management."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from app import create_app
from tests.helpers import csrf_post


class AdminContactTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = Path(self.temp_dir.name) / "admin.sqlite"
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": str(self.database_path),
                "ADMIN_EMAILS": "ADMIN@example.com",
            }
        )
        with closing(sqlite3.connect(self.database_path)) as database:
            admin_cursor = database.execute(
                """
                INSERT INTO users (
                    email, password_hash, email_verified_at,
                    onboarding_completed_at, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    "admin@example.com",
                    "unused-test-hash",
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                ),
            )
            self.admin_id = int(admin_cursor.lastrowid)
            user_cursor = database.execute(
                """
                INSERT INTO users (
                    email, password_hash, email_verified_at,
                    onboarding_completed_at, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    "user@example.com",
                    "unused-test-hash",
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                ),
            )
            self.user_id = int(user_cursor.lastrowid)
            database.commit()

        self.admin_client = self._client_for(self.admin_id)
        self.user_client = self._client_for(self.user_id)

    def _client_for(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as user_session:
            user_session["user_id"] = user_id
        return client

    def test_admin_can_add_multiple_and_remove_whatsapp_contacts(self):
        page = self.admin_client.get("/")
        self.assertIn(b"Manage alert contacts", page.data)

        first = csrf_post(
            self.admin_client,
            "/admin/contacts",
            data={"name": "Primary", "whatsapp_number": "+91 98765-43210"},
        )
        second = csrf_post(
            self.admin_client,
            "/admin/contacts",
            data={"name": "Backup", "whatsapp_number": "14155550123"},
        )

        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        with closing(sqlite3.connect(self.database_path)) as database:
            contacts = database.execute(
                """
                SELECT id, name, whatsapp_number FROM contacts
                WHERE user_id = ? ORDER BY id
                """,
                (self.admin_id,),
            ).fetchall()
        self.assertEqual(
            [(contact[1], contact[2]) for contact in contacts],
            [
                ("Primary", "919876543210"),
                ("Backup", "14155550123"),
            ],
        )

        removed = csrf_post(
            self.admin_client,
            "/admin/contacts",
            data={"action": "delete", "contact_id": str(contacts[0][0])},
        )
        self.assertEqual(removed.status_code, 302)
        with closing(sqlite3.connect(self.database_path)) as database:
            remaining = database.execute(
                "SELECT name FROM contacts WHERE user_id = ?",
                (self.admin_id,),
            ).fetchall()
        self.assertEqual(remaining, [("Backup",)])

    def test_non_admin_cannot_manage_contacts(self):
        response = self.user_client.get("/admin/contacts")
        dashboard = self.user_client.get("/")

        self.assertEqual(response.status_code, 403)
        self.assertNotIn(b"Manage alert contacts", dashboard.data)

    def test_invalid_whatsapp_number_is_rejected(self):
        response = csrf_post(
            self.admin_client,
            "/admin/contacts",
            data={"name": "Invalid", "whatsapp_number": "1234567"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"8 to 15 digits", response.data)
        with closing(sqlite3.connect(self.database_path)) as database:
            count = database.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
        self.assertEqual(count, 0)
