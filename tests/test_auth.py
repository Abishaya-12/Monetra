"""Tests for account signup, login, and logout."""

import hashlib
import os
import re
import smtplib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from unittest.mock import patch

from werkzeug.security import check_password_hash

from app import create_app
from app.email_sender import (
    ConsoleEmailSender,
    SmtpEmailSender,
    UnconfiguredEmailSender,
    create_email_sender,
)
from tests.helpers import csrf_post


class RecordingEmailSender:
    def __init__(self):
        self.deliveries = []

    def send_verification(self, email, verification_url):
        self.deliveries.append((email, verification_url))


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = Path(self.temp_dir.name) / "auth.sqlite"
        self.app = create_app(
            {
                "TESTING": True,
                "DEBUG": False,
                "DEMO_AUTOVERIFY": False,
                "DATABASE": str(self.database_path),
            }
        )
        self.email_sender = RecordingEmailSender()
        self.app.extensions["email_sender"] = self.email_sender
        self.client = self.app.test_client()

    def _signup(self, email="alex@example.com", password="long-password"):
        return csrf_post(
            self.client,
            "/signup", data={"email": email, "password": password}
        )

    @staticmethod
    def _token_from_link(link):
        return urlparse(link).path.rsplit("/", 1)[1]

    def test_signup_normalizes_email_and_stores_a_password_hash(self):
        response = self._signup("  Alex@Example.COM  ")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/verify")
        self.assertEqual(self.email_sender.deliveries[0][0], "alex@example.com")
        token = self._token_from_link(self.email_sender.deliveries[0][1])
        with closing(sqlite3.connect(self.database_path)) as database:
            user = database.execute(
                """
                SELECT email, password_hash, email_verified_at,
                       onboarding_step, onboarding_completed_at
                FROM users
                """
            ).fetchone()
            token_record = database.execute(
                """
                SELECT token_hash, expires_at, used_at
                FROM email_verification_tokens
                """
            ).fetchone()
        self.assertEqual(user[0], "alex@example.com")
        self.assertTrue(check_password_hash(user[1], "long-password"))
        self.assertNotEqual(user[1], "long-password")
        self.assertIsNone(user[2])
        self.assertEqual(user[3], 1)
        self.assertIsNone(user[4])
        self.assertEqual(token_record[0], hashlib.sha256(token.encode()).hexdigest())
        self.assertNotEqual(token_record[0], token)
        self.assertIsNone(token_record[2])
        self.assertGreater(
            datetime.fromisoformat(token_record[1]),
            datetime.now(timezone.utc) + timedelta(hours=23, minutes=59),
        )

    def test_demo_autoverify_marks_user_verified_and_skips_email(self):
        self.app.config["DEMO_AUTOVERIFY"] = True
        signup_page = self.client.get("/signup")
        self.assertIn(b"Demo mode: email verification skipped", signup_page.data)

        response = self._signup()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/onboarding/1")
        self.assertEqual(self.email_sender.deliveries, [])
        with closing(sqlite3.connect(self.database_path)) as database:
            user = database.execute(
                "SELECT email_verified_at FROM users"
            ).fetchone()
            token_count = database.execute(
                "SELECT COUNT(*) FROM email_verification_tokens"
            ).fetchone()[0]
        self.assertIsNotNone(user[0])
        self.assertEqual(token_count, 0)

    def test_demo_autoverify_is_inactive_when_environment_variable_is_unset(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch("app.load_dotenv"),
                patch.dict(os.environ, {"FLASK_DEBUG": "0"}, clear=True),
            ):
                app = create_app(
                    {
                        "TESTING": True,
                        "DEBUG": False,
                        "SECRET_KEY": "test-secret",
                        "DATABASE": str(Path(temp_dir) / "default.sqlite"),
                    }
                )
            client = app.test_client()

            with patch("builtins.print"):
                response = csrf_post(
                    client,
                    "/signup",
                    data={
                        "email": "default@example.com",
                        "password": "long-password",
                    },
                )

            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["Location"], "/verify")
            with closing(sqlite3.connect(app.config["DATABASE"])) as database:
                user = database.execute(
                    "SELECT email_verified_at FROM users"
                ).fetchone()
                token_count = database.execute(
                    "SELECT COUNT(*) FROM email_verification_tokens"
                ).fetchone()[0]
            self.assertIsNone(user[0])
            self.assertEqual(token_count, 1)

    def test_console_verification_mode_explains_where_the_link_is(self):
        self.app.extensions["email_sender"] = ConsoleEmailSender()
        self.app.debug = True

        with patch("builtins.print") as print_mock:
            response = self._signup()

        self.assertEqual(response.status_code, 302)
        self.assertTrue(print_mock.call_args.kwargs["flush"])
        verification_page = self.client.get("/verify")
        self.assertIn(b"Email delivery is not configured", verification_page.data)
        self.assertIn(b"Debug verification link:", verification_page.data)
        self.assertIn(b"/verify/", verification_page.data)
        self.assertIn(b"Resend in", verification_page.data)

    def test_verification_page_does_not_expose_link_outside_debug_mode(self):
        self.app.extensions["email_sender"] = ConsoleEmailSender()
        self.app.debug = False

        with patch("builtins.print"):
            self._signup()
        verification_page = self.client.get("/verify")

        self.assertIn(b"Email delivery is not configured", verification_page.data)
        self.assertNotIn(b"Debug verification link:", verification_page.data)
        self.assertNotIn(b"https://localhost/verify/", verification_page.data)

    def test_smtp_verification_page_reports_recipient_and_cooldown(self):
        sender = SmtpEmailSender("smtp.example.com", 587, "sender@example.com")
        self.app.extensions["email_sender"] = sender
        with patch.object(sender, "send_verification"):
            response = self._signup()

        self.assertEqual(response.status_code, 302)
        page = self.client.get("/verify")
        self.assertIn(b"Email sent to", page.data)
        self.assertIn(b"alex@example.com", page.data)
        self.assertIn(b"Resend in", page.data)

        too_soon = csrf_post(self.client, "/verify/resend")
        self.assertEqual(too_soon.status_code, 429)
        self.assertIn(b"Please wait before requesting another", too_soon.data)

        with closing(sqlite3.connect(self.database_path)) as database:
            old_created_at = (
                datetime.now(timezone.utc) - timedelta(seconds=61)
            ).isoformat(timespec="microseconds")
            database.execute(
                "UPDATE email_verification_tokens SET created_at = ?",
                (old_created_at,),
            )
            database.commit()
        ready_page = self.client.get("/verify")
        self.assertIn(b"Resend verification email", ready_page.data)
        self.assertIn(b'data-cooldown="0"', ready_page.data)

        with patch.object(sender, "send_verification") as resend_mock:
            resent = csrf_post(self.client, "/verify/resend")
        self.assertEqual(resent.status_code, 302)
        resend_mock.assert_called_once()

    def test_production_without_smtp_does_not_expose_or_accept_verification_link(self):
        self.app.extensions["email_sender"] = UnconfiguredEmailSender()
        self.app.debug = False

        response = self._signup()

        self.assertEqual(response.status_code, 503)
        self.assertIn(b"Email delivery is not configured", response.data)
        self.assertNotIn(b"Debug verification link:", response.data)
        home = self.client.get("/")
        self.assertEqual(home.status_code, 302)
        self.assertEqual(home.headers["Location"], "/verify")
        with closing(sqlite3.connect(self.database_path)) as database:
            verified_at = database.execute(
                "SELECT email_verified_at FROM users"
            ).fetchone()[0]
        self.assertIsNone(verified_at)

    def test_missing_email_provider_uses_console_sender(self):
        self.assertIsInstance(create_email_sender({}), ConsoleEmailSender)

    def test_smtp_email_uses_silvershield_subject_and_body(self):
        sender = SmtpEmailSender(
            "smtp.example.com", 587, "sender@example.com"
        )
        with patch("app.email_sender.smtplib.SMTP") as smtp_factory:
            sender.send_verification(
                "alex@example.com", "https://example.com/verify/token"
            )

        message = (
            smtp_factory.return_value.__enter__.return_value.send_message
            .call_args.args[0]
        )
        self.assertEqual(message["Subject"], "Verify your SilverShield email")
        self.assertIn("verify your SilverShield account", message.get_content())
        self.assertIn("https://example.com/verify/token", message.get_content())

    def test_smtp_errors_are_logged_with_context(self):
        sender = SmtpEmailSender(
            "smtp.example.com", 587, "sender@example.com"
        )
        with patch("app.email_sender.smtplib.SMTP") as smtp_factory:
            smtp_factory.return_value.__enter__.return_value.send_message.side_effect = (
                smtplib.SMTPAuthenticationError(535, b"Authentication failed")
            )
            with self.assertLogs("app.email_sender", level="ERROR") as captured:
                with self.assertRaisesRegex(
                    RuntimeError, "Verification email delivery failed"
                ):
                    sender.send_verification(
                        "alex@example.com", "https://example.com/verify/token"
                    )

        self.assertIn("alex@example.com", captured.output[0])
        self.assertIn("smtp.example.com", captured.output[0])
        self.assertIn("Authentication failed", captured.output[0])

    def test_signup_rejects_duplicate_email_case_insensitively(self):
        first = self._signup("Alex@Example.com")
        duplicate_client = self.app.test_client()
        duplicate = csrf_post(
            duplicate_client,
            "/signup",
            data={"email": "alex@example.COM", "password": "long-password"},
        )

        self.assertEqual(first.status_code, 302)
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn(b"An account with this email already exists.", duplicate.data)
        with closing(sqlite3.connect(self.database_path)) as database:
            count = database.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        self.assertEqual(count, 1)

    def test_signup_enforces_minimum_password_length(self):
        response = self._signup(password="short")

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Password must be at least 10 characters.", response.data)

    def test_auth_forms_require_and_render_a_csrf_token(self):
        client = self.app.test_client()
        page = client.get("/login", base_url="https://localhost")
        token = re.search(
            rb'name="csrf_token" value="([^"]+)"', page.data
        ).group(1).decode("ascii")

        self.assertIn(f'name="csrf_token" value="{token}"'.encode(), page.data)
        rejected = self.app.test_client().post(
            "/login",
            data={"email": "alex@example.com", "password": "incorrect"},
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn(b"CSRF token missing or invalid.", rejected.data)

        accepted = client.post(
            "/login",
            base_url="https://localhost",
            data={
                "csrf_token": token,
                "email": "alex@example.com",
                "password": "incorrect",
            },
        )
        self.assertEqual(accepted.status_code, 400)
        self.assertIn(b"Invalid email or password.", accepted.data)

    def test_login_rate_limit_applies_per_email_and_ip(self):
        client = self.app.test_client()
        blocked_email = "locked@example.com"
        for _ in range(5):
            response = csrf_post(
                client,
                "/login",
                data={"email": blocked_email, "password": "wrong"},
                environ_overrides={"REMOTE_ADDR": "198.51.100.10"},
            )
            self.assertEqual(response.status_code, 400)

        blocked_by_ip = csrf_post(
            client,
            "/login",
            data={"email": "another@example.com", "password": "wrong"},
            environ_overrides={"REMOTE_ADDR": "198.51.100.10"},
        )
        blocked_by_email = csrf_post(
            client,
            "/login",
            data={"email": blocked_email, "password": "wrong"},
            environ_overrides={"REMOTE_ADDR": "198.51.100.11"},
        )

        self.assertEqual(blocked_by_ip.status_code, 429)
        self.assertEqual(blocked_by_email.status_code, 429)
        self.assertIn(b"Too many attempts.", blocked_by_ip.data)

    def test_signup_rate_limit_applies_to_failed_attempts(self):
        client = self.app.test_client()
        for index in range(5):
            response = csrf_post(
                client,
                "/signup",
                data={
                    "email": "locked-signup@example.com",
                    "password": "short",
                },
                environ_overrides={"REMOTE_ADDR": f"198.51.100.{index + 20}"},
            )
            self.assertEqual(response.status_code, 400)

        blocked = csrf_post(
            client,
            "/signup",
            data={
                "email": "locked-signup@example.com",
                "password": "long-password",
            },
            environ_overrides={"REMOTE_ADDR": "198.51.100.30"},
        )

        self.assertEqual(blocked.status_code, 429)

    def test_session_cookie_security_settings_follow_debug_mode(self):
        production_app = create_app(
            {
                "TESTING": True,
                "DEBUG": False,
                "DATABASE": str(Path(self.temp_dir.name) / "production.sqlite"),
            }
        )
        debug_app = create_app(
            {
                "TESTING": True,
                "DEBUG": True,
                "DATABASE": str(Path(self.temp_dir.name) / "debug.sqlite"),
            }
        )

        for app in (production_app, debug_app):
            self.assertTrue(app.config["SESSION_COOKIE_HTTPONLY"])
            self.assertEqual(app.config["SESSION_COOKIE_SAMESITE"], "Lax")
        self.assertTrue(production_app.config["SESSION_COOKIE_SECURE"])
        self.assertFalse(debug_app.config["SESSION_COOKIE_SECURE"])

    def test_secret_key_is_required_outside_debug_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch("app.load_dotenv"),
                patch.dict(os.environ, {"FLASK_DEBUG": "0"}, clear=True),
            ):
                with self.assertRaisesRegex(RuntimeError, "SECRET_KEY must be set"):
                    create_app(
                        {
                            "TESTING": True,
                            "DATABASE": str(Path(temp_dir) / "missing-key.sqlite"),
                        }
                    )

    def test_debug_mode_generates_a_per_run_session_key(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch("app.load_dotenv"),
                patch.dict(os.environ, {"FLASK_DEBUG": "1"}, clear=True),
            ):
                first_app = create_app(
                    {
                        "TESTING": True,
                        "DATABASE": str(Path(temp_dir) / "first.sqlite"),
                    }
                )
                second_app = create_app(
                    {
                        "TESTING": True,
                        "DATABASE": str(Path(temp_dir) / "second.sqlite"),
                    }
                )

        self.assertTrue(first_app.secret_key)
        self.assertNotEqual(first_app.secret_key, second_app.secret_key)

    def test_login_sets_only_user_id_in_a_fresh_session(self):
        self._signup()
        csrf_post(self.client, "/logout")
        with self.client.session_transaction() as user_session:
            user_session["pre_auth_value"] = "discard this"

        response = csrf_post(
            self.client,
            "/login",
            data={"email": "ALEX@example.com", "password": "long-password"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/verify")
        with self.client.session_transaction() as user_session:
            self.assertEqual(set(user_session.keys()), {"user_id"})
            session_user_id = user_session["user_id"]
        with closing(sqlite3.connect(self.database_path)) as database:
            user_id = database.execute(
                "SELECT id FROM users WHERE email = 'alex@example.com'"
            ).fetchone()[0]
        self.assertEqual(session_user_id, user_id)

    def test_wrong_email_and_wrong_password_use_the_same_error(self):
        self._signup()
        csrf_post(self.client, "/logout")
        wrong_password = csrf_post(
            self.client,
            "/login",
            data={"email": "alex@example.com", "password": "incorrect-password"},
        )
        wrong_email = csrf_post(
            self.client,
            "/login",
            data={"email": "missing@example.com", "password": "long-password"},
        )

        self.assertEqual(wrong_password.status_code, 400)
        self.assertEqual(wrong_email.status_code, 400)
        self.assertIn(b"Invalid email or password.", wrong_password.data)
        self.assertIn(b"Invalid email or password.", wrong_email.data)

    def test_valid_verification_token_is_single_use(self):
        self._signup()
        token = self._token_from_link(self.email_sender.deliveries[0][1])

        verified = self.client.get(f"/verify/{token}", follow_redirects=True)

        self.assertEqual(verified.status_code, 200)
        self.assertEqual(verified.request.path, "/onboarding/1")
        reused = self.client.get(f"/verify/{token}")
        self.assertEqual(reused.status_code, 400)
        with closing(sqlite3.connect(self.database_path)) as database:
            user = database.execute(
                "SELECT email_verified_at FROM users"
            ).fetchone()
            used_at = database.execute(
                "SELECT used_at FROM email_verification_tokens"
            ).fetchone()[0]
        self.assertTrue(user[0])
        self.assertTrue(used_at)

    def test_expired_verification_token_is_rejected(self):
        self._signup()
        token = self._token_from_link(self.email_sender.deliveries[0][1])
        expired_at = (
            datetime.now(timezone.utc) - timedelta(seconds=1)
        ).isoformat(timespec="microseconds")
        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute(
                "UPDATE email_verification_tokens SET expires_at = ?",
                (expired_at,),
            )
            database.commit()

        response = self.client.get(f"/verify/{token}")

        self.assertEqual(response.status_code, 400)
        with closing(sqlite3.connect(self.database_path)) as database:
            verified_at = database.execute(
                "SELECT email_verified_at FROM users"
            ).fetchone()[0]
        self.assertIsNone(verified_at)

    def test_tampered_verification_token_is_rejected(self):
        self._signup()
        token = self._token_from_link(self.email_sender.deliveries[0][1])

        response = self.client.get(f"/verify/{token}tampered")

        self.assertEqual(response.status_code, 400)
        with closing(sqlite3.connect(self.database_path)) as database:
            verified_at = database.execute(
                "SELECT email_verified_at FROM users"
            ).fetchone()[0]
        self.assertIsNone(verified_at)

    def test_resend_cooldown_is_per_user(self):
        self._signup()
        token_created_at = (
            datetime.now(timezone.utc) - timedelta(seconds=61)
        ).isoformat(timespec="microseconds")

        too_soon = csrf_post(self.client, "/verify/resend")
        other_client = self.app.test_client()
        other_signup = csrf_post(
            other_client,
            "/signup",
            data={"email": "other@example.com", "password": "long-password"},
        )
        with closing(sqlite3.connect(self.database_path)) as database:
            database.execute(
                """
                UPDATE email_verification_tokens SET created_at = ?
                WHERE user_id = (
                    SELECT id FROM users WHERE email = 'alex@example.com'
                )
                """,
                (token_created_at,),
            )
            database.commit()
        allowed = csrf_post(self.client, "/verify/resend")

        self.assertEqual(too_soon.status_code, 429)
        self.assertEqual(other_signup.status_code, 302)
        self.assertEqual(allowed.status_code, 302)
        self.assertEqual(len(self.email_sender.deliveries), 3)
        with closing(sqlite3.connect(self.database_path)) as database:
            tokens = database.execute(
                """
                SELECT used_at FROM email_verification_tokens
                WHERE user_id = (SELECT id FROM users WHERE email = 'alex@example.com')
                ORDER BY id
                """
            ).fetchall()
        self.assertEqual(len(tokens), 2)
        self.assertTrue(tokens[0][0])
        self.assertIsNone(tokens[1][0])

    def test_unverified_user_is_redirected_to_verify_from_protected_routes(self):
        self._signup()

        responses = (
            self.client.get("/"),
            self.client.get("/onboarding/1"),
            self.client.get("/api/dashboard"),
            csrf_post(self.client, "/demo/shock_transfer"),
            self.client.get("/metrics"),
        )

        self.assertTrue(all(response.status_code == 302 for response in responses))
        self.assertTrue(
            all(response.headers["Location"] == "/verify" for response in responses)
        )

    def test_onboarding_is_required_before_dashboard_metrics_or_replays(self):
        self._signup()
        token = self._token_from_link(self.email_sender.deliveries[0][1])
        self.client.get(f"/verify/{token}")

        dashboard = self.client.get("/api/dashboard")
        replay = csrf_post(self.client, "/demo/shock_transfer")
        metrics = self.client.get("/metrics")

        self.assertEqual(dashboard.status_code, 403)
        self.assertEqual(replay.status_code, 403)
        self.assertEqual(dashboard.get_json(), {"error": "Onboarding required"})
        self.assertEqual(replay.get_json(), {"error": "Onboarding required"})
        self.assertEqual(metrics.status_code, 302)
        self.assertEqual(metrics.headers["Location"], "/onboarding/1")

    def test_logout_clears_session_and_protected_routes_require_login(self):
        self._signup()

        response = csrf_post(self.client, "/logout")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/login")
        with self.client.session_transaction() as user_session:
            self.assertEqual(dict(user_session), {})
        self.assertEqual(self.client.get("/").headers["Location"], "/login")
        self.assertEqual(
            self.client.get("/onboarding/1").headers["Location"], "/login"
        )
        self.assertEqual(self.client.get("/metrics").headers["Location"], "/login")
        dashboard_response = self.client.get("/api/dashboard")
        self.assertEqual(dashboard_response.status_code, 401)
        self.assertEqual(
            dashboard_response.get_json(), {"error": "Authentication required"}
        )
        replay_response = csrf_post(self.client, "/demo/shock_transfer")
        self.assertEqual(replay_response.status_code, 401)
        self.assertEqual(
            replay_response.get_json(), {"error": "Authentication required"}
        )
        self.assertEqual(self.client.get("/logout").status_code, 405)


if __name__ == "__main__":
    unittest.main()
