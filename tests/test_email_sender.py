"""Tests for transactional email providers."""

import io
import json
import unittest
from urllib.error import HTTPError
from unittest.mock import MagicMock, patch

from app.email_sender import (
    BrevoEmailSender,
    ConsoleEmailSender,
    SmtpEmailSender,
    create_email_sender,
)


class BrevoEmailSenderTests(unittest.TestCase):
    def test_sends_verification_using_brevo_api(self):
        response = MagicMock()
        response.status = 201
        response.read.return_value = b""
        response.__enter__.return_value = response
        sender = BrevoEmailSender("test-api-key", "noreply@example.com")

        with patch("app.email_sender.urlopen", return_value=response) as urlopen:
            sender.send_verification(
                "person@example.com",
                "https://example.com/verify/one-time-token",
            )

        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url, "https://api.brevo.com/v3/smtp/email"
        )
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 10)
        headers = {
            name.lower(): value for name, value in request.header_items()
        }
        self.assertEqual(headers["api-key"], "test-api-key")
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(
            json.loads(request.data),
            {
                "sender": {
                    "name": "SilverShield",
                    "email": "noreply@example.com",
                },
                "to": [{"email": "person@example.com"}],
                "subject": "Verify your SilverShield email",
                "textContent": (
                    "Use this link to verify your SilverShield account. "
                    "It expires in 24 hours and can only be used once:\n\n"
                    "https://example.com/verify/one-time-token\n"
                ),
            },
        )

    def test_non_success_status_is_logged_and_raises_clear_error(self):
        response = MagicMock()
        response.status = 429
        response.read.return_value = b""
        response.__enter__.return_value = response
        sender = BrevoEmailSender("test-api-key", "noreply@example.com")

        with (
            patch("app.email_sender.urlopen", return_value=response),
            self.assertLogs("app.email_sender", level="ERROR") as captured,
        ):
            with self.assertRaisesRegex(
                RuntimeError, "Brevo email delivery failed with HTTP status 429"
            ):
                sender.send_verification(
                    "person@example.com", "https://example.com/verify/token"
                )

        self.assertIn("429", captured.output[0])

    def test_http_error_is_logged_and_raises_clear_error(self):
        sender = BrevoEmailSender("test-api-key", "noreply@example.com")
        error = HTTPError(
            sender.endpoint,
            401,
            "Unauthorized",
            hdrs=None,
            fp=io.BytesIO(b""),
        )

        with (
            patch("app.email_sender.urlopen", side_effect=error),
            self.assertLogs("app.email_sender", level="ERROR") as captured,
        ):
            with self.assertRaisesRegex(
                RuntimeError, "Brevo email delivery failed with HTTP status 401"
            ):
                sender.send_verification(
                    "person@example.com", "https://example.com/verify/token"
                )

        self.assertIn("401", captured.output[0])


class EmailSenderFactoryTests(unittest.TestCase):
    def test_brevo_takes_precedence_over_smtp(self):
        sender = create_email_sender(
            {
                "BREVO_API_KEY": "test-api-key",
                "EMAIL_FROM": "noreply@example.com",
                "SMTP_HOST": "smtp.example.com",
                "SMTP_FROM_EMAIL": "smtp@example.com",
            }
        )

        self.assertIsInstance(sender, BrevoEmailSender)

    def test_smtp_is_used_when_brevo_is_not_configured(self):
        sender = create_email_sender(
            {
                "SMTP_HOST": "smtp.example.com",
                "SMTP_FROM_EMAIL": "smtp@example.com",
            }
        )

        self.assertIsInstance(sender, SmtpEmailSender)

    def test_console_is_used_when_no_provider_is_configured(self):
        self.assertIsInstance(create_email_sender({}), ConsoleEmailSender)

    def test_brevo_requires_email_from(self):
        with self.assertRaisesRegex(ValueError, "EMAIL_FROM is required"):
            create_email_sender({"BREVO_API_KEY": "test-api-key"})


if __name__ == "__main__":
    unittest.main()
