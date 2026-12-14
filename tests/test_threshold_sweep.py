"""Tests for the threshold experiment outputs."""

import csv
import tempfile
import unittest
from pathlib import Path

from experiments.threshold_sweep import THRESHOLDS, run_sweep


class ThresholdSweepTests(unittest.TestCase):
    def test_writes_all_requested_threshold_metrics_and_plot(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / "results.csv"
            plot_path = Path(temp_dir) / "curve.png"

            results = run_sweep(csv_path, plot_path)

            self.assertEqual([row["threshold"] for row in results], list(THRESHOLDS))
            with csv_path.open(newline="", encoding="utf-8") as file:
                rows = list(csv.DictReader(file))
            self.assertEqual(len(rows), 10)
            self.assertEqual(
                set(rows[0]),
                {
                    "threshold",
                    "precision",
                    "recall",
                    "f1",
                    "false_alarms_per_week",
                    "detection_delay_minutes",
                },
            )
            self.assertGreater(plot_path.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
