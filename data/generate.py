"""Generate synthetic transaction-alert emails and classification labels."""

import argparse
import csv
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

SCENARIOS = ("normal_week", "slow_drain", "shock_transfer", "novel_pattern")
OUTPUT_DIR = Path(__file__).parent
BASE_TIME = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)


def _transaction(
    scenario: str,
    timestamp: datetime,
    amount: int,
    direction: str,
    receiver: str,
    label: str,
    event_key: str,
) -> tuple[dict[str, str], dict[str, str]]:
    """Build one generic email alert and its matching CSV label."""
    transaction_id = str(
        uuid5(NAMESPACE_URL, f"silvershield:{scenario}:{event_key}")
    )
    timestamp_text = timestamp.isoformat(timespec="seconds")
    subject = f"Account activity alert: {direction}"
    body = (
        f"A {direction} of INR {amount:,} was recorded for {receiver} "
        f"at {timestamp_text}. Account ending in 1234. "
        f"Reference: {transaction_id}."
    )
    email = {
        "transaction_id": transaction_id,
        "subject": subject,
        "body": body,
        "timestamp": timestamp_text,
    }
    label_row = {
        "transaction_id": transaction_id,
        "label": label,
        "scenario": scenario,
    }
    return email, label_row


def generate_scenarios(
    seed: int = 42,
) -> dict[str, list[tuple[dict[str, str], dict[str, str]]]]:
    """Build all synthetic email scenarios using a repeatable random seed."""
    rng = random.Random(seed)
    scenarios: dict[str, list[tuple[dict[str, str], dict[str, str]]]] = {}

    pension_time = BASE_TIME
    normal_rows = [
        _transaction(
            "normal_week",
            pension_time,
            rng.randint(18_000, 30_000),
            "credit",
            "monthly pension",
            "normal",
            "pension",
        )
    ]
    regular_receivers = (
        "local grocer",
        "pharmacy",
        "utility provider",
        "neighborhood market",
        "family contact",
    )
    for event_number in range(rng.randint(8, 12)):
        day = rng.randrange(7)
        minute = rng.randrange(8 * 60, 21 * 60)
        timestamp = BASE_TIME + timedelta(days=day, minutes=minute)
        receiver = regular_receivers[event_number % len(regular_receivers)]
        normal_rows.append(
            _transaction(
                "normal_week",
                timestamp,
                rng.randint(25, 800),
                "debit",
                receiver,
                "normal",
                f"routine-{event_number}",
            )
        )
    normal_rows.sort(key=lambda row: row[0]["timestamp"])
    scenarios["normal_week"] = normal_rows

    drain_start = BASE_TIME.replace(hour=1, minute=0)
    drain_rows = []
    for event_number in range(24):
        drain_rows.append(
            _transaction(
                "slow_drain",
                drain_start + timedelta(minutes=event_number * 5),
                rng.randint(4, 10),
                "debit",
                "new receiver",
                "fraud",
                f"drain-{event_number}",
            )
        )
    scenarios["slow_drain"] = drain_rows

    shock_time = BASE_TIME.replace(hour=2, minute=17)
    scenarios["shock_transfer"] = [
        _transaction(
            "shock_transfer",
            shock_time,
            rng.randint(25_000, 90_000),
            "debit",
            "new receiver",
            "fraud",
            "shock",
        )
    ]

    payment_count = rng.randint(6, 10)
    receiver_count = rng.randint(4, 5)
    novel_receivers = tuple(
        f"unfamiliar recipient {index + 1}" for index in range(receiver_count)
    )
    novel_start = BASE_TIME.replace(hour=1, minute=0)
    novel_minutes = sorted(rng.sample(range(180), payment_count))
    novel_rows = []
    for event_number, minute in enumerate(novel_minutes):
        receiver = (
            novel_receivers[event_number]
            if event_number < receiver_count
            else rng.choice(novel_receivers)
        )
        novel_rows.append(
            _transaction(
                "novel_pattern",
                novel_start + timedelta(minutes=minute),
                rng.randint(800, 3_000),
                "debit",
                receiver,
                "fraud",
                f"novel-{event_number}",
            )
        )
    scenarios["novel_pattern"] = novel_rows
    return scenarios


def write_dataset(output_dir: Path = OUTPUT_DIR, seed: int = 42) -> None:
    """Write one JSON file per scenario and a combined transaction label CSV."""
    output_dir.mkdir(parents=True, exist_ok=True)
    scenarios = generate_scenarios(seed)
    label_rows: list[dict[str, str]] = []

    for scenario, rows in scenarios.items():
        emails = []
        for email, label in rows:
            emails.append(email)
            label_rows.append(label)
        path = output_dir / f"{scenario}.json"
        path.write_text(
            json.dumps(emails, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    labels_path = output_dir / "labels.csv"
    with labels_path.open("w", newline="", encoding="utf-8") as labels_file:
        writer = csv.DictWriter(
            labels_file,
            fieldnames=("transaction_id", "label", "scenario"),
        )
        writer.writeheader()
        writer.writerows(label_rows)


def main() -> None:
    """Parse command-line options and generate the dataset."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    write_dataset(args.output_dir, args.seed)


if __name__ == "__main__":
    main()
