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


def _ensure_column(
    database: sqlite3.Connection, table: str, column: str, definition: str
) -> None:
    """Add a column to an existing local database when it is missing."""
    columns = {
        row[1] for row in database.execute(f"PRAGMA table_info({table})")
    }
    if column not in columns:
        database.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
