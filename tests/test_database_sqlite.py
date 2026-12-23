"""Pruebas de persistencia SQLite WAL, cifrado enc1$, conexiones thread-local y migración JSON."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.core.database import (
    ENC_PREFIX,
    EXPECTED_TABLES,
    PalDatabase,
    decrypt_secret,
    encrypt_secret,
)


class TestDatabaseSqlite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / ".pw_state" / "palworldmanager.db"
        self.secret = "test-secret-key-palworld-123456"
        self.db = PalDatabase(db_path=self.db_path, secret_key=self.secret, auto_init=True, persistent_connections=True)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_wal_schema_and_integrity(self) -> None:
        self.assertEqual(self.db.get_journal_mode(), "wal")
        self.assertEqual(self.db.check_integrity(), "ok")
        tables = set(self.db.list_tables())
        for expected in EXPECTED_TABLES:
            self.assertIn(expected, tables)

    def test_encrypt_decrypt_roundtrip_and_idempotency(self) -> None:
        plain = "SuperSecret!Palworld#2026"
        enc = encrypt_secret(plain, secret_key=self.secret)
        self.assertTrue(enc.startswith(ENC_PREFIX))
        self.assertEqual(encrypt_secret(enc, secret_key=self.secret), enc)
        self.assertEqual(decrypt_secret(enc, secret_key=self.secret), plain)
        self.assertEqual(decrypt_secret(enc, secret_key="wrong-key"), "")

    def test_rebind_and_close_releases_file(self) -> None:
        self.db.set_meta("k1", "v1")
        other_path = self.root / "other" / "palworldmanager.db"
        self.db.rebind(other_path, secret_key=self.secret)
        self.assertIsNone(self.db.get_meta("k1"))
        self.db.set_meta("k2", "v2")
        self.assertEqual(self.db.get_meta("k2"), "v2")

    def test_legacy_json_migration_is_idempotent(self) -> None:
        pw_dir = self.root / "pw_data"
        data_dir = self.root / "data"
        state_dir = self.root / "state"
        pw_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)

        (pw_dir / "pal_panel_config.json").write_text(
            json.dumps({"server_name": "PalTest", "admin_server_password": "secret-admin", "max_players": 16}),
            encoding="utf-8",
        )
        (pw_dir / "pal_players.json").write_text(
            json.dumps({"76561198000000001": {"name": "TamerOne", "steam_id": "76561198000000001", "level": 42}}),
            encoding="utf-8",
        )
        (data_dir / "tasks.json").write_text(
            json.dumps([{"id": "t1", "name": "Backup", "action": "backup", "schedule_type": "interval", "interval_value": 6, "interval_unit": "hours"}]),
            encoding="utf-8",
        )

        fake_settings = SimpleNamespace(
            db_path=state_dir / "palworldmanager.db",
            state_dir=state_dir,
            palworld_data_dir=pw_dir,
            data_dir=data_dir,
            secret_key=self.secret,
            server_port=8211,
            query_port=27015,
            rcon_port=25575,
            max_players=32,
        )

        r1 = self.db.migrate_legacy_json(fake_settings)
        self.assertTrue(r1["done"])
        self.assertEqual(r1["counts"]["players"], 1)
        self.assertEqual(r1["counts"]["tasks"], 1)
        self.assertIsNotNone(r1["backup_dir"])

        r2 = self.db.migrate_legacy_json(fake_settings)
        self.assertTrue(r2["skipped"])
        self.assertTrue(r2["already_migrated"])


if __name__ == "__main__":
    unittest.main()
