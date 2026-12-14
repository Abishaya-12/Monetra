"""Tests for rolling features and transaction detectors."""

import unittest
from datetime import datetime, timedelta, timezone

from app.detector import Detection, NormalHistoryDetector, combine_detections, rule_baseline
from app.features import build_features


def _transaction(
    timestamp: datetime,
    amount: float,
    receiver: str = "regular shop",
    direction: str = "debit",
) -> dict[str, object]:
    """Create one test transaction record."""
    return {
        "timestamp": timestamp.isoformat(),
        "amount": amount,
        "direction": direction,
        "receiver": receiver,
    }


class FeatureTests(unittest.TestCase):
    def test_builds_rolling_window_features(self):
        start = datetime(2026, 1, 1, 10, tzinfo=timezone.utc)
        history = [
            _transaction(start - timedelta(hours=4), 100),
            _transaction(start - timedelta(hours=3), 200),
            _transaction(
                start - timedelta(hours=2), 100, "old receiver", direction="credit"
            ),
            _transaction(start - timedelta(minutes=30), 100),
            _transaction(start - timedelta(minutes=10), 200),
        ]
        current = _transaction(start, 250, "new shop")

        features = build_features([current], history=history)[0]

        self.assertEqual(features["count"], 3)
        self.assertEqual(features["total_amount"], 550)
        self.assertEqual(features["mean_gap_minutes"], 15)
        self.assertEqual(features["min_gap_minutes"], 10)
        self.assertEqual(features["new_receivers"], 1)
        self.assertEqual(features["hour"], 10)
        self.assertEqual(features["amount_zscore"], 2)
        self.assertTrue(features["is_new_receiver"])

    def test_excludes_events_older_than_60_minutes(self):
        current_time = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        transactions = [
            _transaction(current_time - timedelta(minutes=61), 50, "old"),
            _transaction(current_time - timedelta(minutes=60), 10, "new"),
            _transaction(current_time, 20, "new"),
        ]

        first, second, current = build_features(transactions)

        self.assertEqual(first["count"], 1)
        self.assertEqual(second["count"], 2)
        self.assertEqual(current["count"], 2)
        self.assertEqual(current["tiny_debit_count"], 1)

    def test_rule_baseline_triggers_both_rules_at_defined_boundaries(self):
        start = datetime(2026, 1, 1, 10, tzinfo=timezone.utc)
        drain = [
            _transaction(start + timedelta(minutes=5 * index), 5, "new receiver")
            for index in range(9)
        ]
        drain_features = build_features(drain)
        self.assertFalse(rule_baseline(drain_features[7]).flagged)
        drain_result = rule_baseline(drain_features[8])
        self.assertTrue(drain_result.flagged)
        self.assertEqual(drain_result.risk_score, 1)
        self.assertEqual(drain_result.reason, "9 tiny debits in 1 hour")

        shock = _transaction(start, 25_000, "new receiver")
        shock_features = build_features([shock])[0]
        self.assertTrue(rule_baseline(shock_features).flagged)

        known_receiver_history = [
            _transaction(start - timedelta(days=1), 100, "known receiver")
        ]
        known_shock = _transaction(start, 25_000, "known receiver")
        self.assertFalse(
            rule_baseline(
                build_features([known_shock], history=known_receiver_history)[0]
            ).flagged
        )

    def test_model_fits_normal_history_and_returns_bounded_score(self):
        start = datetime(2026, 1, 1, 9, tzinfo=timezone.utc)
        normal = [
            _transaction(
                start + timedelta(days=index),
                100 + 10 * index,
                f"receiver {index % 2}",
            )
            for index in range(12)
        ]
        normal_features = build_features(normal)
        detector = NormalHistoryDetector().fit(normal_features)

        result = detector.score(normal_features[-1])

        self.assertGreaterEqual(result.risk_score, 0)
        self.assertLessEqual(result.risk_score, 1)
        self.assertTrue(result.reason)

    def test_hybrid_combines_maximum_risk_and_either_flag(self):
        model = Detection(0.35, "Model reason", False)
        rules = Detection(1.0, "Rule reason", True)

        result = combine_detections(model, rules)

        self.assertEqual(result.risk_score, 1.0)
        self.assertTrue(result.flagged)
        self.assertEqual(result.reason, "Rule reason")


if __name__ == "__main__":
    unittest.main()
