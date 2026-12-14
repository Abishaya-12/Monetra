import os
import sqlite3
from contextlib import closing

import pytest

os.environ.setdefault("SECRET_KEY", "monetra-test-only-secret-key")


@pytest.fixture
def onboarded_client(tmp_path):
    """Provide an authenticated client whose account passed every access gate."""
    from app import create_app

    database_path = tmp_path / "onboarded.sqlite"
    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "monetra-test-only-secret-key",
            "DATABASE": str(database_path),
        }
    )
    with closing(sqlite3.connect(database_path)) as database:
        cursor = database.execute(
            """
            INSERT INTO users (
                email, password_hash, email_verified_at,
                onboarding_completed_at, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                "onboarded@example.com",
                "unused-test-hash",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        user_id = int(cursor.lastrowid)
        database.commit()

    client = app.test_client()
    with client.session_transaction() as user_session:
        user_session["user_id"] = user_id
    return client
