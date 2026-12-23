"""Pruebas de RBAC, anti-lockout, anti-escalada y revocación inmediata por token_version."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.core.database import PalDatabase
from app.core.rbac_manager import (
    AntiLockoutError,
    RBACError,
    RBACManager,
    hash_password,
    verify_password,
)


class TestRBAC(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "palworldmanager.db"
        self.db = PalDatabase(db_path=self.db_path, secret_key="rbac-test-secret", auto_init=True, persistent_connections=True)
        self.rbac = RBACManager(db_instance=self.db)
        self.rbac.bootstrap_defaults(SimpleNamespace(admin_user="owner1", admin_password="OwnerPassword123!"))

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_password_hashing_and_verification(self) -> None:
        h = hash_password("MyStrongPass123!")
        self.assertTrue(h.startswith("pbkdf2_sha256$"))
        self.assertTrue(verify_password("MyStrongPass123!", h))
        self.assertFalse(verify_password("WrongPass!", h))

    def test_system_roles_and_custom_role(self) -> None:
        role_ids = {r["id"] for r in self.rbac.list_roles()}
        self.assertTrue({"owner", "admin", "operator", "moderator", "viewer"}.issubset(role_ids))

        custom = self.rbac.create_role("ModManager", ["mods", "logs"], description="Solo mods")
        self.assertEqual(custom["id"], "modmanager")
        with self.assertRaises(RBACError):
            self.rbac.delete_role("owner")

    def test_anti_lockout_protects_last_owner(self) -> None:
        owner = self.rbac.get_user_by_username("owner1")
        assert owner is not None
        with self.assertRaises(AntiLockoutError):
            self.rbac.delete_user(owner["id"])
        with self.assertRaises(AntiLockoutError):
            self.rbac.set_user_active(owner["id"], False)

    def test_anti_escalation_and_token_version_bump(self) -> None:
        mod = self.rbac.create_user("moduser", "ModPass1234!", "moderator", instances=["main"])
        actor = {"legacy_full_access": False, "user": mod}
        ok, _ = self.rbac.check_grant_permissions_allowed(actor, ["users.manage"], instance_id="main")
        self.assertFalse(ok)
        ok_inst, _ = self.rbac.check_grant_instances_allowed(actor, ["*"])
        self.assertFalse(ok_inst)

        old_tv = mod["token_version"]
        updated = self.rbac.change_user_password(mod["id"], "NewModPass5678!")
        self.assertEqual(updated["token_version"], old_tv + 1)


if __name__ == "__main__":
    unittest.main()
