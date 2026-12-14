"""Background replay of generated transaction scenarios."""

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from data.generate import SCENARIOS

from .alerts import AlertDispatcher
from .detector import Detection, NormalHistoryDetector, rule_baseline
from .features import build_features
from .parser import parse_email

logger = logging.getLogger(__name__)
_DATA_DIR = Path(__file__).parents[1] / "data"


def _load_transactions(scenario: str) -> list[dict[str, object]]:
    """Parse a bundled scenario into the transaction fields we retain."""
    path = _DATA_DIR / f"{scenario}.json"
    emails = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(emails, list):
        raise ValueError(f"Scenario data must be a list: {path.name}")

    transactions: list[dict[str, object]] = []
    for email in emails:
        if not isinstance(email, Mapping):
            raise ValueError(f"Scenario contains an invalid email: {path.name}")
        parsed = parse_email(email)
        if parsed is None:
            raise ValueError(
                f"Could not parse transaction {email.get('transaction_id', 'unknown')}"
            )
        transactions.append(
            {
                "external_id": str(email.get("transaction_id", "")),
                "timestamp": parsed.timestamp,
                "amount": parsed.amount,
                "direction": parsed.direction,
                "receiver": parsed.receiver,
                "account_last4": parsed.account_last4,
            }
        )
    transactions.sort(key=lambda transaction: str(transaction["timestamp"]))
    return transactions


def dashboard_snapshot(database: sqlite3.Connection) -> dict[str, Any]:
    """Return recent transactions, alerts, and run state for the dashboard."""
    transactions = [
        dict(row)
        for row in database.execute(
            """
            SELECT t.id, t.timestamp, t.amount, t.direction, t.receiver,
                   t.risk_score, t.risk_reason, t.scenario,
                   (SELECT a.status FROM alerts a
                    WHERE a.transaction_id = t.id ORDER BY a.id DESC LIMIT 1)
                       AS alert_status
            FROM transactions t
            ORDER BY t.id DESC LIMIT 50
            """
        )
    ]
    alerts = [
        dict(row)
        for row in database.execute(
            """
            SELECT a.id, a.created_at, a.status, t.timestamp,
                   t.amount, t.direction, t.receiver, t.risk_score, t.risk_reason
            FROM alerts a JOIN transactions t ON t.id = a.transaction_id
            ORDER BY a.id DESC LIMIT 25
            """
        )
    ]
    latest_run = database.execute(
        """
        SELECT id, scenario, status, started_at, completed_at, error
        FROM demo_runs ORDER BY id DESC LIMIT 1
        """
    ).fetchone()
    return {
        "transactions": transactions,
        "alerts": alerts,
        "latest_run": dict(latest_run) if latest_run else None,
    }


class ReplayManager:
    """Coordinate one accelerated scenario replay at a time."""

    def __init__(
        self,
        database_path: str,
        interval_seconds: float = 0.15,
        alert_dispatcher: AlertDispatcher | None = None,
    ) -> None:
        if interval_seconds < 0:
            raise ValueError("interval_seconds cannot be negative")
        self.database_path = database_path
        self.interval_seconds = interval_seconds
        self.alert_dispatcher = alert_dispatcher or AlertDispatcher(database_path)

    def start(self, scenario: str) -> int:
        """Start a scenario replay and return its run ID."""
        if scenario not in SCENARIOS:
            raise ValueError(f"Unknown scenario: {scenario}")

        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute("BEGIN IMMEDIATE")
            active_run = database.execute(
                "SELECT id FROM demo_runs WHERE status = 'running' LIMIT 1"
            ).fetchone()
            if active_run:
                database.rollback()
                raise RuntimeError("A scenario replay is already in progress")

            cursor = database.execute(
                "INSERT INTO demo_runs (scenario, started_at) VALUES (?, ?)",
                (scenario, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
            run_id = int(cursor.lastrowid)
            database.commit()

        worker = threading.Thread(
            target=self._replay,
            args=(run_id, scenario),
            name=f"scenario-replay-{run_id}",
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError as error:
            self._mark_failed(run_id, error)
            raise
        return run_id

    def _replay(self, run_id: int, scenario: str) -> None:
        try:
            normal_transactions = _load_transactions("normal_week")
            training_features = build_features(normal_transactions)
            detector = NormalHistoryDetector().fit(training_features)
            history: list[dict[str, object]] = []
            replay_transactions = _load_transactions(scenario)
            alert_sent = False

            with closing(sqlite3.connect(self.database_path)) as database:
                database.execute("PRAGMA foreign_keys = ON")
                for index, transaction in enumerate(replay_transactions):
                    if index and self.interval_seconds:
                        time.sleep(self.interval_seconds)
                    features = build_features([transaction], history=history)[0]
                    model_result = detector.score(features)
                    baseline_result = rule_baseline(features)
                    risk_score = max(
                        model_result.risk_score, baseline_result.risk_score
                    )
                    reason = (
                        baseline_result.reason
                        if baseline_result.flagged
                        else model_result.reason
                    )
                    detection = Detection(
                        risk_score=risk_score,
                        reason=reason,
                        flagged=model_result.flagged or baseline_result.flagged,
                    )
                    cursor = database.execute(
                        """
                        INSERT INTO transactions (
                            timestamp, amount, direction, receiver, account_last4,
                            risk_score, risk_reason, scenario, demo_run_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            transaction["timestamp"],
                            transaction["amount"],
                            transaction["direction"],
                            transaction["receiver"],
                            transaction["account_last4"],
                            detection.risk_score,
                            detection.reason,
                            scenario,
                            run_id,
                        ),
                    )
                    transaction_id = int(cursor.lastrowid)
                    database.commit()
                    if detection.flagged and not alert_sent:
                        self.alert_dispatcher.dispatch(
                            database, transaction_id, transaction, detection
                        )
                        alert_sent = True
                    history.append(transaction)

                database.execute(
                    """
                    UPDATE demo_runs
                    SET status = 'completed', completed_at = ?
                    WHERE id = ?
                    """,
                    (
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        run_id,
                    ),
                )
                database.commit()
        except Exception as error:
            logger.exception("Scenario replay %s failed", run_id)
            self._mark_failed(run_id, error)

    def _mark_failed(self, run_id: int, error: Exception) -> None:
        try:
            with closing(sqlite3.connect(self.database_path)) as database:
                database.execute(
                    """
                    UPDATE demo_runs
                    SET status = 'failed', completed_at = ?, error = ?
                    WHERE id = ?
                    """,
                    (
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        str(error)[:500],
                        run_id,
                    ),
                )
                database.commit()
        except sqlite3.Error:
            logger.exception("Could not record failure for scenario replay %s", run_id)
