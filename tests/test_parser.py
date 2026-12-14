"""Tests for parsing and storing generic transaction-alert emails."""

import logging
import sqlite3
import unittest
from pathlib import Path

from app.parser import ParsedTransaction, parse_email, store_email
from data.generate import generate_scenarios


class ParserTests(unittest.TestCase):
    SAMPLES = (
        (
            "A debit of INR 125 was recorded for local grocer at "
            "2026-01-05T09:00:00+00:00. Account ending in 1234.",
            125.0,
            "debit",
            "local grocer",
            "1234",
        ),
        (
            "INR 1,250.50 was debited to Corner Shop on "
            "14/12/2026 08:15; A/C ending 5678.",
            1250.50,
            "debit",
            "Corner Shop",
            "5678",
        ),
        (
            "Rs. 4,500.75 credited from monthly pension at "
            "05-01-2026 09:00:00. Account number: XXXX9876.",
            4500.75,
            "credit",
            "monthly pension",
            "9876",
        ),
        (
            "Payment of ₹80 was debited for Pharmacy at "
            "5 Jan 2026 10:30. Acct last 4: 4321.",
            80.0,
            "debit",
            "Pharmacy",
            "4321",
        ),
        (
            "INR 650.25 credited from Family Contact on "
            "2026-02-01 11:20:30. Account no. 1111.",
            650.25,
            "credit",
            "Family Contact",
            "1111",
        ),
        (
            "Transfer debit: 250 INR to Neighborhood Market at "
            "2026-01-06T14:12:30Z. Account: **2222.",
            250.0,
            "debit",
            "Neighborhood Market",
            "2222",
        ),
        (
            "Receiver: Utility Provider; debit INR 999 at "
            "06/01/2026 18:45; A/C: 3333.",
            999.0,
            "debit",
            "Utility Provider",
            "3333",
        ),
        (
            "A credit of INR 18,000 was recorded for monthly pension at "
            "2026-01-05 09:00:00. Account ending in 4444.",
            18000.0,
            "credit",
            "monthly pension",
            "4444",
        ),
        (
            "INR 75 debited to Milk Shop on 07-01-2026 07:10; "
            "Recipient: Milk Shop; Account ending 5555.",
            75.0,
            "debit",
            "Milk Shop",
            "5555",
        ),
        (
            "Alert: 90 INR debit for Market at 8 January 2026 12:00. "
            "Account ending 6666.",
            90.0,
            "debit",
            "Market",
            "6666",
        ),
    )

    def test_parses_ten_supported_email_formats(self):
        for index, (body, amount, direction, receiver, account_last4) in enumerate(
            self.SAMPLES
        ):
            with self.subTest(sample=index + 1):
                parsed = parse_email({"subject": "Generic activity alert", "body": body})

                self.assertIsInstance(parsed, ParsedTransaction)
                self.assertEqual(parsed.amount, amount)
                self.assertEqual(parsed.direction, direction)
                self.assertEqual(parsed.receiver, receiver)
                self.assertEqual(parsed.account_last4, account_last4)
                self.assertTrue(parsed.timestamp)

    def test_parses_generated_synthetic_alerts(self):
        for rows in generate_scenarios(seed=42).values():
            for email, _label in rows:
                with self.subTest(transaction_id=email["transaction_id"]):
                    parsed = parse_email(email)

                    self.assertIsInstance(parsed, ParsedTransaction)
                    self.assertEqual(parsed.account_last4, "1234")

    def test_unparseable_email_is_logged_and_skipped(self):
        with self.assertLogs("app.parser", level=logging.WARNING) as captured:
            result = parse_email({"subject": "No transaction details", "body": "Hello."})

        self.assertIsNone(result)
        self.assertIn("Skipping unparseable alert email", captured.output[0])

    def test_malformed_amount_is_logged_and_skipped(self):
        email = {
            "subject": "Generic activity alert",
            "body": (
                "INR 1,2 debit to Shop at 2026-01-05T09:00:00. "
                "Account ending 1234."
            ),
        }
        with self.assertLogs("app.parser", level=logging.WARNING) as captured:
            result = parse_email(email)

        self.assertIsNone(result)
        self.assertIn("missing fields: amount", captured.output[0])

    def test_storage_persists_only_extracted_fields(self):
        schema = Path(__file__).parents[1] / "app" / "schema.sql"
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.executescript(schema.read_text(encoding="utf-8"))
        body, amount, direction, receiver, account_last4 = self.SAMPLES[0]
        email = {
            "subject": "Generic activity alert",
            "body": body,
            "timestamp": "2026-01-05T09:00:00+00:00",
        }

        transaction_id = store_email(email, database)

        self.assertIsNotNone(transaction_id)
        columns = {
            row[1]
            for row in database.execute("PRAGMA table_info(transactions)")
        }
        self.assertNotIn("body", columns)
        self.assertEqual(
            database.execute(
                """
                SELECT amount, direction, receiver, account_last4
                FROM transactions WHERE id = ?
                """,
                (transaction_id,),
            ).fetchone(),
            (amount, direction, receiver, account_last4),
        )
        self.assertNotIn(
            body,
            " ".join(
                str(value)
                for row in database.execute(
                    "SELECT * FROM transactions"
                )
                for value in row
            ),
        )


if __name__ == "__main__":
    unittest.main()
