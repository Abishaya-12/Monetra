"""Tests for threshold selection and hybrid detector evaluation."""

import io
import unittest
from contextlib import redirect_stdout

from app.detector import NormalHistoryDetector
from evaluate import RISK_THRESHOLDS, _evaluate_thresholds, run_evaluation


class EvaluationTests(unittest.TestCase):
    def test_selects_best_hybrid_f1_threshold_and_evaluates_novel_pattern(self):
        best_threshold, results_by_threshold = _evaluate_thresholds()

        self.assertEqual(set(results_by_threshold), set(RISK_THRESHOLDS))
        self.assertEqual(NormalHistoryDetector().risk_threshold, 0.8)
        self.assertIn(best_threshold, RISK_THRESHOLDS)
        selected_results = results_by_threshold[best_threshold]
        self.assertEqual(
            [result.name for result in selected_results],
            ["Isolation Forest", "Rules", "Hybrid"],
        )
        self.assertIsNone(
            selected_results[1].scenario_delays["novel_pattern"]
        )
        self.assertIsNotNone(
            selected_results[2].scenario_delays["novel_pattern"]
        )

    def test_cli_prints_thresholds_and_side_by_side_detector_metrics(self):
        output = io.StringIO()
        with redirect_stdout(output):
            run_evaluation()

        report = output.getvalue()
        self.assertIn("0.6: hybrid F1=", report)
        self.assertIn("0.7: hybrid F1=", report)
        self.assertIn("0.8: hybrid F1=", report)
        self.assertIn("Selected Isolation Forest risk_threshold:", report)
        self.assertIn("Isolation Forest", report)
        self.assertIn("Rules", report)
        self.assertIn("Hybrid", report)
        self.assertIn("False alarms", report)
        self.assertIn("novel_pattern:", report)


if __name__ == "__main__":
    unittest.main()
