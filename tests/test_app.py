"""Tests for app setup and database schema."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import url_for

from app import create_app


class AppTests(unittest.TestCase):
    def test_whatsapp_credentials_are_stripped_from_environment(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch("app.load_dotenv"),
                patch.dict(
                    os.environ,
                    {
                        "FLASK_DEBUG": "0",
                        "SECRET_KEY": "test-secret",
                        "WHATSAPP_ACCESS_TOKEN": " token-with-newline\n",
                        "WHATSAPP_PHONE_NUMBER_ID": " 123456789 \n",
                    },
                    clear=True,
                ),
            ):
                app = create_app(
                    {
                        "TESTING": True,
                        "DATABASE": str(Path(temp_dir) / "config.sqlite"),
                    }
                )

        self.assertEqual(
            app.config["WHATSAPP_ACCESS_TOKEN"], "token-with-newline"
        )
        self.assertEqual(app.config["WHATSAPP_PHONE_NUMBER_ID"], "123456789")

    def test_proxy_fix_generates_https_external_urls(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "test.sqlite"
            app = create_app({"TESTING": True, "DATABASE": str(database_path)})
            app.add_url_rule(
                "/proxy-external-url",
                endpoint="proxy_external_url",
                view_func=lambda: url_for("main.health", _external=True),
            )

            response = app.test_client().get(
                "/proxy-external-url",
                base_url="http://internal",
                headers={
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": "monetra.example",
                },
            )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_data(as_text=True), "https://monetra.example/health")

    def test_health_route_and_schema(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "test.sqlite"
            app = create_app({"TESTING": True, "DATABASE": str(database_path)})

            home_response = app.test_client().get("/")
            self.assertEqual(home_response.status_code, 302)
            self.assertEqual(home_response.headers["Location"], "/login")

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
                {
                    "users",
                    "transactions",
                    "alerts",
                    "contacts",
                    "app_settings",
                }
                <= tables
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
                legacy_owner = database.execute(
                    "SELECT user_id FROM contacts WHERE id = 7"
                ).fetchone()[0]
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
            self.assertIn("user_id", columns)
            self.assertIsNone(legacy_owner)


def test_onboarded_client_can_open_dashboard(onboarded_client):
    response = onboarded_client.get("/")

    assert response.status_code == 200
    assert b"Risk over time" in response.data


if __name__ == "__main__":
    unittest.main()
