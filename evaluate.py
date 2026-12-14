"""Compare Isolation Forest and rule-baseline results on synthetic scenarios."""

import csv
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from app.detector import NormalHistoryDetector, rule_baseline
from app.features import FeatureRow, build_features
from app.parser import parse_email

DATA_DIR = Path(__file__).with_name("data")
NORMAL_TRAIN_FRACTION = 0.7


@dataclass(frozen=True)
class EvaluationMetrics:
    """Evaluation results for one detector."""

    name: str
    precision: float
    recall: float
    false_alarms: int
    mean_detection_delay: float | None
    scenario_delays: dict[str, float | None]


def _load_scenarios() -> dict[str, list[tuple[dict[str, object], bool]]]:
    """Load generated emails and their binary labels."""
    with (DATA_DIR / "labels.csv").open(newline="", encoding="utf-8") as label_file:
        labels = {
            row["transaction_id"]: row["label"] == "fraud"
            for row in csv.DictReader(label_file)
        }

    scenarios: dict[str, list[tuple[dict[str, object], bool]]] = {}
    for path in sorted(DATA_DIR.glob("*.json")):
        if path.stem not in ("normal_week", "slow_drain", "shock_transfer"):
            continue
        emails = json.loads(path.read_text(encoding="utf-8"))
        rows = []
        for email in emails:
            parsed = parse_email(email)
            if parsed is None:
                continue
            transaction_id = str(email["transaction_id"])
            rows.append(
                (
                    {
                        "transaction_id": transaction_id,
                        "timestamp": parsed.timestamp,
                        "amount": parsed.amount,
                        "direction": parsed.direction,
                        "receiver": parsed.receiver,
                    },
                    labels[transaction_id],
                )
            )
        rows.sort(key=lambda item: str(item[0]["timestamp"]))
        scenarios[path.stem] = rows
    required = ("normal_week", "slow_drain", "shock_transfer")
    if not all(name in scenarios for name in required):
        raise RuntimeError("Generate all three synthetic scenarios before evaluation")
    return scenarios


def _evaluate_predictions(
    rows: list[tuple[FeatureRow, bool]],
    flagged: Iterable[bool],
) -> tuple[int, int, int, int]:
    """Return true positives, false positives, false negatives, false alarms."""
    tp = fp = fn = false_alarms = 0
    for (_features, is_fraud), is_flagged in zip(rows, flagged):
        if is_fraud and is_flagged:
            tp += 1
        elif is_fraud:
            fn += 1
        elif is_flagged:
            fp += 1
            false_alarms += 1
    return tp, fp, fn, false_alarms


def _metrics(tp: int, fp: int, fn: int) -> tuple[float, float]:
    """Calculate precision and recall with safe zero-denominator results."""
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    return precision, recall


def _detection_delays(
    rows: list[tuple[FeatureRow, bool]],
    flagged: list[bool],
) -> tuple[dict[str, float | None], float | None]:
    """Calculate first detection delay for each fraud scenario and its mean."""
    fraud_events: dict[str, list[tuple[FeatureRow, bool]]] = defaultdict(list)
    for (features, is_fraud), is_flagged in zip(rows, flagged):
        scenario = str(features.get("scenario", ""))
        if is_fraud:
            fraud_events[scenario].append((features, is_flagged))

    delays: dict[str, float | None] = {}
    detected_delays = []
    for scenario, events in fraud_events.items():
        events.sort(key=lambda item: item[0]["timestamp"])
        first_time = events[0][0]["_datetime"]
        first_detected = next(
            (features["_datetime"] for features, hit in events if hit), None
        )
        if first_detected is None:
            delays[scenario] = None
        else:
            minutes = (first_detected - first_time).total_seconds() / 60
            delays[scenario] = minutes
            detected_delays.append(minutes)
    average_delay = (
        sum(detected_delays) / len(detected_delays) if detected_delays else None
    )
    return delays, average_delay


def evaluate_scenarios() -> list[EvaluationMetrics]:
    """Return model and baseline metrics for the bundled scenarios."""
    scenarios = _load_scenarios()
    normal_rows = scenarios["normal_week"]
    if len(normal_rows) < 2:
        raise RuntimeError(
            "At least two normal transactions are required for train/test evaluation"
        )
    split = max(1, int(len(normal_rows) * NORMAL_TRAIN_FRACTION))
    split = min(split, len(normal_rows) - 1)
    training = [item[0] for item in normal_rows[:split]]
    held_out_normal = normal_rows[split:]
    training_features = build_features(training)

    detector = NormalHistoryDetector().fit(training_features)
    test_rows: list[tuple[FeatureRow, bool]] = []
    for scenario, rows in scenarios.items():
        source = held_out_normal if scenario == "normal_week" else rows
        transactions = [item[0] for item in source]
        labels = [item[1] for item in source]
        features = build_features(transactions, history=training)
        for feature, is_fraud in zip(features, labels):
            feature["scenario"] = scenario
            feature["_datetime"] = _parse_datetime(str(feature["timestamp"]))
            test_rows.append((feature, is_fraud))

    model_results = [detector.score(features) for features, _ in test_rows]
    baseline_results = [rule_baseline(features) for features, _ in test_rows]
    metrics: list[EvaluationMetrics] = []
    for name, results in (
        ("Isolation Forest", model_results),
        ("Rule baseline", baseline_results),
    ):
        tp, fp, fn, false_alarms = _evaluate_predictions(
            test_rows, (result.flagged for result in results)
        )
        precision, recall = _metrics(tp, fp, fn)
        delays, average_delay = _detection_delays(
            test_rows, [result.flagged for result in results]
        )
        metrics.append(
            EvaluationMetrics(
                name=name,
                precision=precision,
                recall=recall,
                false_alarms=false_alarms,
                mean_detection_delay=average_delay,
                scenario_delays=delays,
            )
        )
    return metrics


def run_evaluation() -> None:
    """Train on normal history and print model/baseline test metrics."""
    for result in evaluate_scenarios():
        print(
            f"{result.name}: precision={result.precision:.3f}, "
            f"recall={result.recall:.3f}, false alarms={result.false_alarms}"
        )
        delay_text = (
            f"{result.mean_detection_delay:.1f} minutes"
            if result.mean_detection_delay is not None
            else "no fraud detected"
        )
        print(f"  mean detection delay: {delay_text}")
        for scenario, delay in sorted(result.scenario_delays.items()):
            scenario_delay = f"{delay:.1f} min" if delay is not None else "missed"
            print(f"  {scenario}: {scenario_delay}")


def _parse_datetime(value: str) -> datetime:
    """Parse an ISO timestamp for delay arithmetic."""
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (
        timestamp.replace(tzinfo=timezone.utc)
        if timestamp.tzinfo is None
        else timestamp
    )


if __name__ == "__main__":
    run_evaluation()
