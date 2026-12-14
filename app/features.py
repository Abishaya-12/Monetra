"""Build rolling transaction features from timestamped transaction records."""

from datetime import datetime, timedelta, timezone
from math import sqrt
from typing import Literal, Mapping, Sequence, TypedDict


class FeatureRow(TypedDict):
    """Features and transaction context for one event."""

    transaction_id: str | None
    timestamp: str
    amount: float
    direction: Literal["debit", "credit"]
    receiver: str
    count: int
    total_amount: float
    mean_gap_minutes: float
    min_gap_minutes: float
    new_receivers: int
    hour: int
    amount_zscore: float
    is_new_receiver: bool
    tiny_debit_count: int


_WINDOW = timedelta(minutes=60)


def _normalize(transaction: Mapping[str, object]) -> tuple[datetime, FeatureRow]:
    """Validate and normalize a transaction record."""
    required = ("timestamp", "amount", "direction", "receiver")
    missing = [key for key in required if key not in transaction]
    if missing:
        raise ValueError(f"Transaction is missing required fields: {', '.join(missing)}")

    timestamp_value = transaction["timestamp"]
    amount_value = transaction["amount"]
    direction_value = transaction["direction"]
    receiver_value = transaction["receiver"]
    if not isinstance(timestamp_value, str):
        raise ValueError("Transaction timestamp must be an ISO-8601 string")
    if not isinstance(receiver_value, str) or not receiver_value.strip():
        raise ValueError("Transaction receiver must be a non-empty string")
    direction = str(direction_value).lower()
    if direction not in ("debit", "credit"):
        raise ValueError("Transaction direction must be 'debit' or 'credit'")
    if isinstance(amount_value, bool) or not isinstance(amount_value, (int, float)):
        raise ValueError("Transaction amount must be numeric")
    try:
        timestamp = datetime.fromisoformat(timestamp_value.replace("Z", "+00:00"))
        amount = float(amount_value)
    except ValueError as error:
        raise ValueError("Transaction timestamp and amount must be valid") from error
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    if amount < 0:
        raise ValueError("Transaction amount cannot be negative")

    return timestamp, {
        "transaction_id": (
            str(transaction["transaction_id"])
            if transaction.get("transaction_id") is not None
            else None
        ),
        "timestamp": timestamp_value,
        "amount": amount,
        "direction": direction,
        "receiver": receiver_value.strip(),
        "count": 0,
        "total_amount": 0.0,
        "mean_gap_minutes": 0.0,
        "min_gap_minutes": 0.0,
        "new_receivers": 0,
        "hour": timestamp.hour,
        "amount_zscore": 0.0,
        "is_new_receiver": False,
        "tiny_debit_count": 0,
    }


def build_features(
    transactions: Sequence[Mapping[str, object]],
    history: Sequence[Mapping[str, object]] = (),
) -> list[FeatureRow]:
    """Build features for each transaction using only its prior history.

    Results are ordered chronologically. Rolling windows include the current
    event and earlier events in the preceding 60 minutes. New receivers are
    compared with receivers observed before the window; amount z-scores use
    earlier debits outside the rolling window to avoid a short burst skewing
    the user's usual amount.
    """
    normalized_history = [_normalize(item) for item in history]
    normalized_targets = [_normalize(item) for item in transactions]
    events: list[tuple[datetime, int, bool, FeatureRow]] = [
        (timestamp, index, False, row)
        for index, (timestamp, row) in enumerate(normalized_history)
    ]
    events.extend(
        (timestamp, index, True, row)
        for index, (timestamp, row) in enumerate(normalized_targets)
    )
    events.sort(key=lambda event: (event[0], event[2], event[1]))

    prior: list[tuple[datetime, FeatureRow]] = []
    results: list[FeatureRow] = []
    for timestamp, _index, is_target, row in events:
        if is_target:
            window_start = timestamp - _WINDOW
            window = [
                (event_time, event)
                for event_time, event in prior
                if window_start <= event_time <= timestamp
            ]
            window.append((timestamp, row))
            window.sort(key=lambda item: item[0])

            earlier = [event for event_time, event in prior if event_time < timestamp]
            established_receivers = {
                event["receiver"]
                for event_time, event in prior
                if event_time < window_start
            }
            row["count"] = len(window)
            row["total_amount"] = sum(event["amount"] for _, event in window)
            gaps = [
                (right_time - left_time).total_seconds() / 60
                for (left_time, _), (right_time, _) in zip(window, window[1:])
            ]
            if gaps:
                row["mean_gap_minutes"] = sum(gaps) / len(gaps)
                row["min_gap_minutes"] = min(gaps)

            new_window_receivers = {
                event["receiver"]
                for _, event in window
                if event["receiver"] not in established_receivers
            }
            row["new_receivers"] = len(new_window_receivers)
            row["is_new_receiver"] = row["receiver"] not in {
                event["receiver"] for event in earlier
            }
            row["tiny_debit_count"] = sum(
                event["direction"] == "debit" and event["amount"] <= 10
                for _, event in window
            )

            usual_debits = [
                event["amount"]
                for event_time, event in prior
                if event_time < window_start and event["direction"] == "debit"
            ]
            if len(usual_debits) > 1:
                mean = sum(usual_debits) / len(usual_debits)
                variance = sum((amount - mean) ** 2 for amount in usual_debits) / len(
                    usual_debits
                )
                standard_deviation = sqrt(variance)
                if standard_deviation:
                    row["amount_zscore"] = (row["amount"] - mean) / standard_deviation
            results.append(row)
        prior.append((timestamp, row))

    return results
