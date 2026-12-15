"""Background replay of generated transaction scenarios."""

import csv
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
from .config import DEFAULT_RISK_THRESHOLD
from .detector import (
    Detection,
    NormalHistoryDetector,
    combine_detections,
    rule_baseline,
)
from .features import build_features
from .parser import parse_email

logger = logging.getLogger(__name__)
_DATA_DIR = Path(__file__).parents[1] / "data"


def _load_labels() -> dict[str, bool]:
    with (_DATA_DIR / "labels.csv").open(newline="", encoding="utf-8") as label_file:
        return {
            row["transaction_id"]: row["label"] == "fraud"
            for row in csv.DictReader(label_file)
        }


def _run_metrics(
    transactions: list[dict[str, object]],
    detections: list[Detection],
    labels: Mapping[str, bool],
) -> tuple[float, float, float | None]:
    """Calculate precision, recall, and first-fraud detection delay."""
    try:
        actual = [
            labels[str(transaction["external_id"])]
            for transaction in transactions
        ]
    except KeyError as error:
        raise ValueError(
            "A replay transaction has no corresponding evaluation label"
        ) from error
    true_positives = sum(
        is_fraud and detection.flagged
        for is_fraud, detection in zip(actual, detections)
    )
    false_positives = sum(
        not is_fraud and detection.flagged
        for is_fraud, detection in zip(actual, detections)
    )
    false_negatives = sum(
        is_fraud and not detection.flagged
        for is_fraud, detection in zip(actual, detections)
    )
    precision = (
        true_positives / (true_positives + false_positives)
        if true_positives + false_positives
        else 0.0
    )
    recall = (
        true_positives / (true_positives + false_negatives)
        if true_positives + false_negatives
        else 0.0
    )

    fraud_times = [
        datetime.fromisoformat(str(transaction["timestamp"]).replace("Z", "+00:00"))
        for transaction, is_fraud in zip(transactions, actual)
        if is_fraud
    ]
    detected_times = [
        datetime.fromisoformat(str(transaction["timestamp"]).replace("Z", "+00:00"))
        for transaction, is_fraud, detection in zip(transactions, actual, detections)
        if is_fraud and detection.flagged
    ]
    delay = (
        (min(detected_times) - min(fraud_times)).total_seconds() / 60
        if fraud_times and detected_times
        else None
    )
    return precision, recall, delay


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


def dashboard_snapshot(database: sqlite3.Connection, user_id: int) -> dict[str, Any]:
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
            WHERE t.user_id = ?
            ORDER BY t.id DESC LIMIT 50
            """,
            (user_id,),
        )
    ]
    alerts = [
        dict(row)
        for row in database.execute(
            """
            SELECT a.id, a.created_at, a.status, a.delivery_error,
                   a.delivery_note, t.timestamp,
                   t.amount, t.direction, t.receiver, t.risk_score, t.risk_reason
            FROM alerts a JOIN transactions t ON t.id = a.transaction_id
            WHERE t.user_id = ?
            ORDER BY a.id DESC LIMIT 25
            """,
            (user_id,),
        )
    ]
    latest_run = database.execute(
        """
        SELECT id, scenario, risk_threshold, precision, recall, detection_delay,
               status, started_at, completed_at, error
        FROM demo_runs WHERE user_id = ? ORDER BY id DESC LIMIT 1
        """,
        (user_id,),
    ).fetchone()
    return {
        "transactions": transactions,
        "alerts": alerts,
        "latest_run": dict(latest_run) if latest_run else None,
    }


def load_user_history(
    database: sqlite3.Connection, user_id: int
) -> list[dict[str, object]]:
    """Load prior transaction features for this user's next scored event."""
    return [
        {
            "timestamp": row[0],
            "amount": row[1],
            "direction": row[2],
            "receiver": row[3],
        }
        for row in database.execute(
            """
            SELECT timestamp, amount, direction, receiver
            FROM transactions
            WHERE user_id = ?
            ORDER BY timestamp, id
            """,
            (user_id,),
        )
    ]


class ReplayManager:
    """Coordinate one accelerated scenario replay at a time."""

    def __init__(
        self,
        database_path: str,
        interval_seconds: float = 0.15,
        alert_dispatcher: AlertDispatcher | None = None,
        risk_threshold: float = DEFAULT_RISK_THRESHOLD,
    ) -> None:
        if interval_seconds < 0:
            raise ValueError("interval_seconds cannot be negative")
        if not 0 < risk_threshold <= 1:
            raise ValueError("risk_threshold must be between 0 and 1")
        self.database_path = database_path
        self.interval_seconds = interval_seconds
        self.alert_dispatcher = alert_dispatcher or AlertDispatcher(database_path)
        self.risk_threshold = risk_threshold
        self._detector: NormalHistoryDetector | None = None
        self._detector_lock = threading.Lock()

    def _get_detector(self) -> NormalHistoryDetector:
        """Fit the shared detector once for replay and imported transactions."""
        if self._detector is None:
            with self._detector_lock:
                if self._detector is None:
                    self._detector = NormalHistoryDetector(
                        risk_threshold=self.risk_threshold
                    ).fit(build_features(_load_transactions("normal_week")))
        return self._detector

    def process_transaction(
        self,
        database: sqlite3.Connection,
        transaction: Mapping[str, object],
        user_id: int,
        history: list[dict[str, object]],
        *,
        scenario: str,
        run_id: int | None = None,
        transaction_id: int | None = None,
        dispatch_alert: bool = True,
    ) -> tuple[int, Detection]:
        """Score, persist, and optionally alert on one transaction consistently."""
        features = build_features([transaction], history=history)[0]
        detection = combine_detections(
            self._get_detector().score(features),
            rule_baseline(features),
        )
        if transaction_id is None:
            cursor = database.execute(
                """
                INSERT INTO transactions (
                    user_id, timestamp, amount, direction, receiver,
                    account_last4, risk_score, risk_reason, scenario, demo_run_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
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
        else:
            cursor = database.execute(
                """
                UPDATE transactions
                SET user_id = ?, risk_score = ?, risk_reason = ?,
                    scenario = ?, demo_run_id = ?
                WHERE id = ?
                """,
                (
                    user_id,
                    detection.risk_score,
                    detection.reason,
                    scenario,
                    run_id,
                    transaction_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("The parsed transaction could not be found")

        database.commit()
        if detection.flagged and dispatch_alert:
            self.alert_dispatcher.dispatch(
                database, transaction_id, transaction, detection
            )
        history.append(dict(transaction))
        return transaction_id, detection

    def start(self, scenario: str, user_id: int) -> int:
        """Start a scenario replay and return its run ID."""
        if scenario not in SCENARIOS:
            raise ValueError(f"Unknown scenario: {scenario}")

        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute("BEGIN IMMEDIATE")
            active_run = database.execute(
                """
                SELECT id FROM demo_runs
                WHERE user_id = ? AND status = 'running' LIMIT 1
                """,
                (user_id,),
            ).fetchone()
            if active_run:
                database.rollback()
                raise RuntimeError("A scenario replay is already in progress")

            cursor = database.execute(
                """
                INSERT INTO demo_runs (user_id, scenario, risk_threshold, started_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    user_id,
                    scenario,
                    self.risk_threshold,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            run_id = int(cursor.lastrowid)
            database.commit()

        worker = threading.Thread(
            target=self._replay,
            args=(run_id, scenario, user_id),
            name=f"scenario-replay-{run_id}",
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError as error:
            self._mark_failed(run_id, error)
            raise
        return run_id

    def _replay(self, run_id: int, scenario: str, user_id: int) -> None:
        try:
            history: list[dict[str, object]] = []
            replay_transactions = _load_transactions(scenario)
            labels = _load_labels()
            detections: list[Detection] = []
            alert_sent = False

            with closing(sqlite3.connect(self.database_path)) as database:
                database.execute("PRAGMA foreign_keys = ON")
                for index, transaction in enumerate(replay_transactions):
                    if index and self.interval_seconds:
                        time.sleep(self.interval_seconds)
                    transaction_id, detection = self.process_transaction(
                        database,
                        transaction,
                        user_id,
                        history,
                        scenario=scenario,
                        run_id=run_id,
                        dispatch_alert=not alert_sent,
                    )
                    detections.append(detection)
                    if detection.flagged:
                        alert_sent = True

                precision, recall, detection_delay = _run_metrics(
                    replay_transactions, detections, labels
                )
                database.execute(
                    """
                    UPDATE demo_runs
                    SET status = 'completed', completed_at = ?,
                        precision = ?, recall = ?, detection_delay = ?
                    WHERE id = ?
                    """,
                    (
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        precision,
                        recall,
                        detection_delay,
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
