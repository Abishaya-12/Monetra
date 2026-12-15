"""Email delivery providers for account verification."""

import json
import logging
import smtplib
import ssl
from abc import ABC, abstractmethod
from collections.abc import Mapping
from email.message import EmailMessage
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)


class EmailSender(ABC):
    """Interface for sending account verification links."""

    @abstractmethod
    def send_verification(self, email: str, verification_url: str) -> None:
        """Send a verification link to an account email address."""


class ConsoleEmailSender(EmailSender):
    """Print verification links for local development and tests."""

    def send_verification(self, email: str, verification_url: str) -> None:
        print(
            f"SilverShield verification link for {email}: {verification_url}",
            flush=True,
        )


class UnconfiguredEmailSender(EmailSender):
    """Reject verification delivery when production SMTP is not configured."""

    def send_verification(self, email: str, verification_url: str) -> None:
        raise RuntimeError("Email delivery is not configured")


class BrevoEmailSender(EmailSender):
    """Send verification emails through Brevo's transactional email API."""

    endpoint = "https://api.brevo.com/v3/smtp/email"

    def __init__(
        self,
        api_key: str,
        from_email: str,
        timeout_seconds: float = 10,
    ) -> None:
        if not api_key.strip():
            raise ValueError("BREVO_API_KEY is required")
        if not from_email.strip():
            raise ValueError("EMAIL_FROM is required when BREVO_API_KEY is set")
        if timeout_seconds <= 0:
            raise ValueError("Brevo timeout must be positive")
        self.api_key = api_key
        self.from_email = from_email
        self.timeout_seconds = timeout_seconds

    def send_verification(self, email: str, verification_url: str) -> None:
        message = {
            "sender": {"name": "SilverShield", "email": self.from_email},
            "to": [{"email": email}],
            "subject": "Verify your SilverShield email",
            "textContent": (
                "Use this link to verify your SilverShield account. "
                "It expires in 24 hours and can only be used once:\n\n"
                f"{verification_url}\n"
            ),
        }
        request = Request(
            self.endpoint,
            data=json.dumps(message).encode("utf-8"),
            headers={
                "api-key": self.api_key,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                status = response.status
                response.read()
        except HTTPError as error:
            logger.error("Brevo email API returned HTTP status %s", error.code)
            raise RuntimeError(
                f"Brevo email delivery failed with HTTP status {error.code}"
            ) from error
        except (OSError, TimeoutError, URLError) as error:
            logger.exception("Could not send SilverShield verification email via Brevo")
            raise RuntimeError("Brevo email delivery failed") from error

        if not 200 <= status < 300:
            logger.error("Brevo email API returned HTTP status %s", status)
            raise RuntimeError(
                f"Brevo email delivery failed with HTTP status {status}"
            )


class SmtpEmailSender(EmailSender):
    """Send verification links through an SMTP server."""

    def __init__(
        self,
        host: str,
        port: int,
        from_email: str,
        username: str = "",
        password: str = "",
        use_tls: bool = True,
        timeout_seconds: float = 10,
    ) -> None:
        if not host.strip() or not from_email.strip():
            raise ValueError("SMTP_HOST and SMTP_FROM_EMAIL are required")
        if port < 1:
            raise ValueError("SMTP_PORT must be positive")
        if bool(username) != bool(password):
            raise ValueError("SMTP_USERNAME and SMTP_PASSWORD must be set together")
        if timeout_seconds <= 0:
            raise ValueError("SMTP timeout must be positive")
        self.host = host
        self.port = port
        self.from_email = from_email
        self.username = username
        self.password = password
        self.use_tls = use_tls
        self.timeout_seconds = timeout_seconds

    def send_verification(self, email: str, verification_url: str) -> None:
        message = EmailMessage()
        message["Subject"] = "Verify your SilverShield email"
        message["From"] = self.from_email
        message["To"] = email
        message.set_content(
            "Use this link to verify your SilverShield account. "
            "It expires in 24 hours and can only be used once:\n\n"
            f"{verification_url}\n"
        )
        try:
            with smtplib.SMTP(
                self.host, self.port, timeout=self.timeout_seconds
            ) as server:
                if self.use_tls:
                    server.starttls(context=ssl.create_default_context())
                if self.username:
                    server.login(self.username, self.password)
                server.send_message(message)
        except (OSError, smtplib.SMTPException) as error:
            logger.exception(
                "Could not send SilverShield verification email to %s via %s: %s",
                email,
                self.host,
                error,
            )
            raise RuntimeError("Verification email delivery failed") from error


def create_email_sender(config: Mapping[str, object]) -> EmailSender:
    """Prefer Brevo, then SMTP, and use the console when neither is configured."""
    brevo_api_key = str(config.get("BREVO_API_KEY") or "").strip()
    email_from = str(config.get("EMAIL_FROM") or "").strip()
    host = str(config.get("SMTP_HOST") or "").strip()
    username = str(config.get("SMTP_USERNAME") or "")
    password = str(config.get("SMTP_PASSWORD") or "")
    from_email = str(config.get("SMTP_FROM_EMAIL") or "").strip()
    if brevo_api_key:
        return BrevoEmailSender(brevo_api_key, email_from)
    if not host:
        if username or password or from_email:
            raise ValueError(
                "SMTP_HOST is required when SMTP credentials or sender are configured"
            )
        return ConsoleEmailSender()

    return SmtpEmailSender(
        host=host,
        port=int(config.get("SMTP_PORT", 587)),
        from_email=from_email,
        username=username,
        password=password,
        use_tls=bool(config.get("SMTP_USE_TLS", True)),
    )
