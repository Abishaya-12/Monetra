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

    app.teardown_appcontext(close_db)
