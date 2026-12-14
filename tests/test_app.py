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
            self.assertEqual(home_response.status_code, 200)
            self.assertIn(b"Monetra", home_response.data)
            self.assertIn(b"/health", home_response.data)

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
            self.assertTrue({"transactions", "alerts", "contacts"} <= tables)


if __name__ == "__main__":
    unittest.main()
