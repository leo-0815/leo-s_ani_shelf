from __future__ import annotations

import time
import unittest
from dataclasses import replace
from unittest.mock import MagicMock, patch

from app.auth import (
    AuthenticationError,
    _upsert_user,
    _validate_google_claims,
    current_user,
    google_redirect_uri,
    oauth_state_cookie,
    session_cookie,
    token_hash,
)
from app.config import Settings


def settings(cloud: bool = True) -> Settings:
    return Settings(
        db_host="db.example.com",
        db_port=4000,
        db_name="anishelf",
        db_user="anishelf",
        db_password="secret",
        db_ssl_mode="verify_identity",
        host="0.0.0.0",
        port=10000,
        cloud_mode=cloud,
        auto_update=False,
        public_url="https://anishelf.example.com",
        google_client_id="client-id",
        google_client_secret="client-secret",
        admin_emails=("owner@example.com",),
    )


class AuthTests(unittest.TestCase):
    def test_redirect_uri_is_derived_from_public_url(self) -> None:
        self.assertEqual(
            google_redirect_uri(settings()),
            "https://anishelf.example.com/auth/google/callback",
        )

    def test_cloud_cookies_are_http_only_secure_and_same_site(self) -> None:
        cookie = session_cookie("session-token", settings())
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("Path=/", cookie)
        self.assertIn("Path=/auth/google/callback", oauth_state_cookie("state", settings()))

    def test_session_tokens_are_only_stored_as_hashes(self) -> None:
        digest = token_hash("secret-token")
        self.assertEqual(len(digest), 64)
        self.assertNotIn("secret-token", digest)

    def test_google_claim_validation_accepts_expected_identity(self) -> None:
        claims = {
            "iss": "https://accounts.google.com",
            "aud": "client-id",
            "exp": int(time.time()) + 300,
            "nonce": "expected-nonce",
            "email_verified": "true",
            "sub": "google-subject",
            "email": "owner@example.com",
        }
        _validate_google_claims(claims, "client-id", "expected-nonce")

    def test_google_claim_validation_rejects_wrong_audience(self) -> None:
        claims = {
            "iss": "accounts.google.com",
            "aud": "another-client",
            "exp": int(time.time()) + 300,
            "nonce": "expected-nonce",
            "email_verified": True,
            "sub": "google-subject",
            "email": "owner@example.com",
        }
        with self.assertRaises(AuthenticationError):
            _validate_google_claims(claims, "client-id", "expected-nonce")

    def test_google_claim_validation_rejects_nonce_replay(self) -> None:
        claims = {
            "iss": "accounts.google.com",
            "aud": "client-id",
            "exp": int(time.time()) + 300,
            "nonce": "stale-nonce",
            "email_verified": True,
            "sub": "google-subject",
            "email": "owner@example.com",
        }
        with self.assertRaises(AuthenticationError):
            _validate_google_claims(claims, "client-id", "expected-nonce")

    @patch("app.auth.transaction")
    @patch("app.auth.cookie_value", return_value="session-token")
    @patch("app.auth.get_settings", return_value=settings())
    def test_session_last_seen_write_is_throttled(
        self,
        _get_settings: MagicMock,
        _cookie_value: MagicMock,
        transaction: MagicMock,
    ) -> None:
        cursor = MagicMock()
        cursor.fetchone.return_value = {
            "id": 1,
            "email": "owner@example.com",
            "display_name": "Owner",
            "avatar_url": None,
            "role": "admin",
            "csrf_token": "csrf",
            "expires_at": None,
            "should_touch": 0,
        }
        connection = transaction.return_value.__enter__.return_value
        connection.cursor.return_value.__enter__.return_value = cursor

        user = current_user("cookie")

        self.assertTrue(user["is_admin"])
        self.assertNotIn("should_touch", user)
        self.assertEqual(cursor.execute.call_count, 1)

    def test_existing_session_revokes_removed_admin_and_uses_non_admin_default(self) -> None:
        for remaining in ((), ("another@example.com",)):
            with self.subTest(remaining=remaining), patch("app.auth.get_settings", return_value=replace(
                settings(), admin_emails=remaining,
            )), patch("app.auth.transaction") as transaction:
                cursor = transaction.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
                cursor.fetchone.return_value = {
                    "id": 1, "email": "Owner@example.com", "role": "admin",
                    "csrf_token": "original-csrf", "general_audience": None, "should_touch": False,
                }
                user = current_user("anishelf_session=session-token")
                self.assertEqual(user["role"], "user")
                self.assertFalse(user["is_admin"])
                self.assertTrue(user["general_audience"])
                self.assertEqual(user["csrf_token"], "original-csrf")
                query, params = cursor.execute.call_args.args
                self.assertIn("UPDATE users SET role = 'user'", query)
                self.assertIn("AND role = 'admin' AND BINARY email = BINARY %s", query)
                self.assertEqual(params, (1, "Owner@example.com"))

    def test_session_uses_effective_role_without_overwriting_explicit_preferences(self) -> None:
        for config, stored, expected in (
            (settings(), "admin", "admin"),
            (settings(), "user", "user"),  # A new grant requires a verified login.
            (replace(settings(False), admin_emails=()), "admin", "admin"),
            (replace(settings(), admin_emails=()), "admin", "user"),
        ):
            with self.subTest(config=config.cloud_mode, stored=stored, expected=expected), patch(
                "app.auth.get_settings", return_value=config,
            ), patch("app.auth.transaction") as transaction:
                cursor = transaction.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
                cursor.fetchone.return_value = {
                    "id": 1, "email": " OWNER@example.com ", "role": stored,
                    "general_audience": False, "content_mode": "all", "should_touch": False,
                }
                user = current_user("anishelf_session=session-token")
                self.assertEqual(user["role"], expected)
                self.assertFalse(user["general_audience"])
                self.assertEqual(cursor.execute.call_count, 2 if stored != expected else 1)

    def test_verified_relogin_syncs_db_role_with_list_including_empty_cloud_list(self) -> None:
        claims = {"sub": "google-subject", "email": " OWNER@EXAMPLE.COM "}
        for config, role, assignment in (
            (settings(), "admin", "role = VALUES(role)"),
            (replace(settings(), admin_emails=("different@example.com",)), "user", "role = VALUES(role)"),
            (replace(settings(), admin_emails=()), "user", "role = VALUES(role)"),
            (replace(settings(False), admin_emails=()), "admin", "role = role"),
        ):
            with self.subTest(role=role, assignment=assignment), patch("app.auth.transaction") as transaction:
                cursor = transaction.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
                cursor.fetchone.return_value = {"id": 1, "role": role}
                user = _upsert_user(claims, config)
                sql, params = cursor.execute.call_args_list[0].args
                self.assertTrue(sql.endswith(assignment))
                self.assertEqual(params[1], "owner@example.com")
                self.assertEqual(params[-1], "admin" if config.admin_emails == ("owner@example.com",) else "user")
                self.assertEqual(user["is_admin"], role == "admin")


if __name__ == "__main__":
    unittest.main()
