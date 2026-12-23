"""Pruebas de regresión para el endurecimiento de seguridad v2.0 (audit/v2.0-hardening)."""

from __future__ import annotations

import asyncio
import io
import os
import sqlite3
import stat
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import settings
from app.core.backup_manager import backup_manager
from app.core.database import db
from app.core.file_manager import file_manager
from app.core.instance_context import reset_current_instance_id, set_current_instance_id
from app.core.instance_registry import instance_registry
from app.core.mfa import generate_totp_secret
from app.core.pal_settings_manager import pal_settings_manager
from app.core.process_manager import process_manager
from app.core.rbac_manager import rbac_manager
from app.core.rcon_client import PalRconClient
from app.core.security import (
    SESSION_COOKIE_NAME,
    create_session_token,
    validate_discord_webhook_url,
    validate_outbound_host,
    validate_telegram_chat_id,
    validate_telegram_token,
)
from app.core.webhook_manager import webhook_manager
from app.main import app, _safe_json_for_html


class TestAuditV2Hardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.pw_dir = self.root / "server"
        self.bkp_dir = self.root / "backups"
        self.data_dir = self.root / "data"
        self.pw_dir.mkdir(parents=True, exist_ok=True)
        self.bkp_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self._orig_pw_dir = settings.palworld_data_dir
        self._orig_bkp_dir = settings.backups_dir
        self._orig_data_dir = settings.data_dir
        self._orig_state_dir = settings.state_dir
        self._orig_secret = settings.secret_key
        self._orig_fm_base = file_manager._custom_base_dir
        self._orig_ps_dir = pal_settings_manager._custom_config_dir
        self._orig_ps_file = pal_settings_manager._custom_settings_file
        self._orig_runtime = dict(settings.runtime_config)

        settings.palworld_data_dir = self.pw_dir
        settings.backups_dir = self.bkp_dir
        settings.data_dir = self.data_dir
        settings.state_dir = self.data_dir / ".pw_state"
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        settings.secret_key = "test-hardening-secret-key-0123456789abcdef"
        settings.runtime_config["secret_key"] = settings.secret_key
        settings.runtime_config["disk_quota_gb"] = 0.0
        file_manager._custom_base_dir = None
        pal_settings_manager._custom_config_dir = None
        pal_settings_manager._custom_settings_file = None

        db.rebind(settings.state_dir / "palworldmanager.db", secret_key=settings.secret_key)
        rbac_manager.bootstrap_defaults(settings)
        instance_registry.reset()
        instance_registry.register("inst_a", {"name": "Instancia A", "alt_save_dir": "SaveA", "server_port": 8211, "query_port": 27015, "rcon_port": 25575, "rest_api_port": 8212})
        instance_registry.register("inst_b", {"name": "Instancia B", "alt_save_dir": "SaveB", "server_port": 8213, "query_port": 27016, "rcon_port": 25576, "rest_api_port": 8213})

        self.owner = rbac_manager.create_user(
            username="owner_h",
            password="OwnerPassword!123",
            role_id="owner",
            is_owner=True,
            instances=["*"],
        )
        self.admin = rbac_manager.create_user(
            username="admin_h",
            password="AdminPassword!123",
            role_id="admin",
            is_owner=False,
            instances=["*"],
        )
        self.viewer = rbac_manager.create_user(
            username="viewer_h",
            password="ViewerPassword!123",
            role_id="viewer",
            is_owner=False,
            instances=["inst_b"],
        )
        self.user_b = rbac_manager.create_user(
            username="user_b",
            password="UserBPassword!123",
            role_id="moderator",
            is_owner=False,
            instances=["inst_b"],
            permissions_override={"files": True, "backups": True, "settings": True, "instances": True, "tasks": True, "console": True},
        )

        self.owner_tok = create_session_token("owner_h", user_id=self.owner["id"], role="owner", token_version=self.owner["token_version"])
        self.admin_tok = create_session_token("admin_h", user_id=self.admin["id"], role="admin", token_version=self.admin["token_version"])
        self.viewer_tok = create_session_token("viewer_h", user_id=self.viewer["id"], role="viewer", token_version=self.viewer["token_version"])
        self.user_b_tok = create_session_token("user_b", user_id=self.user_b["id"], role="moderator", token_version=self.user_b["token_version"])

        self.client = TestClient(app)

    def tearDown(self) -> None:
        instance_registry.reset()
        settings.palworld_data_dir = self._orig_pw_dir
        settings.backups_dir = self._orig_bkp_dir
        settings.data_dir = self._orig_data_dir
        settings.state_dir = self._orig_state_dir
        settings.secret_key = self._orig_secret
        settings.runtime_config.clear()
        settings.runtime_config.update(self._orig_runtime)
        file_manager._custom_base_dir = self._orig_fm_base
        pal_settings_manager._custom_config_dir = self._orig_ps_dir
        pal_settings_manager._custom_settings_file = self._orig_ps_file
        db.close()
        self._tmp.cleanup()

    def _client_as(self, token: str) -> TestClient:
        c = TestClient(app)
        c.cookies.set(SESSION_COOKIE_NAME, token)
        return c

    def test_x_pw_instance_manipulation_rejected(self) -> None:
        c_owner = self._client_as(self.owner_tok)
        # Invalid format -> 400
        r_bad = c_owner.get("/api/files/list", headers={"X-Pw-Instance": "../etc"})
        self.assertEqual(r_bad.status_code, 400)

        # Nonexistent instance -> 404 (never falls back to global root)
        r_missing = c_owner.get("/api/files/list", headers={"X-Pw-Instance": "ghost_inst"})
        self.assertEqual(r_missing.status_code, 404)

        # Unregistered "main" when inst_a/inst_b exist -> 404
        r_main = c_owner.get("/api/files/list", headers={"X-Pw-Instance": "main"})
        self.assertEqual(r_main.status_code, 404)

        # Out-of-scope instance -> 403
        c_b = self._client_as(self.user_b_tok)
        r_scope = c_b.get("/api/files/list", headers={"X-Pw-Instance": "inst_a"})
        self.assertEqual(r_scope.status_code, 403)

        # Backup manager also refuses nonexistent instance
        self.assertIsNone(backup_manager._resolve_saved_dir("ghost_inst"))

    def test_post_login_blocks_totp_bypass(self) -> None:
        secret = generate_totp_secret()
        db.enable_user_totp(int(self.admin["id"]), secret, [])

        r = self.client.post("/login", data={"username": "admin_h", "password": "AdminPassword!123"})
        self.assertEqual(r.status_code, 403)
        self.assertNotIn(SESSION_COOKIE_NAME, r.cookies)

    def test_secret_key_not_leaked_and_runtime_admin_keys_enforced(self) -> None:
        c_owner = self._client_as(self.owner_tok)
        r_cfg = c_owner.get("/api/config")
        self.assertEqual(r_cfg.status_code, 200)
        self.assertNotIn("secret_key", r_cfg.json())

        r_set = c_owner.get("/api/settings", headers={"X-Pw-Instance": "inst_a"})
        self.assertEqual(r_set.status_code, 200)
        self.assertNotIn("secret_key", r_set.json().get("runtime_config", {}))

        # Cannot overwrite secret_key even as owner
        r_ow = c_owner.post("/api/config", json={"secret_key": "hacked"})
        self.assertEqual(r_ow.status_code, 403)

        # Non-admin blocked from disk_quota_gb and mem_limit_gb
        c_b = self._client_as(self.user_b_tok)
        r_q = c_b.post("/api/config", json={"disk_quota_gb": 0}, headers={"X-Pw-Instance": "inst_b"})
        self.assertEqual(r_q.status_code, 403)
        r_m = c_b.post("/api/config", json={"mem_limit_gb": 999}, headers={"X-Pw-Instance": "inst_b"})
        self.assertEqual(r_m.status_code, 403)

    def test_admin_cannot_modify_owner_account(self) -> None:
        c_admin = self._client_as(self.admin_tok)
        r_pw = c_admin.post(f"/api/users/{self.owner['id']}/password", json={"new_password": "NewPassword!999"})
        self.assertEqual(r_pw.status_code, 403)
        r_upd = c_admin.put(f"/api/users/{self.owner['id']}", json={"display_name": "Pwned"})
        self.assertEqual(r_upd.status_code, 403)
        r_del = c_admin.delete(f"/api/users/{self.owner['id']}")
        self.assertEqual(r_del.status_code, 403)

        # Self password change for non-owner requires current_password
        r_self = c_admin.post(f"/api/users/{self.admin['id']}/password", json={"new_password": "NewPassword!999"})
        self.assertEqual(r_self.status_code, 400)

    def test_ssrf_and_egress_validators(self) -> None:
        # Discord Webhook
        with self.assertRaises(ValueError):
            validate_discord_webhook_url("http://127.0.0.1:8212/v1/api/shutdown")
        with self.assertRaises(ValueError):
            validate_discord_webhook_url("https://169.254.169.254/latest/meta-data/")
        with self.assertRaises(ValueError):
            validate_discord_webhook_url("https://evil.example.com/api/webhooks/123/abc")
        ok_url = "https://discord.com/api/webhooks/1234567890/AbCdEf_123456"
        self.assertEqual(validate_discord_webhook_url(ok_url), ok_url)

        # Outbound host / SMTP
        with self.assertRaises(ValueError):
            validate_outbound_host("127.0.0.1", 25, resolve_dns=False)
        with self.assertRaises(ValueError):
            validate_outbound_host("169.254.169.254", 80, resolve_dns=False)
        with self.assertRaises(ValueError):
            validate_outbound_host("10.0.0.1", 587, resolve_dns=False)
        with self.assertRaises(ValueError):
            validate_outbound_host("smtp.gmail.com", 99999, resolve_dns=False)

        # Telegram
        with self.assertRaises(ValueError):
            validate_telegram_token("12345:abc/../../getMe")
        with self.assertRaises(ValueError):
            validate_telegram_chat_id("12345?extra=1")
        self.assertEqual(validate_telegram_chat_id("-1001234567890"), "-1001234567890")

        # Webhooks public config masks secrets
        webhook_manager.save_config({
            "discord": {"enabled": True, "webhook_url": ok_url},
        })
        pub = webhook_manager.get_public_config()
        self.assertEqual(pub["discord"]["webhook_url"], "")
        self.assertTrue(pub["discord"]["has_webhook_url"])

        # Partial auto-save (e.g., toggling event or language) preserves masked secret
        webhook_manager.save_config({"language": "en", "events": {"server_start": False}})
        reloaded = webhook_manager.load_config()
        self.assertEqual(reloaded["discord"]["webhook_url"], ok_url)
        pub2 = webhook_manager.get_public_config()
        self.assertEqual(pub2["discord"]["webhook_url"], "")
        self.assertTrue(pub2["discord"]["has_webhook_url"])

        # Playit.gg public_address validation
        c_owner = self._client_as(self.owner_tok)
        r_bad_playit = c_owner.put("/api/instances/inst_a", json={"public_address": "http://bad.host:99999"})
        self.assertEqual(r_bad_playit.status_code, 400)
        r_bad_ctrl = c_owner.put("/api/instances/inst_a", json={"public_address": "play.gg\t8211"})
        self.assertEqual(r_bad_ctrl.status_code, 400)
        r_ok_playit = c_owner.put("/api/instances/inst_a", json={"public_address": "pal.joinmc.link:19132"})
        self.assertEqual(r_ok_playit.status_code, 200)

    def test_palworld_settings_ini_injection_blocked(self) -> None:
        # Newline injection
        with self.assertRaises(ValueError):
            pal_settings_manager.format_value("ServerName", "Test\nPublicPort=1337")
        # Parenthesis injection on non-array key
        formatted = pal_settings_manager.format_value("ServerName", "(x),ServerPlayerMaxNum=500,y=(z)")
        self.assertTrue(formatted.startswith('"') and formatted.endswith('"'))
        # Difficulty allowlist
        with self.assertRaises(ValueError):
            pal_settings_manager.format_value("Difficulty", "None,ServerPlayerMaxNum=500")
        # Case-insensitive admin key bypass in RAW mode
        c_b = self._client_as(self.user_b_tok)
        raw_payload = '[/Script/Pal.PalGameWorldSettings]\nOptionSettings=(publicport=9999)\n'
        r_raw = c_b.post("/api/settings/raw", content=raw_payload, headers={"X-Pw-Instance": "inst_b", "Content-Type": "text/plain"})
        self.assertEqual(r_raw.status_code, 403)

    def test_rbac_url_instance_id_and_activity_and_tasks_run(self) -> None:
        c_b = self._client_as(self.user_b_tok)
        # user_b has 'instances' on inst_b, NOT on inst_a -> sending X-Pw-Instance: inst_b cannot modify inst_a
        r_upd = c_b.put("/api/instances/inst_a", json={"name": "Hijacked"}, headers={"X-Pw-Instance": "inst_b"})
        self.assertEqual(r_upd.status_code, 403)
        r_del = c_b.delete("/api/instances/inst_a", headers={"X-Pw-Instance": "inst_b"})
        self.assertEqual(r_del.status_code, 403)

        # Viewer cannot clear audit activity log
        c_v = self._client_as(self.viewer_tok)
        r_clr = c_v.post("/api/activity/clear", headers={"X-Pw-Instance": "inst_b"})
        self.assertEqual(r_clr.status_code, 403)

        # Ad-hoc /api/tasks/run validates action and blocks unpermitted power action
        r_bad_act = c_b.post("/api/tasks/run", json={"action": "rm_rf"}, headers={"X-Pw-Instance": "inst_b"})
        self.assertEqual(r_bad_act.status_code, 400)
        r_pow = c_b.post("/api/tasks/run", json={"action": "stop"}, headers={"X-Pw-Instance": "inst_b"})
        self.assertEqual(r_pow.status_code, 403)

    def test_rcon_sanitization_and_db_backup_wal(self) -> None:
        rcon = PalRconClient(host="127.0.0.1", port=25575, password="test")
        res_nl = asyncio.run(rcon.execute("Info\r\nShutdown 0 bye"))
        self.assertIn("Error:", res_nl)
        res_kick = asyncio.run(rcon.kick_player("76561198000000000\x00extra"))
        self.assertIn("Error:", res_kick)

        # WAL-safe DB backup
        c_owner = self._client_as(self.owner_tok)
        r_bkp = c_owner.get("/api/system/db/backup")
        self.assertEqual(r_bkp.status_code, 200)
        bkp_file = self.root / "downloaded.db"
        bkp_file.write_bytes(r_bkp.content)
        conn = sqlite3.connect(str(bkp_file))
        try:
            check = conn.execute("PRAGMA integrity_check").fetchone()[0]
            self.assertEqual(check, "ok")
        finally:
            conn.close()

    def test_zip_symlink_and_protected_file_and_tar_device_blocked(self) -> None:
        tok = set_current_instance_id("inst_a")
        try:
            inst_root = file_manager._resolve_root()
            inst_root.mkdir(parents=True, exist_ok=True)
            # Symlink inside zip
            sym_zip = inst_root / "sym.zip"
            with zipfile.ZipFile(sym_zip, "w") as zf:
                zi = zipfile.ZipInfo("link.txt")
                zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(zi, "/etc/passwd")
            with self.assertRaises(Exception) as ctx:
                file_manager.extract_zip("sym.zip")
            self.assertIn("simbólico", str(ctx.exception))

            # Protected file inside zip
            prot_zip = inst_root / "prot.zip"
            with zipfile.ZipFile(prot_zip, "w") as zf:
                zf.writestr(".env", "EVIL=1")
            with self.assertRaises(Exception) as ctx2:
                file_manager.extract_zip("prot.zip")
            self.assertIn("protegido", str(ctx2.exception))

            # Tar FIFO / device node blocked
            dev_tar = self.root / "dev.tar.gz"
            with tarfile.open(dev_tar, "w:gz") as tar:
                ti = tarfile.TarInfo("bad_fifo")
                ti.type = tarfile.FIFOTYPE
                tar.addfile(ti)
            with self.assertRaises(ValueError):
                backup_manager._safe_extract_tar(dev_tar, self.root / "extract_tar")
        finally:
            reset_current_instance_id(tok)

    def test_xss_json_escape_and_files_js_escaped(self) -> None:
        payload = {"name": "</script><script>alert(1)</script>"}
        escaped = _safe_json_for_html(payload)
        self.assertNotIn("</script>", escaped)
        self.assertIn("\\u003c/script\\u003e", escaped)

        files_js = (Path(__file__).resolve().parents[1] / "web" / "static" / "js" / "files.js").read_text(encoding="utf-8")
        self.assertIn("this.escapeHtml(this.trf('t_file_upload_to_folder'", files_js)

    def test_process_manager_installing_prevents_duplicate_steamcmd(self) -> None:
        orig_status = process_manager.status
        orig_task = process_manager._install_task
        try:
            process_manager.status = "INSTALLING"
            with patch.object(process_manager, "_run_steamcmd_install") as mock_sc:
                res = asyncio.run(process_manager.start_server(instance_id="inst_a"))
                self.assertEqual(res.get("status"), "INSTALLING")
                self.assertTrue(res.get("already_installing"))
                mock_sc.assert_not_called()
        finally:
            process_manager.status = orig_status
            process_manager._install_task = orig_task

    def test_sessions_clear_revoked_and_admin_mfa_reset(self) -> None:
        c_owner = self._client_as(self.owner_tok)
        c_admin = self._client_as(self.admin_tok)
        c_viewer = self._client_as(self.viewer_tok)

        # 1. Record & revoke sessions, then clear-revoked must return 200 (not 405)
        db.record_user_session(int(self.owner["id"]), self.owner_tok, method="passkey")
        other_tok = create_session_token("owner_h", user_id=self.owner["id"], role="owner", token_version=self.owner["token_version"])
        db.record_user_session(int(self.owner["id"]), other_tok, method="password")
        r_rev = c_owner.post("/api/auth/sessions/revoke-others")
        self.assertEqual(r_rev.status_code, 200)
        self.assertEqual(r_rev.json().get("revoked_count"), 1)
        r_clr = c_owner.post("/api/auth/sessions/clear-revoked")
        self.assertEqual(r_clr.status_code, 200)
        self.assertEqual(r_clr.json().get("deleted_count"), 1)
        # Revoked token stays blocked via revoked_tokens table
        self.assertTrue(db.is_session_revoked_by_token(other_tok))

        # 2. 2FA setup returns both qr_svg and qr_data_uri
        r_setup = c_owner.post("/api/auth/2fa/setup")
        self.assertEqual(r_setup.status_code, 200)
        self.assertIn("qr_data_uri", r_setup.json())
        self.assertIn("qr_svg", r_setup.json())

        # 3. Owner/Admin can disable own 2FA with force=True; non-admin cannot without proof
        secret = generate_totp_secret()
        db.enable_user_totp(int(self.owner["id"]), secret, [])
        r_dis_owner = c_owner.post("/api/auth/2fa/disable", json={"password": "", "code": "", "force": True})
        self.assertEqual(r_dis_owner.status_code, 200)
        self.assertFalse(db.get_user_mfa_state(int(self.owner["id"]))["totp_enabled"])

        db.enable_user_totp(int(self.viewer["id"]), secret, [])
        r_dis_v_fail = c_viewer.post("/api/auth/2fa/disable", json={"password": "", "code": "", "force": True})
        self.assertEqual(r_dis_v_fail.status_code, 400)

        # 4. Admin can disable viewer's 2FA and delete viewer's passkeys, but gets 403 on owner
        db.add_user_passkey(int(self.viewer["id"]), "cred_v_1", "pub_v_1", 0, "YubiKey")
        r_adm_2fa = c_admin.post(f"/api/users/{self.viewer['id']}/2fa/disable")
        self.assertEqual(r_adm_2fa.status_code, 200)
        self.assertFalse(db.get_user_mfa_state(int(self.viewer["id"]))["totp_enabled"])
        r_adm_pk = c_admin.delete(f"/api/users/{self.viewer['id']}/passkeys")
        self.assertEqual(r_adm_pk.status_code, 200)
        self.assertEqual(r_adm_pk.json().get("deleted_count"), 1)

        r_adm_owner = c_admin.post(f"/api/users/{self.owner['id']}/2fa/disable")
        self.assertEqual(r_adm_owner.status_code, 403)
        r_adm_owner_pk = c_admin.delete(f"/api/users/{self.owner['id']}/passkeys")
        self.assertEqual(r_adm_owner_pk.status_code, 403)


if __name__ == "__main__":
    unittest.main()
