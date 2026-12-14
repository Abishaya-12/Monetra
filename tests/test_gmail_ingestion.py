"""Tests for private, optional Gmail ingestion."""

import base64
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from app import create_app
from app.gmail_ingestion import GmailIngestionService


class _Call:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class _Messages:
    def __init__(self, body):
        self.body = body

    def list(self, **_kwargs):
        return _Call({"messages": [{"id": "gmail-message-id"}]})

    def get(self, **_kwargs):
        return _Call(self.body)


class _Users:
    def __init__(self, body):
        self._messages = _Messages(body)

    def messages(self):
        return self._messages


class _GmailService:
    def __init__(self, body):
        self._users = _Users(body)

    def users(self):
        return self._users


class GmailIngestionTests(unittest.TestCase):
    def test_poll_stores_extracted_fields_but_never_the_email_body(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "gmail.sqlite"
            create_app({"TESTING": True, "DATABASE": str(database_path)})
            raw_body = (
                "INR 125 was debited to Local Grocer on 2026-01-05T09:00:00Z. "
                "Account ending in 1234. private-body-marker"
            )
            encoded_body = base64.urlsafe_b64encode(
                raw_body.encode("utf-8")
            ).decode("ascii").rstrip("=")
            gmail_message = {
                "internalDate": "1767603600000",
                "payload": {
                    "mimeType": "multipart/alternative",
                    "headers": [
                        {"name": "Subject", "value": "Transaction alert"},
                    ],
                    "parts": [
                        {
                            "mimeType": "text/plain",
                            "body": {"data": encoded_body},
                        },
                        {
                            "mimeType": "text/html",
                            "body": {
                                "data": base64.urlsafe_b64encode(
                                    b"<p>ignored html</p>"
                                ).decode("ascii")
                            },
                        },
                    ],
                },
            }
            service = GmailIngestionService(
                str(database_path), "unused-token.json"
            )
            gmail = _GmailService(gmail_message)

            self.assertEqual(service.poll_once(gmail), 1)
            self.assertEqual(service.poll_once(gmail), 0)

            with closing(sqlite3.connect(database_path)) as database:
                transaction = database.execute(
                    """
                    SELECT amount, direction, receiver, account_last4
                    FROM transactions
                    """
                ).fetchone()
                persisted_values = " ".join(
                    str(value)
                    for table in ("transactions", "gmail_processed_messages")
                    for row in database.execute(f"SELECT * FROM {table}")
                    for value in row
                )
                transaction_columns = {
                    row[1] for row in database.execute("PRAGMA table_info(transactions)")
                }

            self.assertEqual(transaction, (125.0, "debit", "Local Grocer", "1234"))
            self.assertNotIn(raw_body, persisted_values)
            self.assertNotIn("private-body-marker", persisted_values)
            self.assertNotIn("body", transaction_columns)


if __name__ == "__main__":
    unittest.main()
