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
        _migrate_contacts(database)
        _ensure_column(
            database,
            "demo_runs",
            "risk_threshold",
            "REAL NOT NULL DEFAULT 0.8 CHECK (risk_threshold BETWEEN 0 AND 1)",
        )
        _ensure_column(database, "demo_runs", "precision", "REAL")
        _ensure_column(database, "demo_runs", "recall", "REAL")
        _ensure_column(database, "demo_runs", "detection_delay", "REAL")
        _ensure_column(
            database,
            "transactions",
            "risk_score",
            "REAL NOT NULL DEFAULT 0 CHECK (risk_score BETWEEN 0 AND 1)",
        )
        _ensure_column(
            database, "transactions", "risk_reason", "TEXT NOT NULL DEFAULT ''"
        )
        _ensure_column(
            database, "transactions", "scenario", "TEXT NOT NULL DEFAULT 'live'"
        )
        _ensure_column(database, "transactions", "demo_run_id", "INTEGER")
        database.commit()

    app.teardown_appcontext(close_db)


def _migrate_contacts(database: sqlite3.Connection) -> None:
    """Rebuild the legacy Telegram-only contacts table without losing rows."""
    columns = {
        row[1]: row
        for row in database.execute("PRAGMA table_info(contacts)")
    }
    if "whatsapp_number" in columns and not columns["telegram_chat_id"][3]:
        return

    database.execute("BEGIN IMMEDIATE")
    try:
        database.execute(
            """
            CREATE TABLE contacts_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                telegram_chat_id TEXT UNIQUE,
                whatsapp_number TEXT,
                priority INTEGER NOT NULL DEFAULT 1 CHECK (priority > 0),
                enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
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
            """
            INSERT INTO contacts_new (
                id, name, telegram_chat_id, whatsapp_number, priority, enabled
            )
            SELECT id, name, telegram_chat_id, NULL, priority, enabled
            FROM contacts
            """
        )
        database.execute("DROP TABLE contacts")
        database.execute("ALTER TABLE contacts_new RENAME TO contacts")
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
