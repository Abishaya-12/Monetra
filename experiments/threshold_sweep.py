"""Evaluate Isolation Forest thresholds and save a CSV plus precision-recall plot."""

import argparse
import csv
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.detector import NormalHistoryDetector
from app.features import FeatureRow, build_features
from evaluate import NORMAL_TRAIN_FRACTION, _load_scenarios, _parse_datetime

SCENARIOS = ("normal_week", "slow_drain", "shock_transfer")
THRESHOLDS = tuple(round(0.5 + index * 0.05, 2) for index in range(10))
DEFAULT_CSV = PROJECT_ROOT / "docs" / "threshold_sweep.csv"
DEFAULT_PLOT = PROJECT_ROOT / "docs" / "threshold_curve.png"


def _evaluation_rows() -> tuple[list[FeatureRow], list[tuple[FeatureRow, bool]]]:
    scenarios = _load_scenarios()
    normal_rows = scenarios["normal_week"]
    split = max(1, int(len(normal_rows) * NORMAL_TRAIN_FRACTION))
    split = min(split, len(normal_rows) - 1)
    training = [item[0] for item in normal_rows[:split]]
    training_features = build_features(training)

    evaluation: list[tuple[FeatureRow, bool]] = []
    for scenario in SCENARIOS:
        rows = normal_rows[split:] if scenario == "normal_week" else scenarios[scenario]
        transactions = [item[0] for item in rows]
        features = build_features(transactions, history=training)
        for feature, (_transaction, is_fraud) in zip(features, rows):
            feature["scenario"] = scenario
            feature["_datetime"] = _parse_datetime(str(feature["timestamp"]))
            evaluation.append((feature, is_fraud))
    return training_features, evaluation


def _score_threshold(
    threshold: float,
    training_features: list[FeatureRow],
    rows: list[tuple[FeatureRow, bool]],
) -> dict[str, float | None]:
    detector = NormalHistoryDetector(risk_threshold=threshold).fit(training_features)
    detections = [detector.score(features) for features, _ in rows]
    tp = fp = fn = normal_false_alarms = 0
    fraud_by_scenario: dict[str, list[tuple[FeatureRow, bool]]] = {}
    normal_times = [
        features["_datetime"]
        for features, is_fraud in rows
        if not is_fraud and features["scenario"] == "normal_week"
    ]

    for (features, is_fraud), detection in zip(rows, detections):
        if is_fraud and detection.flagged:
            tp += 1
        elif is_fraud:
            fn += 1
        elif detection.flagged:
            fp += 1
            if features["scenario"] == "normal_week":
                normal_false_alarms += 1
        if is_fraud:
            scenario = str(features["scenario"])
            fraud_by_scenario.setdefault(scenario, []).append(
                (features, detection.flagged)
            )

    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0

    delays = []
    for events in fraud_by_scenario.values():
        events.sort(key=lambda item: item[0]["_datetime"])
        first_time = events[0][0]["_datetime"]
        detection_time = next(
            (features["_datetime"] for features, flagged in events if flagged),
            None,
        )
        if detection_time is not None:
            delays.append((detection_time - first_time).total_seconds() / 60)
    mean_delay = sum(delays) / len(delays) if delays else None

    exposure_weeks = 1 / 7
    if len(normal_times) > 1:
        observed_weeks = (
            max(normal_times) - min(normal_times)
        ).total_seconds() / (7 * 24 * 60 * 60)
        exposure_weeks = max(observed_weeks, exposure_weeks)

    return {
        "threshold": threshold,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "false_alarms_per_week": normal_false_alarms / exposure_weeks,
        "detection_delay_minutes": mean_delay,
    }


def run_sweep(csv_path: Path = DEFAULT_CSV, plot_path: Path = DEFAULT_PLOT):
    """Run all thresholds and persist the tabular and graphical results."""
    training_features, rows = _evaluation_rows()
    results = [
        _score_threshold(threshold, training_features, rows)
        for threshold in THRESHOLDS
    ]
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=results[0].keys())
        writer.writeheader()
        writer.writerows(results)

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plot_path.parent.mkdir(parents=True, exist_ok=True)
    recall = [float(result["recall"]) for result in results]
    precision = [float(result["precision"]) for result in results]
    figure, axis = plt.subplots(figsize=(7, 5))
    axis.plot(recall, precision, marker="o")
    for result in results:
        axis.annotate(
            f"{float(result['threshold']):.2f}",
            (float(result["recall"]), float(result["precision"])),
            xytext=(5, 5),
            textcoords="offset points",
        )
    axis.set(
        xlabel="Recall",
        ylabel="Precision",
        title="Isolation Forest precision-recall by risk threshold",
        xlim=(0, 1.02),
        ylim=(0, 1.02),
    )
    axis.grid(True, alpha=0.3)
    figure.tight_layout()
    figure.savefig(plot_path, dpi=160)
    plt.close(figure)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--plot", type=Path, default=DEFAULT_PLOT)
    args = parser.parse_args()
    results = run_sweep(args.csv, args.plot)
    print(f"Wrote {len(results)} threshold rows to {args.csv}")
    print(f"Saved precision-recall plot to {args.plot}")


if __name__ == "__main__":
    main()
