"""SQLite database initialization and access."""

import sqlite3
from contextlib import closing
from pathlib import Path

from flask import Flask, current_app, g


def get_db() -> sqlite3.Connection:
    """Return a request-scoped SQLite connection."""
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(_error: BaseException | None = None) -> None:
    """Close the request-scoped database connection."""
    database = g.pop("db", None)
    if database is not None:
        database.close()


def init_db(app: Flask) -> None:
    """Create the database tables from the bundled schema."""
    database_path = Path(app.config["DATABASE"])
    database_path.parent.mkdir(parents=True, exist_ok=True)
    schema_path = Path(__file__).with_name("schema.sql")

    with closing(sqlite3.connect(database_path)) as database:
        database.execute("PRAGMA foreign_keys = ON")
        database.executescript(schema_path.read_text(encoding="utf-8"))
        _migrate_users(database)
        _migrate_contacts(database)
        _ensure_column(
            database, "transactions", "user_id", "INTEGER REFERENCES users(id)"
        )
        _ensure_column(
            database, "demo_runs", "user_id", "INTEGER REFERENCES users(id)"
        )
        _ensure_column(
            database, "contacts", "user_id", "INTEGER REFERENCES users(id)"
        )
        # Keep CHECK constraints in schema.sql; ALTER TABLE migrations can fail
        # when adding them to populated legacy tables.
        _ensure_column(
            database,
            "demo_runs",
            "risk_threshold",
            "REAL NOT NULL DEFAULT 0.8",
        )
        _ensure_column(database, "demo_runs", "precision", "REAL")
        _ensure_column(database, "demo_runs", "recall", "REAL")
        _ensure_column(database, "demo_runs", "detection_delay", "REAL")
        _ensure_column(
            database,
            "transactions",
            "risk_score",
            "REAL NOT NULL DEFAULT 0",
        )
        _ensure_column(
            database, "transactions", "risk_reason", "TEXT NOT NULL DEFAULT ''"
        )
        _ensure_column(
            database, "transactions", "scenario", "TEXT NOT NULL DEFAULT 'live'"
        )
        _ensure_column(database, "transactions", "demo_run_id", "INTEGER")
        _ensure_column(database, "alerts", "delivery_error", "TEXT")
        _ensure_column(database, "alerts", "delivery_note", "TEXT")
        _ensure_column(database, "contacts", "last_inbound_at", "TEXT")
        _migrate_alert_status(database)
        database.commit()

    app.teardown_appcontext(close_db)


def _migrate_users(database: sqlite3.Connection) -> None:
    """Add per-user onboarding progress to databases with an earlier users table."""
    _ensure_column(database, "users", "onboarding_step", "INTEGER NOT NULL DEFAULT 1")


def _migrate_contacts(database: sqlite3.Connection) -> None:
    """Rebuild contacts to support per-user Telegram and WhatsApp channels."""
    columns = {
        row[1]: row
        for row in database.execute("PRAGMA table_info(contacts)")
    }
    single_column_telegram_unique = any(
        index[2]
        and [
            info[2]
            for info in database.execute(f"PRAGMA index_info({index[1]})")
        ]
        == ["telegram_chat_id"]
        for index in database.execute("PRAGMA index_list(contacts)")
    )
    if (
        "whatsapp_number" in columns
        and not columns["telegram_chat_id"][3]
        and "user_id" in columns
        and not single_column_telegram_unique
    ):
        return

    user_id = "user_id" if "user_id" in columns else "NULL"
    whatsapp_number = (
        "whatsapp_number" if "whatsapp_number" in columns else "NULL"
    )
    last_inbound_at = (
        "last_inbound_at" if "last_inbound_at" in columns else "NULL"
    )
    database.execute("BEGIN IMMEDIATE")
    try:
        database.execute(
            """
            CREATE TABLE contacts_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id),
                name TEXT NOT NULL,
                telegram_chat_id TEXT,
                whatsapp_number TEXT,
                last_inbound_at TEXT,
                priority INTEGER NOT NULL DEFAULT 1 CHECK (priority > 0),
                enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
                UNIQUE (user_id, telegram_chat_id),
                CHECK (
                    (telegram_chat_id IS NOT NULL
                        AND length(trim(telegram_chat_id)) > 0)
                    OR whatsapp_number IS NOT NULL
                ),
                CHECK (
                    whatsapp_number IS NULL OR (
                        length(whatsapp_number) BETWEEN 8 AND 15
                        AND whatsapp_number NOT GLOB '*[^0-9]*'
                    )
                )
            )
            """
        )
        database.execute(
            f"""
            INSERT INTO contacts_new (
                id, user_id, name, telegram_chat_id, whatsapp_number, priority,
                enabled, last_inbound_at
            )
            SELECT id, {user_id}, name, telegram_chat_id, {whatsapp_number},
                   priority, enabled, {last_inbound_at}
            FROM contacts
            """
        )
        database.execute("DROP TABLE contacts")
        database.execute("ALTER TABLE contacts_new RENAME TO contacts")
        database.commit()
    except sqlite3.Error:
        database.rollback()
        raise


def _migrate_alert_status(database: sqlite3.Connection) -> None:
    """Rebuild alerts so existing databases accept the Twilio waiting state."""
    row = database.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'alerts'"
    ).fetchone()
    if row is None or "'awaiting_reply'" in str(row[0]).lower():
        return

    database.execute("BEGIN IMMEDIATE")
    try:
        database.execute(
            """
            CREATE TABLE alerts_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                transaction_id INTEGER NOT NULL REFERENCES transactions(id),
                created_at TEXT NOT NULL,
                delivery_error TEXT,
                delivery_note TEXT,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN (
                        'pending', 'confirmed', 'blocked', 'escalated',
                        'awaiting_reply'
                    ))
            )
            """
        )
        database.execute(
            """
            INSERT INTO alerts_new (
                id, transaction_id, created_at, delivery_error,
                delivery_note, status
            )
            SELECT id, transaction_id, created_at, delivery_error,
                   delivery_note, status
            FROM alerts
            """
        )
        database.execute("DROP TABLE alerts")
        database.execute("ALTER TABLE alerts_new RENAME TO alerts")
        database.commit()
    except sqlite3.Error:
        database.rollback()
        raise


def _ensure_column(
    database: sqlite3.Connection, table: str, column: str, definition: str
) -> None:
    """Add a column to an existing local database when it is missing."""
    columns = {
        row[1] for row in database.execute(f"PRAGMA table_info({table})")
    }
    if column not in columns:
        database.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
