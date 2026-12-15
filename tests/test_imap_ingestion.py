"""Tests for private IMAP polling and the visible inbox workflow."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from app import create_app
from app.imap_ingestion import IMAPIngestionService
from tests.helpers import csrf_post


def _email_bytes(
    message_id,
    body,
    subtype="plain",
    subject="Account activity notice",
):
    message = EmailMessage()
    message["From"] = "Bank Alerts <alerts@example.com>"
    message["To"] = "owner@example.com"
    message["Date"] = "Mon, 05 Jan 2026 09:00:00 +0000"
    message["Subject"] = subject
    message["Message-ID"] = message_id
    message.set_content(body, subtype=subtype)
    return message.as_bytes()


class _FakeIMAP:
    def __init__(self, messages):
        self.messages = messages
        self.seen = []
        self.search_args = None

    def login(self, _username, _password):
        return "OK", [b"authenticated"]

    def select(self, _mailbox):
        return "OK", [b"4"]

    def uid(self, command, *args):
        if command == "search":
            self.search_args = args
            return "OK", [b"101 102 103 104"]
        if command == "fetch":
            return "OK", [(b"BODY[]", self.messages[args[0]])]
        if command == "store":
            self.seen.append(args[0])
            return "OK", [b"stored"]
        raise AssertionError(f"Unexpected IMAP command: {command}")

    def logout(self):
        return "BYE", [b"logged out"]


class IMAPIngestionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = Path(self.temp_dir.name) / "imap.sqlite"
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": str(self.database_path),
                "IMAP_ENABLED": False,
                "IMAP_USERNAME": "owner@example.com",
                "IMAP_PASSWORD": "app-password",
                "IMAP_FROM_FILTER": "alerts@example.com",
            }
        )
        with closing(sqlite3.connect(self.database_path)) as database:
            user = database.execute(
                """
                INSERT INTO users (
                    email, password_hash, email_verified_at, created_at
                ) VALUES (
                    'owner@example.com', 'unused-test-hash',
                    '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00'
                )
                """
            )
            self.user_id = int(user.lastrowid)
            database.commit()

        self.service = IMAPIngestionService(
            str(self.database_path),
            self.app.extensions["replay_manager"],
            username="owner@example.com",
            password="app-password",
            from_filter="alerts@example.com",
        )

    def test_poll_parses_plain_text_skips_unparseable_html_and_duplicates(self):
        good_body = (
            "INR 50000 was debited to New Electronics on "
            "2026-01-05T09:00:00Z. Account ending in 1234. private-body-marker"
        )
        good_email = _email_bytes(
            "<transaction-1@example.com>",
            good_body,
            subject="private-subject-marker",
        )
        messages = {
            b"101": good_email,
            b"102": _email_bytes("<unparseable@example.com>", "Your account is active."),
            b"103": good_email,
            b"104": _email_bytes(
                "<html-only@example.com>",
                "<p>INR 900 debited to Hidden Shop on 2026-01-05. Account ending in 1234</p>",
                subtype="html",
            ),
        }
        mailbox = _FakeIMAP(messages)
        with (
            patch("app.imap_ingestion.imaplib.IMAP4_SSL", return_value=mailbox),
            patch("app.alerts.Timer") as timer,
        ):
            timer.return_value.start.return_value = None
            stored = self.service.poll_once(user_id=self.user_id)
            duplicate_poll = self.service.poll_once(user_id=self.user_id)

        self.assertEqual(stored, 1)
        self.assertEqual(duplicate_poll, 0)
        self.assertEqual(mailbox.search_args[:2], (None, "UNSEEN"))
        self.assertEqual(mailbox.search_args[2:], ("FROM", '"alerts@example.com"'))
        self.assertEqual(mailbox.seen, [b"101", b"102", b"103", b"104"] * 2)

        with closing(sqlite3.connect(self.database_path)) as database:
            transactions = database.execute(
                """
                SELECT user_id, amount, direction, receiver, risk_score, scenario
                FROM transactions
                """
            ).fetchall()
            inbox_rows = database.execute(
                """
                SELECT message_id, parse_status, sender
                FROM inbox_messages ORDER BY message_id
                """
            ).fetchall()
            alert_count = database.execute(
                "SELECT COUNT(*) FROM alerts"
            ).fetchone()[0]
            last_checked = database.execute(
                "SELECT last_checked_at FROM imap_sync_state WHERE user_id = ?",
                (self.user_id,),
            ).fetchone()[0]
            persisted = " ".join(
                str(value)
                for table in ("transactions", "inbox_messages")
                for row in database.execute(f"SELECT * FROM {table}")
                for value in row
            )

        self.assertEqual(len(transactions), 1)
        self.assertEqual(transactions[0][:4], (
            self.user_id, 50000.0, "debit", "New Electronics"
        ))
        self.assertEqual(transactions[0][4:], (1.0, "inbox"))
        self.assertEqual(
            inbox_rows,
            [
                ("<html-only@example.com>", "unparsed", "alerts@example.com"),
                ("<transaction-1@example.com>", "parsed", "alerts@example.com"),
                ("<unparseable@example.com>", "unparsed", "alerts@example.com"),
            ],
        )
        self.assertEqual(alert_count, 1)
        self.assertTrue(last_checked)
        self.assertNotIn("private-body-marker", persisted)
        self.assertNotIn("private-subject-marker", persisted)
        self.assertNotIn(good_body, persisted)

    def test_owner_must_match_configured_imap_username(self):
        with self.assertRaisesRegex(RuntimeError, "must match"):
            self.service.poll_once(user_id=self.user_id + 1)

    def test_inbox_page_paste_path_scores_and_discards_email_text(self):
        client = self.app.test_client()
        with client.session_transaction() as user_session:
            user_session["user_id"] = self.user_id

        page = client.get("/inbox")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Check inbox now", page.data)
        self.assertIn(b"Paste an alert email", page.data)
        self.assertIn(b"Last checked: Never", page.data)

        with patch("app.alerts.Timer") as timer:
            timer.return_value.start.return_value = None
            response = csrf_post(
                client,
                "/inbox",
                data={
                    "action": "paste",
                    "subject": "Bank activity",
                    "email_text": (
                        "INR 50000 was debited to New Electronics on "
                        "2026-01-05T09:00:00Z. Account ending in 1234. "
                        "paste-private-marker"
                    ),
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Suspicious", response.data)
        self.assertIn(b"50000.00", response.data)
        with closing(sqlite3.connect(self.database_path)) as database:
            rows = database.execute(
                """
                SELECT i.sender, i.parse_status, t.amount, t.scenario
                FROM inbox_messages i
                JOIN transactions t ON t.id = i.transaction_id
                WHERE i.user_id = ?
                """,
                (self.user_id,),
            ).fetchall()
            persisted = " ".join(
                str(value)
                for table in ("transactions", "inbox_messages")
                for row in database.execute(f"SELECT * FROM {table}")
                for value in row
            )
        self.assertEqual(rows, [("Pasted manually", "parsed", 50000.0, "inbox")])
        self.assertNotIn("paste-private-marker", persisted)

    def test_inbox_requires_login(self):
        response = self.app.test_client().get("/inbox")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_create_app_starts_imap_worker_when_enabled(self):
        database_path = self.database_path.parent / "imap-worker.sqlite"
        with patch("app.imap_ingestion.IMAPIngestionWorker.start") as start:
            app = create_app(
                {
                    "TESTING": True,
                    "DEBUG": False,
                    "DATABASE": str(database_path),
                    "IMAP_ENABLED": True,
                    "IMAP_USERNAME": "owner@example.com",
                    "IMAP_PASSWORD": "app-password",
                }
            )

        self.assertIn("imap_ingestion_worker", app.extensions)
        start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
