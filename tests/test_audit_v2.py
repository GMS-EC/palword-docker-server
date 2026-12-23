"""Auditoría end-to-end de v2.0.0: Explorador de Archivos, Respaldos, Webhooks, Admin, Consola y disco."""

import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import get_app_version, settings
from app.core.database import db
from app.core.file_manager import file_manager
from app.core.instance_registry import instance_registry
from app.core.rbac_manager import rbac_manager
from app.core.security import SESSION_COOKIE_NAME, create_session_token
from app.main import app


class TestAuditV2Endpoints(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "data"
        self.pw_dir = self.data_dir / "server"
        self.bkp_dir = self.data_dir / "backups"
        self.pw_dir.mkdir(parents=True, exist_ok=True)
        self.bkp_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / ".pw_state" / "test_v2.db"

        self._orig_data_dir = settings.data_dir
        self._orig_pw_dir = settings.palworld_data_dir
        self._orig_bkp_dir = settings.backups_dir
        self._orig_state_dir = settings.state_dir
        self._orig_fm_custom = file_manager._custom_base_dir

        settings.data_dir = self.data_dir
        settings.palworld_data_dir = self.pw_dir
        settings.backups_dir = self.bkp_dir
        settings.state_dir = self.data_dir / ".pw_state"
        file_manager._custom_base_dir = None

        instance_registry.reset()
        db.rebind(self.db_path, secret_key="audit-v2-secret-key")
        rbac_manager.bootstrap_defaults(settings)

        self.owner_user = rbac_manager.create_user(
            username="owner_audit",
            password="OwnerPassword123!",
            role_id="owner",
            is_owner=True,
        )
        self.viewer_user = rbac_manager.create_user(
            username="viewer_audit",
            password="ViewerPassword123!",
            role_id="viewer",
            is_owner=False,
        )

        self.owner_token = create_session_token(
            username=self.owner_user["username"],
            user_id=int(self.owner_user["id"]),
            role="owner",
            token_version=int(self.owner_user["token_version"]),
        )
        self.viewer_token = create_session_token(
            username=self.viewer_user["username"],
            user_id=int(self.viewer_user["id"]),
            role="viewer",
            token_version=int(self.viewer_user["token_version"]),
        )

        self.client = TestClient(app)
        self.owner_cookies = {SESSION_COOKIE_NAME: self.owner_token}
        self.viewer_cookies = {SESSION_COOKIE_NAME: self.viewer_token}

    def tearDown(self) -> None:
        instance_registry.reset()
        db.close()
        settings.data_dir = self._orig_data_dir
        settings.palworld_data_dir = self._orig_pw_dir
        settings.backups_dir = self._orig_bkp_dir
        settings.state_dir = self._orig_state_dir
        file_manager._custom_base_dir = self._orig_fm_custom
        self.tmp.cleanup()

    def test_version_login_and_index_rendering(self) -> None:
        self.assertEqual(get_app_version(), "2.0.1")
        res_login = self.client.get("/login")
        self.assertEqual(res_login.status_code, 200)
        self.assertIn("logo.svg", res_login.text)
        self.assertNotIn("logo.png", res_login.text)

        res_index = self.client.get("/", cookies=self.owner_cookies)
        self.assertEqual(res_index.status_code, 200)
        self.assertIn("tab-backups", res_index.text)
        self.assertIn("tab-webhooks", res_index.text)
        self.assertNotIn("tab-installer", res_index.text)
        self.assertNotIn("Ir al Instalador", res_index.text)

    def test_disk_usage_deduplicates_overlapping_paths(self) -> None:
        f1 = self.pw_dir / "world.bin"
        f1.write_bytes(b"A" * 4096)
        f2 = self.bkp_dir / "bak.tar.gz"
        f2.write_bytes(b"B" * 2048)
        total = settings.get_app_disk_usage_bytes(force_refresh=True)
        self.assertGreaterEqual(total, 4096 + 2048)
        # Ensure we didn't double-count the 6144 bytes inside data_dir
        actual_sum = sum(p.stat().st_size for p in self.data_dir.rglob("*") if p.is_file())
        self.assertEqual(total, actual_sum)

    def test_file_explorer_full_lifecycle_and_security(self) -> None:
        c = self.client
        ck = self.owner_cookies

        # RBAC: viewer denied on write/delete
        r_forbid = c.post("/api/files/folder", json={"path": "nope"}, cookies=self.viewer_cookies)
        self.assertEqual(r_forbid.status_code, 403)

        # Create folder & file with spaces
        self.assertEqual(c.post("/api/files/folder", json={"path": "my folder"}, cookies=ck).status_code, 200)
        self.assertEqual(c.post("/api/files/create", json={"path": "my folder/note test.txt"}, cookies=ck).status_code, 200)

        # Save & read text
        r_save = c.post("/api/files/save", json={"path": "my folder/note test.txt", "content": "hola palworld"}, cookies=ck)
        self.assertEqual(r_save.status_code, 200)
        r_read = c.get("/api/files/content", params={"path": "my folder/note test.txt"}, cookies=ck)
        self.assertEqual(r_read.status_code, 200)
        self.assertEqual(r_read.json()["content"], "hola palworld")

        # List directory
        r_list = c.get("/api/files/list", params={"path": "my folder"}, cookies=ck)
        self.assertEqual(r_list.status_code, 200)
        names = [it["name"] for it in r_list.json()["items"]]
        self.assertIn("note test.txt", names)

        # Binary file rejection (400)
        bin_path = self.pw_dir / "binary.dat"
        bin_path.write_bytes(b"ELF\x00\x01\x02\x03")
        r_bin = c.get("/api/files/content", params={"path": "binary.dat"}, cookies=ck)
        self.assertEqual(r_bin.status_code, 400)

        # >5MB file rejection (400)
        big_path = self.pw_dir / "huge.txt"
        big_path.write_bytes(b"x" * (5 * 1024 * 1024 + 10))
        r_big = c.get("/api/files/content", params={"path": "huge.txt"}, cookies=ck)
        self.assertEqual(r_big.status_code, 400)

        # Normal upload & download
        r_up = c.post("/api/files/upload", data={"path": ""}, files={"file": ("up.txt", b"payload", "text/plain")}, cookies=ck)
        self.assertEqual(r_up.status_code, 200)
        r_dl = c.get("/api/files/download", params={"path": "up.txt"}, cookies=ck)
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(r_dl.content, b"payload")

        # Rename
        r_ren = c.post("/api/files/rename", json={"path": "up.txt", "new_name": "renamed.txt"}, cookies=ck)
        self.assertEqual(r_ren.status_code, 200)

        # Compress & Unzip
        r_zip = c.post("/api/files/compress", json={"path": "renamed.txt"}, cookies=ck)
        self.assertEqual(r_zip.status_code, 200)
        r_unzip = c.post("/api/files/unzip", json={"path": "renamed.txt.zip", "target_dir": "extracted"}, cookies=ck)
        self.assertEqual(r_unzip.status_code, 200)

        # ZipSlip blocked
        evil_zip = self.pw_dir / "evil.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../escape.txt", "evil")
        r_slip = c.post("/api/files/unzip", json={"path": "evil.zip", "target_dir": "extracted"}, cookies=ck)
        self.assertEqual(r_slip.status_code, 400)

        # Path traversal blocked
        r_trav = c.get("/api/files/content", params={"path": "../../etc/passwd"}, cookies=ck)
        self.assertEqual(r_trav.status_code, 403)

        # Async jobs status endpoint
        r_job = c.get("/api/files/jobs/status", cookies=ck)
        self.assertEqual(r_job.status_code, 200)

        # Delete file & folder (in global root before registering secondary instances)
        self.assertEqual(c.delete("/api/files/delete", params={"path": "renamed.txt"}, cookies=ck).status_code, 200)
        self.assertEqual(c.delete("/api/files/delete", params={"path": "my folder"}, cookies=ck).status_code, 200)

        # Multi-instance isolation
        instance_registry.register("srv_a", {"name": "Server A", "alt_save_dir": "SaveA"})
        instance_registry.register("srv_b", {"name": "Server B", "alt_save_dir": "SaveB"})
        c.post("/api/files/create", json={"path": "only_a.txt"}, cookies=ck, headers={"X-Pw-Instance": "srv_a"})
        list_b = c.get("/api/files/list", cookies=ck, headers={"X-Pw-Instance": "srv_b"}).json()["items"]
        self.assertNotIn("only_a.txt", [it["name"] for it in list_b])

    def test_backups_policy_create_download_delete(self) -> None:
        c = self.client
        ck = self.owner_cookies

        # Policy save & read
        r_pol = c.post("/api/backups/policy", json={
            "auto_backup_enabled": True,
            "auto_backup_interval_hours": 12,
            "backup_max_count": 15,
            "pre_command": "Broadcast Respaldo iniciando",
            "pre_command_delay_seconds": 10,
            "post_command": "Broadcast Respaldo completado",
        }, cookies=ck)
        self.assertEqual(r_pol.status_code, 200)
        self.assertEqual(r_pol.json()["policy"]["backup_max_count"], 15)

        r_get = c.get("/api/backups", cookies=ck)
        self.assertEqual(r_get.status_code, 200)
        self.assertIn("backups", r_get.json())
        self.assertIn("policy", r_get.json())

        # Create dummy save dir and backup
        sg = self.pw_dir / "Pal" / "Saved" / "SaveGames"
        sg.mkdir(parents=True, exist_ok=True)
        (sg / "Level.sav").write_bytes(b"SAVDATA")

        r_cr = c.post("/api/backups/create", json={"name": "audit_snap"}, cookies=ck)
        self.assertEqual(r_cr.status_code, 200)
        fname = r_cr.json()["filename"]

        # Download via path route
        r_dl = c.get(f"/api/backups/download/{fname}", cookies=ck)
        self.assertEqual(r_dl.status_code, 200)

        # Delete via POST /api/backups/delete
        r_del = c.post("/api/backups/delete", json={"filename": fname}, cookies=ck)
        self.assertEqual(r_del.status_code, 200)
        self.assertTrue(r_del.json()["success"])

    def test_webhooks_autosave_and_admin_diagnostics(self) -> None:
        c = self.client
        ck = self.owner_cookies

        # Save Discord webhook URL and event toggle
        r_wh = c.post("/api/webhooks/config", json={
            "language": "en",
            "discord": {"enabled": True, "webhook_url": "https://discord.com/api/webhooks/123/abc"},
            "events": {"player_join": False},
        }, cookies=ck)
        self.assertEqual(r_wh.status_code, 200)
        r_get = c.get("/api/webhooks/config", cookies=ck)
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(r_get.json()["language"], "en")
        self.assertFalse(r_get.json()["events"]["player_join"])

        # Diagnostics alias endpoint
        r_diag = c.get("/api/diagnostics/analyze", cookies=ck)
        self.assertEqual(r_diag.status_code, 200)

        # System monitor endpoint
        r_mon = c.get("/api/system/monitor", cookies=ck)
        self.assertEqual(r_mon.status_code, 200)

        # Activity clear
        r_act = c.post("/api/activity/clear", cookies=ck)
        self.assertEqual(r_act.status_code, 200)


if __name__ == "__main__":
    unittest.main()
