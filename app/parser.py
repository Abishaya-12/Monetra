"""Parse generic transaction-alert emails without retaining their message text."""

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

logger = logging.getLogger(__name__)

_AMOUNT_RE = re.compile(
    r"(?:\bINR\b|₹|Rs\.?)\s*"
    r"((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)(?![\d,]|\.\d)"
    r"|(?<![\d,])((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)"
    r"(?![\d,]|\.\d)\s*(?:\bINR\b|₹|Rs\.?)",
    re.IGNORECASE,
)
_DIRECTION_RE = re.compile(r"\b(debit(?:ed)?|credit(?:ed)?)\b", re.IGNORECASE)
_ISO_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}"
    r"(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?\b",
    re.IGNORECASE,
)
_OTHER_TIMESTAMP_RE = re.compile(
    r"\b(?:\d{1,2}[/-]\d{1,2}[/-]\d{4}"
    r"|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})"
    r"(?:[ T,]+\d{1,2}:\d{2}(?::\d{2})?)?\b",
    re.IGNORECASE,
)
_TIMESTAMP_FORMATS = (
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y %H:%M",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d %b %Y %H:%M:%S",
    "%d %b %Y %H:%M",
    "%d %b %Y",
    "%d %B %Y %H:%M:%S",
    "%d %B %Y %H:%M",
    "%d %B %Y",
)
_RECEIVER_RE = re.compile(
    r"\b(?:to|for|from)\s+(?P<receiver>.+?)"
    r"(?=\s+(?:at|on)\s+(?=\d{1,4}\b)|[,;\n.]|$)",
    re.IGNORECASE,
)
_NAMED_RECEIVER_RE = re.compile(
    r"\b(?:receiver|recipient|payee)\s*[:=-]\s*(?P<receiver>[^,;\n.]+)",
    re.IGNORECASE,
)
_ACCOUNT_RE = re.compile(
    r"\b(?:account|acct|a/c)\s*"
    r"(?:(?:number|no\.?|ending(?:\s+in)?|last\s*4)\s*)?"
    r"(?:[:#-]\s*)?[xX*\s-]*(\d{4})\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedTransaction:
    """The transaction fields retained from an alert email."""

    amount: float
    direction: str
    timestamp: str
    receiver: str
    account_last4: str


def _extract_timestamp(texts: tuple[str, ...]) -> str | None:
    """Find and normalize a supported timestamp from email metadata or text."""
    for text in texts:
        for pattern in (_ISO_TIMESTAMP_RE, _OTHER_TIMESTAMP_RE):
            for match in pattern.finditer(text):
                value = match.group(0).strip().rstrip(",")
                try:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    for date_format in _TIMESTAMP_FORMATS:
                        try:
                            parsed = datetime.strptime(value, date_format)
                            break
                        except ValueError:
                            continue
                    else:
                        continue
                return parsed.isoformat(timespec="seconds")
    return None


def parse_email(email: Mapping[str, object]) -> ParsedTransaction | None:
    """Extract transaction fields; log and skip emails with missing fields."""
    body = email.get("body")
    subject = email.get("subject")
    metadata_timestamp = email.get("timestamp")
    body_text = body if isinstance(body, str) else ""
    subject_text = subject if isinstance(subject, str) else ""
    metadata_text = metadata_timestamp if isinstance(metadata_timestamp, str) else ""
    text = f"{subject_text}\n{body_text}"

    amount_match = _AMOUNT_RE.search(text)
    direction_match = _DIRECTION_RE.search(text)
    receiver_match = _RECEIVER_RE.search(body_text) or _NAMED_RECEIVER_RE.search(
        body_text
    )
    account_match = _ACCOUNT_RE.search(text)
    timestamp = _extract_timestamp((metadata_text, body_text, subject_text))

    missing = [
        name
        for name, value in (
            ("amount", amount_match),
            ("direction", direction_match),
            ("timestamp", timestamp),
            ("receiver", receiver_match),
            ("account_last4", account_match),
        )
        if value is None
    ]
    if missing:
        logger.warning(
            "Skipping unparseable alert email; missing fields: %s",
            ", ".join(missing),
        )
        return None

    amount_text = amount_match.group(1) or amount_match.group(2)
    if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?", amount_text):
        logger.warning("Skipping unparseable alert email; invalid amount format")
        return None
    direction_text = direction_match.group(1).lower()
    receiver = receiver_match.group("receiver").strip().rstrip(".")

    if not receiver:
        logger.warning("Skipping unparseable alert email; receiver is empty")
        return None

    return ParsedTransaction(
        amount=float(amount_text.replace(",", "")),
        direction="debit" if direction_text.startswith("debit") else "credit",
        timestamp=timestamp,
        receiver=receiver,
        account_last4=account_match.group(1),
    )


def store_email(
    email: Mapping[str, object], database: sqlite3.Connection
) -> int | None:
    """Parse an email and store only its extracted transaction fields."""
    transaction = parse_email(email)
    if transaction is None:
        return None

    return store_parsed_transaction(transaction, database)


def store_parsed_transaction(
    transaction: ParsedTransaction, database: sqlite3.Connection
) -> int:
    """Persist only the transaction fields extracted by the parser."""
    cursor = database.execute(
        """
        INSERT INTO transactions (timestamp, amount, direction, receiver, account_last4)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            transaction.timestamp,
            transaction.amount,
            transaction.direction,
            transaction.receiver,
            transaction.account_last4,
        ),
    )
    return int(cursor.lastrowid)
