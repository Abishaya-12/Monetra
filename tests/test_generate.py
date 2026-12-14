"""Tests for synthetic scenario generation."""

import csv
import json
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.detector import rule_baseline
from app.features import build_features
from app.parser import parse_email
from data.generate import SCENARIOS, generate_scenarios, write_dataset


class GeneratorTests(unittest.TestCase):
    def test_generated_emails_match_labels_and_scenario_rules(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_dir = Path(temp_dir)
            write_dataset(output_dir, seed=7)

            with (output_dir / "labels.csv").open(
                newline="", encoding="utf-8"
            ) as labels_file:
                labels = list(csv.DictReader(labels_file))
            labels_by_id = {row["transaction_id"]: row for row in labels}

            self.assertEqual(
                set(SCENARIOS), {path.stem for path in output_dir.glob("*.json")}
            )
            self.assertEqual(len(labels), len(labels_by_id))
            self.assertEqual(
                {row["label"] for row in labels}, {"normal", "fraud"}
            )

            for scenario in SCENARIOS:
                emails = json.loads(
                    (output_dir / f"{scenario}.json").read_text(encoding="utf-8")
                )
                self.assertTrue(emails)
                for email in emails:
                    self.assertTrue(
                        {"transaction_id", "subject", "body", "timestamp"}
                        <= email.keys()
                    )
                    datetime.fromisoformat(email["timestamp"])
                    self.assertEqual(
                        labels_by_id[email["transaction_id"]]["label"],
                        "normal" if scenario == "normal_week" else "fraud",
                    )
                    self.assertEqual(
                        labels_by_id[email["transaction_id"]]["scenario"], scenario
                    )

            body_pattern = re.compile(
                r"A (credit|debit) of INR ([\d,]+) was recorded for (.+) "
                r"at .+\. Account ending in \d{4}\. Reference: .+\."
            )
            transactions = {}
            for scenario in SCENARIOS:
                emails = json.loads(
                    (output_dir / f"{scenario}.json").read_text(encoding="utf-8")
                )
                transactions[scenario] = [
                    body_pattern.fullmatch(email["body"]).groups() for email in emails
                ]

            normal_transactions = transactions["normal_week"]
            routine_debits = [
                transaction
                for transaction in normal_transactions
                if transaction[0] == "debit"
            ]
            self.assertGreaterEqual(len(routine_debits), 8)
            self.assertLessEqual(len(routine_debits), 12)
            self.assertEqual(
                sum(transaction[0] == "credit" for transaction in normal_transactions),
                1,
            )
            self.assertLessEqual(
                len({transaction[2] for transaction in routine_debits}), 5
            )
            self.assertEqual(
                {transaction[2] for transaction in routine_debits},
                {
                    "local grocer",
                    "pharmacy",
                    "utility provider",
                    "neighborhood market",
                    "family contact",
                },
            )
            self.assertTrue(
                all(
                    25 <= int(transaction[1].replace(",", "")) <= 800
                    for transaction in routine_debits
                )
            )

            drain_emails = json.loads(
                (output_dir / "slow_drain.json").read_text(encoding="utf-8")
            )
            drain_transactions = transactions["slow_drain"]
            self.assertEqual(len(drain_transactions), 24)
            self.assertTrue(
                all(
                    transaction[0] == "debit"
                    and 4 <= int(transaction[1].replace(",", "")) <= 10
                    and transaction[2] == "new receiver"
                    for transaction in drain_transactions
                )
            )
            drain_times = [
                datetime.fromisoformat(email["timestamp"]) for email in drain_emails
            ]
            self.assertTrue(
                all(
                    (right - left).total_seconds() == 5 * 60
                    for left, right in zip(drain_times, drain_times[1:])
                )
            )

            shock = transactions["shock_transfer"]
            self.assertEqual(len(shock), 1)
            self.assertEqual(shock[0][0], "debit")
            self.assertTrue(25_000 <= int(shock[0][1].replace(",", "")) <= 90_000)
            self.assertEqual(shock[0][2], "new receiver")
            shock_time = datetime.fromisoformat(
                json.loads(
                    (output_dir / "shock_transfer.json").read_text(
                        encoding="utf-8"
                    )
                )[0]["timestamp"]
            )
            self.assertLess(shock_time.hour, 6)

            novel = transactions["novel_pattern"]
            self.assertGreaterEqual(len(novel), 6)
            self.assertLessEqual(len(novel), 10)
            self.assertGreaterEqual(len({transaction[2] for transaction in novel}), 4)
            self.assertLessEqual(len({transaction[2] for transaction in novel}), 5)
            self.assertTrue(
                all(
                    transaction[0] == "debit"
                    and 800 <= int(transaction[1].replace(",", "")) <= 3_000
                    for transaction in novel
                )
            )
            novel_emails = json.loads(
                (output_dir / "novel_pattern.json").read_text(encoding="utf-8")
            )
            novel_records = []
            for email in novel_emails:
                parsed = parse_email(email)
                if parsed is None:
                    self.fail("Generated novel-pattern email could not be parsed")
                novel_records.append(
                    {
                        "timestamp": parsed.timestamp,
                        "amount": parsed.amount,
                        "direction": parsed.direction,
                        "receiver": parsed.receiver,
                    }
                )
                timestamp = datetime.fromisoformat(email["timestamp"])
                self.assertGreaterEqual(timestamp.hour, 1)
                self.assertLess(timestamp.hour, 4)
            self.assertFalse(
                any(
                    rule_baseline(row).flagged
                    for row in build_features(novel_records)
                )
            )

    def test_seed_produces_repeatable_scenario_values(self):
        first = generate_scenarios(seed=11)
        second = generate_scenarios(seed=11)
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
