"""Tests for dashboard rendering, replay, and database upgrades."""

import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app import create_app
from tests.helpers import csrf_post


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
        email = "dashboard@example.com"
        password = "long-password"
        csrf_post(
            self.client,
            "/signup", data={"email": email, "password": password}
        )
        csrf_post(
            self.client, "/login", data={"email": email, "password": password}
        )
        with self.client.session_transaction() as user_session:
            self.user_id = user_session["user_id"]
        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute(
                """
                UPDATE users
                SET email_verified_at = ?, onboarding_completed_at = ?
                WHERE id = ?
                """,
                (
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    self.user_id,
                ),
            )
            database.commit()

    def test_dashboard_and_metrics_pages_render(self):
        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"Risk over time", dashboard.data)
        self.assertIn(b"Normal week", dashboard.data)
        self.assertIn(b"Shock transfer", dashboard.data)

        metrics = self.client.get("/metrics")
        self.assertEqual(metrics.status_code, 200)
        self.assertIn(b"Isolation Forest", metrics.data)
        self.assertIn(b"Rules", metrics.data)
        self.assertIn(b"Hybrid", metrics.data)
        self.assertIn(b"False alarms", metrics.data)

    def test_metrics_page_compares_two_saved_runs(self):
        with closing(sqlite3.connect(self.database_path)) as database:
            database.executemany(
                """
                INSERT INTO demo_runs (
                    user_id, scenario, risk_threshold, precision, recall,
                    detection_delay, status, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'completed', ?)
                """,
                (
                    (
                        self.user_id,
                        "slow_drain",
                        0.6,
                        0.8,
                        0.9,
                        15.0,
                        "2026-01-01T10:00:00+00:00",
                    ),
                    (
                        self.user_id,
                        "shock_transfer",
                        0.8,
                        1.0,
                        1.0,
                        0.0,
                        "2026-01-02T10:00:00+00:00",
                    ),
                ),
            )
            database.commit()
            run_ids = [
                row[0]
                for row in database.execute(
                    "SELECT id FROM demo_runs ORDER BY id"
                )
            ]

        response = self.client.get(
            f"/metrics?run_a={run_ids[0]}&run_b={run_ids[1]}"
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Slow Drain", response.data)
        self.assertIn(b"Shock Transfer", response.data)
        self.assertIn(b"0.60", response.data)
        self.assertIn(b"0.80", response.data)
        self.assertIn(b"15.0 min", response.data)
        self.assertIn(b"1.000", response.data)

    def test_dashboard_hides_transactions_owned_by_another_user(self):
        with closing(sqlite3.connect(self.database_path)) as database:
            other_user = database.execute(
                """
                INSERT INTO users (email, password_hash, created_at)
                VALUES ('other@example.com', 'unused-hash', '2026-01-01T00:00:00+00:00')
                """
            )
            other_user_id = int(other_user.lastrowid)
            for user_id, receiver in (
                (self.user_id, "My transaction"),
                (other_user_id, "Other transaction"),
            ):
                database.execute(
                    """
                    INSERT INTO transactions (
                        user_id, timestamp, amount, direction, receiver,
                        account_last4
                    ) VALUES (?, '2026-01-01T10:00:00+00:00', 50, 'debit', ?, '1234')
                    """,
                    (user_id, receiver),
                )
            database.commit()

        response = self.client.get("/api/dashboard")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row["receiver"] for row in response.get_json()["transactions"]],
            ["My transaction"],
        )

    def test_scenario_replays_in_background_and_populates_alerts(self):
        class NoEscalationTimer:
            def __init__(self, _interval, _function, args):
                self.args = args
                self.daemon = False

            def start(self):
                return None

        with patch("app.alerts.Timer", NoEscalationTimer):
            response = csrf_post(self.client, "/demo/shock_transfer")
            self.assertEqual(response.status_code, 202)
            run_id = response.get_json()["run_id"]

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                dashboard = self.client.get("/api/dashboard").get_json()
                latest_run = dashboard["latest_run"]
                if latest_run["id"] == run_id and latest_run["status"] != "running":
                    has_transaction = any(
                        row["scenario"] == "shock_transfer"
                        for row in dashboard["transactions"]
                    )
                    if latest_run["status"] == "failed" or has_transaction:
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
        with closing(sqlite3.connect(self.database_path)) as database:
            run = database.execute(
                """
                SELECT scenario, risk_threshold, precision, recall, detection_delay
                FROM demo_runs WHERE id = ?
                """,
                (run_id,),
            ).fetchone()
        self.assertEqual(run, ("shock_transfer", 0.8, 1.0, 1.0, 0.0))

        history_page = self.client.get(
            f"/metrics?run_a={run_id}&run_b={run_id}"
        )
        self.assertEqual(history_page.status_code, 200)
        self.assertIn(b"Run history", history_page.data)
        self.assertIn(b"Compare runs", history_page.data)
        self.assertIn(f"Run #{run_id}".encode(), history_page.data)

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
                CREATE TABLE demo_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scenario TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'running',
                    started_at TEXT NOT NULL,
                    completed_at TEXT,
                    error TEXT
                );
                INSERT INTO transactions
                    (timestamp, amount, direction, receiver, account_last4)
                VALUES ('2026-01-01T10:00:00+00:00', 50, 'debit', 'Shop', '1234');
                INSERT INTO demo_runs (scenario, started_at)
                VALUES ('slow_drain', '2026-01-01T00:00:00+00:00');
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
            run_columns = {
                row[1] for row in database.execute("PRAGMA table_info(demo_runs)")
            }
            gmail_table = database.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table' AND name = 'gmail_processed_messages'
                """
            ).fetchone()
        self.assertTrue(
            {
                "user_id",
                "risk_score",
                "risk_reason",
                "scenario",
                "demo_run_id",
            }
            <= columns
        )
        self.assertEqual(row, (50.0, 0.0, "live"))
        self.assertIsNotNone(run_table)
        self.assertTrue(
            {
                "user_id",
                "risk_threshold",
                "precision",
                "recall",
                "detection_delay",
            }
            <= run_columns
        )
        self.assertIsNotNone(gmail_table)

    def test_unknown_scenario_returns_not_found(self):
        response = csrf_post(self.client, "/demo/not-a-scenario")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error"], "Unknown scenario: not-a-scenario")


if __name__ == "__main__":
    unittest.main()
