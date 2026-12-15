"""IMAP polling that stores parsed bank-alert fields, never message text."""

import imaplib
import logging
import sqlite3
import threading
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from email import message_from_bytes, policy
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any
from uuid import uuid4

from .parser import parse_email, store_parsed_transaction
from .replay import ReplayManager, load_user_history

logger = logging.getLogger(__name__)


def _plain_text(part: Message, inside_attachment: bool = False) -> str:
    """Extract text/plain MIME parts, excluding HTML and attachments."""
    is_attachment = (
        inside_attachment
        or part.get_content_disposition() == "attachment"
        or part.get_filename() is not None
    )
    if is_attachment:
        return ""
    if part.is_multipart():
        children = part.get_payload()
        if not isinstance(children, list):
            return ""
        return "\n".join(
            _plain_text(child, is_attachment)
            for child in children
            if isinstance(child, Message)
        )
    if part.get_content_type() != "text/plain":
        return ""
    content = part.get_payload(decode=True)
    if content is None:
        payload = part.get_payload()
        return payload if isinstance(payload, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return content.decode(charset, errors="replace")
    except LookupError:
        return content.decode("utf-8", errors="replace")


def _received_at(message: Message) -> str:
    """Normalize the email Date header, falling back to the read time."""
    raw_date = str(message.get("Date", "")).strip()
    if raw_date:
        try:
            received = parsedate_to_datetime(raw_date)
            if received.tzinfo is None:
                received = received.replace(tzinfo=timezone.utc)
            return received.astimezone(timezone.utc).isoformat(timespec="seconds")
        except (TypeError, ValueError, OverflowError):
            pass
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class IMAPIngestionService:
    """Poll an IMAP inbox and score each newly parsed transaction."""

    def __init__(
        self,
        database_path: str,
        replay_manager: ReplayManager,
        host: str = "imap.gmail.com",
        username: str = "",
        password: str = "",
        from_filter: str = "",
        timeout_seconds: float = 30,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("IMAP timeout must be positive")
        if "\r" in from_filter or "\n" in from_filter:
            raise ValueError("IMAP_FROM_FILTER cannot contain line breaks")
        self.database_path = database_path
        self.replay_manager = replay_manager
        self.host = host.strip()
        self.username = username.strip()
        self.password = password.strip()
        self.from_filter = from_filter.strip()
        self.timeout_seconds = timeout_seconds
        self._poll_lock = threading.Lock()

    def poll_once(self, user_id: int | None = None) -> int:
        """Check UNSEEN messages once; return the number of parsed transactions."""
        if not self.host or not self.username or not self.password:
            raise RuntimeError(
                "Set IMAP_HOST, IMAP_USERNAME, and IMAP_PASSWORD to enable polling."
            )

        with self._poll_lock:
            owner_id = self._resolve_owner(user_id)
            try:
                return self._poll(owner_id)
            finally:
                self._record_last_checked(owner_id)

    def ingest_pasted_email(
        self, user_id: int, subject: str, body: str
    ) -> tuple[int | None, bool]:
        """Parse, score, and record a pasted email without retaining its text."""
        email_fields = {
            "subject": subject,
            "body": body,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        parsed = parse_email(email_fields)
        email_fields.clear()
        if parsed is None:
            received_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with closing(sqlite3.connect(self.database_path)) as database:
                database.execute(
                    """
                    INSERT INTO inbox_messages (
                        user_id, message_id, sender, received_at, processed_at,
                        parse_status
                    ) VALUES (?, ?, ?, ?, ?, 'unparsed')
                    """,
                    (
                        user_id,
                        f"paste:{uuid4().hex}",
                        "Pasted manually",
                        received_at,
                        received_at,
                    ),
                )
                database.commit()
            return None, False

        transaction = {
            "timestamp": parsed.timestamp,
            "amount": parsed.amount,
            "direction": parsed.direction,
            "receiver": parsed.receiver,
            "account_last4": parsed.account_last4,
        }
        received_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute("PRAGMA foreign_keys = ON")
            history = load_user_history(database, user_id)
            transaction_id = store_parsed_transaction(parsed, database)
            database.execute(
                """
                INSERT INTO inbox_messages (
                    user_id, message_id, sender, received_at, transaction_id,
                    processed_at, parse_status
                ) VALUES (?, ?, ?, ?, ?, ?, 'parsed')
                """,
                (
                    user_id,
                    f"paste:{uuid4().hex}",
                    "Pasted manually",
                    received_at,
                    transaction_id,
                    received_at,
                ),
            )
            transaction_id, detection = self.replay_manager.process_transaction(
                database,
                transaction,
                user_id,
                history,
                scenario="inbox",
                transaction_id=transaction_id,
            )
        return transaction_id, detection.flagged

    def _resolve_owner(self, requested_user_id: int | None) -> int:
        with closing(sqlite3.connect(self.database_path)) as database:
            if requested_user_id is None:
                row = database.execute(
                    """
                    SELECT id FROM users
                    WHERE email = ? COLLATE NOCASE
                      AND email_verified_at IS NOT NULL
                    """,
                    (self.username,),
                ).fetchone()
            else:
                row = database.execute(
                    """
                    SELECT id FROM users
                    WHERE id = ? AND email = ? COLLATE NOCASE
                      AND email_verified_at IS NOT NULL
                    """,
                    (requested_user_id, self.username),
                ).fetchone()
        if row is None:
            raise RuntimeError(
                "IMAP_USERNAME must match the email of a verified account."
            )
        return int(row[0])

    def _poll(self, user_id: int) -> int:
        mailbox = imaplib.IMAP4_SSL(
            self.host,
            timeout=self.timeout_seconds,
        )
        stored_count = 0
        try:
            status, _ = mailbox.login(self.username, self.password)
            if status != "OK":
                raise RuntimeError("IMAP authentication failed.")
            status, _ = mailbox.select("INBOX")
            if status != "OK":
                raise RuntimeError("Could not select the IMAP inbox.")

            criteria = ["UNSEEN"]
            if self.from_filter:
                safe_filter = self.from_filter.replace("\\", "\\\\").replace('"', '\\"')
                criteria.extend(("FROM", f'"{safe_filter}"'))
            status, results = mailbox.uid("search", None, *criteria)
            if status != "OK":
                raise RuntimeError("IMAP inbox search failed.")
            message_ids = results[0].split() if results else []

            with closing(sqlite3.connect(self.database_path)) as database:
                database.execute("PRAGMA foreign_keys = ON")
                history = load_user_history(database, user_id)
                for message_id in message_ids:
                    try:
                        added = self._process_message(
                            mailbox, database, user_id, history, message_id
                        )
                        self._mark_seen(mailbox, message_id)
                        if added:
                            stored_count += 1
                    except Exception as error:
                        database.rollback()
                        logger.error(
                            "IMAP message processing failed (%s); message content was not logged",
                            type(error).__name__,
                        )
            return stored_count
        finally:
            try:
                mailbox.logout()
            except Exception as error:
                logger.error("IMAP logout failed (%s)", type(error).__name__)

    def _process_message(
        self,
        mailbox: Any,
        database: sqlite3.Connection,
        user_id: int,
        history: list[dict[str, object]],
        uid: bytes,
    ) -> bool:
        status, response = mailbox.uid("fetch", uid, "(BODY.PEEK[])")
        if status != "OK":
            raise RuntimeError("Could not fetch an IMAP message.")
        raw_message = next(
            (
                item[1]
                for item in response or []
                if isinstance(item, tuple) and len(item) > 1
                and isinstance(item[1], bytes)
            ),
            None,
        )
        if raw_message is None:
            raise RuntimeError("IMAP returned an empty message.")

        message = message_from_bytes(raw_message, policy=policy.default)
        message_id = str(message.get("Message-ID", "")).strip()
        if not message_id:
            message_id = f"imap:{self.username.casefold()}:{uid.decode('ascii')}"
        exists = database.execute(
            """
            SELECT 1 FROM inbox_messages
            WHERE user_id = ? AND message_id = ?
            """,
            (user_id, message_id),
        ).fetchone()
        if exists:
            return False

        sender = parseaddr(str(message.get("From", "")))[1]
        received_at = _received_at(message)
        email_fields = {
            "subject": str(message.get("Subject", "")),
            "body": _plain_text(message),
            "timestamp": received_at,
        }
        parsed = parse_email(email_fields)
        email_fields.clear()
        del message, raw_message

        processed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if parsed is None:
            database.execute(
                """
                INSERT INTO inbox_messages (
                    user_id, message_id, sender, received_at, processed_at,
                    parse_status
                ) VALUES (?, ?, ?, ?, ?, 'unparsed')
                """,
                (user_id, message_id, sender, received_at, processed_at),
            )
            database.commit()
            return False

        transaction = {
            "timestamp": parsed.timestamp,
            "amount": parsed.amount,
            "direction": parsed.direction,
            "receiver": parsed.receiver,
            "account_last4": parsed.account_last4,
        }
        transaction_id = store_parsed_transaction(parsed, database)
        database.execute(
            """
            INSERT INTO inbox_messages (
                user_id, message_id, sender, received_at, transaction_id,
                processed_at, parse_status
            ) VALUES (?, ?, ?, ?, ?, ?, 'parsed')
            """,
            (
                user_id,
                message_id,
                sender,
                received_at,
                transaction_id,
                processed_at,
            ),
        )
        self.replay_manager.process_transaction(
            database,
            transaction,
            user_id,
            history,
            scenario="inbox",
            transaction_id=transaction_id,
        )
        return True

    @staticmethod
    def _mark_seen(mailbox: Any, uid: bytes) -> None:
        status, _ = mailbox.uid("store", uid, "+FLAGS", r"(\Seen)")
        if status != "OK":
            raise RuntimeError("Could not mark an IMAP message as seen.")

    def _record_last_checked(self, user_id: int) -> None:
        checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            with closing(sqlite3.connect(self.database_path)) as database:
                database.execute(
                    """
                    INSERT INTO imap_sync_state (user_id, last_checked_at)
                    VALUES (?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        last_checked_at = excluded.last_checked_at
                    """,
                    (user_id, checked_at),
                )
                database.commit()
        except Exception as error:
            logger.error("Could not save IMAP check time (%s)", type(error).__name__)


class IMAPIngestionWorker:
    """Poll IMAP on a daemon thread without allowing errors to stop the app."""

    def __init__(
        self,
        service: IMAPIngestionService,
        poll_interval_seconds: float = 30,
    ) -> None:
        if poll_interval_seconds <= 0:
            raise ValueError("IMAP poll interval must be positive")
        self.service = service
        self.poll_interval_seconds = poll_interval_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="imap-ingestion", daemon=True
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
                    "IMAP polling failed (%s); message content was not logged",
                    type(error).__name__,
                )
            self._stop.wait(self.poll_interval_seconds)
