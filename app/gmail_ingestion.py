"""Optional read-only Gmail polling that stores parsed transaction fields only."""

import base64
import logging
import sqlite3
import threading
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .parser import parse_email, store_parsed_transaction

logger = logging.getLogger(__name__)
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"


def _decode_part_data(value: str) -> str:
    padded = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(padded).decode("utf-8", errors="replace")


def _plain_text(payload: Mapping[str, object]) -> str:
    """Extract only text/plain MIME bodies, ignoring attachments and HTML."""
    mime_type = payload.get("mimeType")
    body = payload.get("body")
    if mime_type == "text/plain" and isinstance(body, Mapping):
        data = body.get("data")
        return _decode_part_data(data) if isinstance(data, str) else ""

    parts = payload.get("parts")
    if not isinstance(parts, list):
        return ""
    return "\n".join(
        _plain_text(part) for part in parts if isinstance(part, Mapping)
    )


def _minimal_email(message: Mapping[str, object]) -> dict[str, str]:
    """Reduce Gmail API data to the three fields the transaction parser needs."""
    payload = message.get("payload")
    if not isinstance(payload, Mapping):
        return {"subject": "", "body": "", "timestamp": ""}

    headers = payload.get("headers")
    header_values: dict[str, str] = {}
    if isinstance(headers, list):
        header_values = {
            str(header.get("name", "")).lower(): str(header.get("value", ""))
            for header in headers
            if isinstance(header, Mapping)
        }
    internal_date = message.get("internalDate")
    if isinstance(internal_date, str) and internal_date.isdigit():
        timestamp = datetime.fromtimestamp(
            int(internal_date) / 1000, tz=timezone.utc
        ).isoformat(timespec="seconds")
    else:
        timestamp = header_values.get("date", "")
    return {
        "subject": header_values.get("subject", ""),
        "body": _plain_text(payload),
        "timestamp": timestamp,
    }


class GmailIngestionService:
    """Fetch unread/new Gmail messages and retain only parsed transactions."""

    def __init__(
        self,
        database_path: str,
        token_file: str,
        query: str = "newer_than:1d",
    ) -> None:
        self.database_path = database_path
        self.token_file = Path(token_file)
        self.query = query

    def poll_once(self, gmail_service: Any | None = None) -> int:
        """Poll once and return the number of parsed transactions stored."""
        service = gmail_service or self._gmail_service()
        response = (
            service.users()
            .messages()
            .list(userId="me", q=self.query, maxResults=50)
            .execute()
        )
        references = response.get("messages", [])
        if not isinstance(references, list):
            raise RuntimeError("Gmail returned an invalid message list")

        stored_count = 0
        with closing(sqlite3.connect(self.database_path)) as database:
            for reference in references:
                if not isinstance(reference, Mapping):
                    continue
                message_id = reference.get("id")
                if not isinstance(message_id, str) or not message_id:
                    continue
                exists = database.execute(
                    "SELECT 1 FROM gmail_processed_messages WHERE message_id = ?",
                    (message_id,),
                ).fetchone()
                if exists:
                    continue

                message = (
                    service.users()
                    .messages()
                    .get(userId="me", id=message_id, format="full")
                    .execute()
                )
                email = _minimal_email(message)
                transaction = parse_email(email)
                email.clear()
                del email, message
                transaction_id = (
                    store_parsed_transaction(transaction, database)
                    if transaction is not None
                    else None
                )
                database.execute(
                    """
                    INSERT INTO gmail_processed_messages (message_id, processed_at)
                    VALUES (?, ?)
                    """,
                    (message_id, datetime.now(timezone.utc).isoformat(timespec="seconds")),
                )
                database.commit()
                if transaction_id is not None:
                    stored_count += 1
        return stored_count

    def _gmail_service(self) -> Any:
        """Load an already-authorized read-only Gmail API client."""
        try:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build
        except ImportError as error:
            raise RuntimeError(
                "Install the optional Gmail dependencies before enabling ingestion"
            ) from error

        if not self.token_file.is_file():
            raise RuntimeError(
                "Authorize Gmail first with python -m app.gmail_ingestion"
            )
        credentials = Credentials.from_authorized_user_file(
            str(self.token_file), [GMAIL_READONLY_SCOPE]
        )
        if credentials.expired and credentials.refresh_token:
            credentials.refresh(Request())
            self.token_file.write_text(credentials.to_json(), encoding="utf-8")
        if not credentials.valid:
            raise RuntimeError("Gmail authorization is no longer valid")
        return build("gmail", "v1", credentials=credentials, cache_discovery=False)


class GmailIngestionWorker:
    """Run Gmail polling in a stoppable background thread."""

    def __init__(
        self,
        service: GmailIngestionService,
        poll_interval_seconds: float = 60,
    ) -> None:
        if poll_interval_seconds <= 0:
            raise ValueError("Gmail poll interval must be positive")
        self.service = service
        self.poll_interval_seconds = poll_interval_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="gmail-ingestion", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.poll_interval_seconds + 1)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.service.poll_once()
            except Exception as error:
                logger.error(
                    "Gmail polling failed (%s); message content was not logged",
                    type(error).__name__,
                )
            self._stop.wait(self.poll_interval_seconds)


def authorize_gmail(credentials_file: str, token_file: str) -> None:
    """Run the one-time local OAuth consent flow using read-only scope."""
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as error:
        raise RuntimeError(
            "Install the optional Gmail dependencies before authorizing"
        ) from error

    flow = InstalledAppFlow.from_client_secrets_file(
        credentials_file, scopes=[GMAIL_READONLY_SCOPE]
    )
    credentials = flow.run_local_server(port=0)
    destination = Path(token_file)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(credentials.to_json(), encoding="utf-8")


if __name__ == "__main__":
    import os

    from dotenv import load_dotenv

    load_dotenv(Path(__file__).parents[1] / ".env")
    authorize_gmail(
        os.environ.get("GMAIL_CREDENTIALS_FILE", "credentials.json"),
        os.environ.get("GMAIL_TOKEN_FILE", "token.json"),
    )
