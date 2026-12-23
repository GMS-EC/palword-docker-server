"""Pruebas de duración, persistencia de SECRET_KEY e invalidación de sesión pw_session."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.config import Settings
from app.core import database as db_module
from app.core import security
from app.core.database import PalDatabase
from app.core.rbac_manager import RBACManager


class TestSessionPersistence(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / ".pw_state"
        self.db_path = self.state_dir / "palworldmanager.db"
        self.db = PalDatabase(
            db_path=self.db_path,
            secret_key="session-test-secret",
            auto_init=True,
            persistent_connections=True,
        )
        self.rbac = RBACManager(db_instance=self.db)
        self.rbac.bootstrap_defaults(
            SimpleNamespace(admin_user="owner1", admin_password="OwnerPassword123!")
        )
        self.orig_db = db_module.db
        db_module.db = self.db

        self.orig_secret = security.settings.secret_key
        security.settings.secret_key = "session-test-secret"

    def tearDown(self) -> None:
        security.settings.secret_key = self.orig_secret
        db_module.db = self.orig_db
        self.db.close()
        self.tmp.cleanup()

    def test_session_duration_is_at_least_seven_days(self) -> None:
        seven_days = 7 * 24 * 60 * 60
        self.assertGreaterEqual(security.SESSION_DURATION_SECONDS, seven_days)
        self.assertEqual(
            security.SESSION_TIMEOUT_MINUTES,
            security.SESSION_DURATION_SECONDS // 60,
        )

    def test_v2_token_survives_until_expiry_and_expires_after_ttl(self) -> None:
        owner = self.rbac.get_user_by_username("owner1")
        assert owner is not None
        now = int(time.time())
        with mock.patch.object(security.time, "time", return_value=now):
            tok = security.create_session_token(
                username=owner["username"],
                user_id=int(owner["id"]),
                role=str(owner["role_id"]),
                token_version=int(owner["token_version"]),
            )
        self.assertTrue(tok.startswith(security.SESSION_V2_PREFIX))

        # Valid after 1 hour, 24 hours, and 6d 23h
        for delta in (3600, 86400, security.SESSION_DURATION_SECONDS - 3600):
            with mock.patch.object(security.time, "time", return_value=now + delta):
                payload = security.get_session_payload(tok)
                self.assertIsNotNone(payload, f"Token expired prematurely at +{delta}s")
                self.assertEqual(payload["username"], owner["username"])

        # Expired after TTL
        with mock.patch.object(
            security.time,
            "time",
            return_value=now + security.SESSION_DURATION_SECONDS + 10,
        ):
            self.assertIsNone(security.get_session_payload(tok))

    def test_logout_revokes_token_immediately(self) -> None:
        owner = self.rbac.get_user_by_username("owner1")
        assert owner is not None
        tok = security.create_session_token(
            username=owner["username"],
            user_id=int(owner["id"]),
            role=str(owner["role_id"]),
            token_version=int(owner["token_version"]),
        )
        self.db.record_user_session(int(owner["id"]), tok, method="password")
        self.assertIsNotNone(security.get_session_payload(tok))

        self.assertTrue(security.revoke_session_token(tok))
        self.assertIsNone(security.get_session_payload(tok))
        self.assertTrue(self.db.is_session_revoked_by_token(tok))

    def test_password_change_invalidates_token_immediately(self) -> None:
        user = self.rbac.create_user("alice", "InitialPass123!", "operator", instances=["main"])
        tok = security.create_session_token(
            username=user["username"],
            user_id=int(user["id"]),
            role=str(user["role_id"]),
            token_version=int(user["token_version"]),
        )
        self.assertIsNotNone(security.get_session_payload(tok))

        updated = self.rbac.change_user_password(int(user["id"]), "UpdatedPass456!")
        self.assertEqual(updated["token_version"], user["token_version"] + 1)
        self.assertIsNone(security.get_session_payload(tok))

    def test_secret_key_persists_across_settings_reloads(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {
                "PW_STATE_DIR": td,
                "PW_DB_PATH": str(Path(td) / "pw.db"),
                "SECRET_KEY": "",
                "PW_SKIP_DOTENV": "1",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                s1 = Settings()
                k1 = s1.ensure_persisted_secret_key()
                key_file = Path(td) / ".secret_key"
                self.assertTrue(key_file.exists())
                self.assertEqual(key_file.read_text(encoding="utf-8").strip(), k1)

                s2 = Settings()
                k2 = s2.ensure_persisted_secret_key()
                self.assertEqual(k1, k2)


if __name__ == "__main__":
    unittest.main()
