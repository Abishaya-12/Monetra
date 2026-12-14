"""Tests for dashboard rendering, replay, and database upgrades."""

import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app import create_app


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = Path(self.temp_dir.name) / "dashboard.sqlite"
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": str(self.database_path),
                "DEMO_REPLAY_INTERVAL_SECONDS": 0,
            }
        )
        self.client = self.app.test_client()

    def test_dashboard_and_metrics_pages_render(self):
        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"Risk over time", dashboard.data)
        self.assertIn(b"Normal week", dashboard.data)
        self.assertIn(b"Shock transfer", dashboard.data)

        metrics = self.client.get("/metrics")
        self.assertEqual(metrics.status_code, 200)
        self.assertIn(b"Isolation Forest", metrics.data)
        self.assertIn(b"Rule baseline", metrics.data)
        self.assertIn(b"False alarms", metrics.data)

    def test_scenario_replays_in_background_and_populates_alerts(self):
        class NoEscalationTimer:
            def __init__(self, _interval, _function, args):
                self.args = args
                self.daemon = False

            def start(self):
                return None

        with patch("app.alerts.Timer", NoEscalationTimer):
            response = self.client.post("/demo/shock_transfer")
            self.assertEqual(response.status_code, 202)
            run_id = response.get_json()["run_id"]

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                dashboard = self.client.get("/api/dashboard").get_json()
                latest_run = dashboard["latest_run"]
                if latest_run["id"] == run_id and latest_run["status"] != "running":
                    break
                time.sleep(0.02)
            else:
                self.fail("Scenario replay did not finish in time")

        self.assertEqual(latest_run["status"], "completed")
        transactions = [
            row for row in dashboard["transactions"] if row["scenario"] == "shock_transfer"
        ]
        self.assertEqual(len(transactions), 1)
        self.assertEqual(transactions[0]["risk_score"], 1.0)
        self.assertEqual(transactions[0]["alert_status"], "pending")
        self.assertEqual(len(dashboard["alerts"]), 1)

    def test_legacy_database_gets_dashboard_columns_without_losing_rows(self):
        legacy_path = Path(self.temp_dir.name) / "legacy.sqlite"
        with closing(sqlite3.connect(legacy_path)) as database:
            database.executescript(
                """
                CREATE TABLE transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    amount REAL NOT NULL,
                    direction TEXT NOT NULL,
                    receiver TEXT NOT NULL,
                    account_last4 TEXT NOT NULL
                );
                CREATE TABLE alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    transaction_id INTEGER NOT NULL REFERENCES transactions(id),
                    created_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE TABLE contacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    telegram_chat_id TEXT NOT NULL UNIQUE,
                    priority INTEGER NOT NULL DEFAULT 1,
                    enabled INTEGER NOT NULL DEFAULT 1
                );
                INSERT INTO transactions
                    (timestamp, amount, direction, receiver, account_last4)
                VALUES ('2026-01-01T10:00:00+00:00', 50, 'debit', 'Shop', '1234');
                """
            )

        create_app({"TESTING": True, "DATABASE": str(legacy_path)})

        with closing(sqlite3.connect(legacy_path)) as database:
            columns = {
                row[1] for row in database.execute("PRAGMA table_info(transactions)")
            }
            row = database.execute(
                "SELECT amount, risk_score, scenario FROM transactions WHERE id = 1"
            ).fetchone()
            run_table = database.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'demo_runs'"
            ).fetchone()
        self.assertTrue(
            {"risk_score", "risk_reason", "scenario", "demo_run_id"} <= columns
        )
        self.assertEqual(row, (50.0, 0.0, "live"))
        self.assertIsNotNone(run_table)

    def test_unknown_scenario_returns_not_found(self):
        response = self.client.post("/demo/not-a-scenario")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error"], "Unknown scenario: not-a-scenario")


if __name__ == "__main__":
    unittest.main()
