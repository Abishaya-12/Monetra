"""Tests for app setup and database schema."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from app import create_app


class AppTests(unittest.TestCase):
    def test_health_route_and_schema(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "test.sqlite"
            app = create_app({"TESTING": True, "DATABASE": str(database_path)})

            home_response = app.test_client().get("/")
            self.assertEqual(home_response.status_code, 302)
            self.assertEqual(home_response.headers["Location"], "/onboarding/1")

            response = app.test_client().get("/health")

            self.assertEqual(response.status_code, 200)
            
            self.assertEqual(response.get_json(), {"status": "ok"})
            with closing(sqlite3.connect(database_path)) as database:
                tables = {
                    row[0]
                    for row in database.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
            self.assertTrue(
                {"transactions", "alerts", "contacts", "app_settings"} <= tables
            )

    def test_legacy_contacts_migrate_without_losing_rows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "legacy.sqlite"
            with closing(sqlite3.connect(database_path)) as database:
                database.executescript(
                    """
                    CREATE TABLE contacts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        telegram_chat_id TEXT NOT NULL UNIQUE,
                        priority INTEGER NOT NULL DEFAULT 1 CHECK (priority > 0),
                        enabled INTEGER NOT NULL DEFAULT 1
                            CHECK (enabled IN (0, 1))
                    );
                    INSERT INTO contacts
                        (id, name, telegram_chat_id, priority, enabled)
                    VALUES (7, 'Legacy contact', '123456789', 2, 0);
                    """
                )

            create_app({"TESTING": True, "DATABASE": str(database_path)})
            create_app({"TESTING": True, "DATABASE": str(database_path)})

            with closing(sqlite3.connect(database_path)) as database:
                contact = database.execute(
                    """
                    SELECT id, name, telegram_chat_id, whatsapp_number, priority,
                           enabled
                    FROM contacts
                    """
                ).fetchone()
                columns = {
                    row[1]: row
                    for row in database.execute("PRAGMA table_info(contacts)")
                }
                database.execute(
                    """
                    INSERT INTO contacts (name, telegram_chat_id, whatsapp_number)
                    VALUES ('WhatsApp contact', NULL, '919876543210')
                    """
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    database.execute(
                        """
                        INSERT INTO contacts (name, telegram_chat_id)
                        VALUES ('No channel', NULL)
                        """
                    )
                with self.assertRaises(sqlite3.IntegrityError):
                    database.execute(
                        """
                        INSERT INTO contacts (name, telegram_chat_id, whatsapp_number)
                        VALUES ('Invalid number', NULL, '91-987')
                        """
                    )

            self.assertEqual(
                contact, (7, "Legacy contact", "123456789", None, 2, 0)
            )
            self.assertEqual(columns["telegram_chat_id"][3], 0)
            self.assertIn("whatsapp_number", columns)


if __name__ == "__main__":
    unittest.main()
