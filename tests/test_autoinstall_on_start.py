"""Pruebas del flujo de instalación automática bajo demanda al iniciar y RBAC de ajustes previos."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import settings
from app.core.database import db
from app.core.instance_registry import instance_registry
from app.core.pal_settings_manager import pal_settings_manager
from app.core.process_manager import process_manager
from app.core.rbac_manager import rbac_manager
from app.core.security import SESSION_COOKIE_NAME, create_session_token
from app.main import app


class _FakeStream:
    def __init__(self, lines: list[bytes], delay: float = 0.0) -> None:
        self._lines = list(lines)
        self._delay = delay
        self._idx = 0

    def at_eof(self) -> bool:
        return self._idx >= len(self._lines)

    async def readline(self) -> bytes:
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        if self._idx >= len(self._lines):
            return b""
        line = self._lines[self._idx]
        self._idx += 1
        return line


class _FakeProc:
    def __init__(self, pid: int, lines: list[bytes], returncode: int = 0, delay: float = 0.0, on_finish=None) -> None:
        self.pid = pid
        self.stdout = _FakeStream(lines, delay=delay)
        self.returncode = None
        self._final_rc = returncode
        self._on_finish = on_finish

    async def wait(self) -> int:
        if self._on_finish:
            self._on_finish()
        self.returncode = self._final_rc
        return self._final_rc

    def kill(self) -> None:
        self.returncode = -9


class TestAutoInstallOnStart(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

        self._orig_data_dir = settings.data_dir
        self._orig_pw_dir = settings.palworld_data_dir
        self._orig_bkp_dir = settings.backups_dir
        self._orig_state_dir = settings.state_dir

        settings.data_dir = self.root / "data"
        settings.palworld_data_dir = settings.data_dir / "server"
        settings.backups_dir = settings.data_dir / "backups"
        settings.state_dir = settings.data_dir / ".pw_state"
        settings.palworld_data_dir.mkdir(parents=True, exist_ok=True)
        settings.backups_dir.mkdir(parents=True, exist_ok=True)
        settings.state_dir.mkdir(parents=True, exist_ok=True)

        # Reset PalSettingsManager custom overrides so it resolves from current settings.palworld_data_dir
        pal_settings_manager._custom_config_dir = None
        pal_settings_manager._custom_settings_file = None

        # Reset process_manager state
        process_manager.process = None
        process_manager.status = "OFFLINE"
        process_manager._install_task = None
        process_manager._installing_instance_id = None
        process_manager._last_install_error = None
        process_manager.log_buffer.clear()

        instance_registry.reset()
        db.rebind(settings.state_dir / "autoinstall_test.db", secret_key="autoinstall-secret")
        rbac_manager.bootstrap_defaults(settings)

        self.owner = rbac_manager.create_user(
            username="owner_ai",
            password="OwnerPassword123!",
            role_id="owner",
            is_owner=True,
        )
        self.owner_token = create_session_token(
            username=self.owner["username"],
            user_id=int(self.owner["id"]),
            role="owner",
            token_version=int(self.owner["token_version"]),
        )

        # Register instance PanitasEC without PalServer.sh installed
        self.rt = instance_registry.register("panitasec", {
            "name": "PanitasEC",
            "server_port": 8211,
            "query_port": 27015,
            "rcon_port": 25575,
            "rest_api_port": 8212,
            "max_players": 16,
            "public_address": "panitas.at.ply.gg:19821",
        })

        # Non-admin role with settings + power + console + logs (NO instances permission)
        self.player_role = rbac_manager.create_role(
            "InstanceUser",
            ["settings", "power", "console", "logs"],
            description="Usuario de instancia sin permisos de admin",
        )
        self.user = rbac_manager.create_user(
            username="user_panitas",
            password="UserPassword123!",
            role_id=self.player_role["id"],
            instances=["panitasec"],
        )
        self.user_token = create_session_token(
            username=self.user["username"],
            user_id=int(self.user["id"]),
            role=self.player_role["id"],
            token_version=int(self.user["token_version"]),
        )

    def tearDown(self) -> None:
        if process_manager._install_task and not process_manager._install_task.done():
            process_manager._install_task.cancel()
        process_manager._install_task = None
        process_manager._installing_instance_id = None
        process_manager.status = "OFFLINE"
        process_manager.process = None
        instance_registry.reset()
        db.close()

        settings.data_dir = self._orig_data_dir
        settings.palworld_data_dir = self._orig_pw_dir
        settings.backups_dir = self._orig_bkp_dir
        settings.state_dir = self._orig_state_dir
        self._tmp.cleanup()

    def test_start_without_binary_triggers_steamcmd_and_autostarts_without_duplication(self) -> None:
        steamcmd_calls: list[tuple] = []
        server_launch_calls: list[tuple] = []
        install_gate = asyncio.Event()

        async def fake_create_subprocess_exec(*cmd, **kwargs):
            cmd_str = " ".join(str(c) for c in cmd)
            if "2394010" in cmd_str:
                steamcmd_calls.append(cmd)

                def _create_binary():
                    server_sh = settings.palworld_data_dir / "PalServer.sh"
                    server_sh.write_text("#!/bin/sh\necho PalServer running\n", encoding="utf-8")

                # Wait briefly so a concurrent second start call observes INSTALLING state
                await asyncio.sleep(0.08)
                return _FakeProc(
                    pid=42001,
                    lines=[
                        b"Redirecting stderr to '/home/steam/Steam/logs/stderr.txt'\n",
                        b"Update state (0x61) downloading, progress: 50.00\n",
                        b"Success! App '2394010' fully installed.\n",
                    ],
                    returncode=0,
                    delay=0.02,
                    on_finish=_create_binary,
                )

            server_launch_calls.append(cmd)
            install_gate.set()
            return _FakeProc(
                pid=42002,
                lines=[b"[PalServer] Server started successfully\n"],
                returncode=0,
            )

        async def _run_flow():
            with (
                patch("asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec),
                patch.object(process_manager, "_is_pal_process_running", side_effect=lambda: len(server_launch_calls) > 0),
                patch.object(process_manager, "_watch_server_readiness", return_value=None),
                patch.object(process_manager, "_tail_log_file", return_value=None),
            ):
                # 1. Start without PalServer.sh -> returns INSTALLING immediately
                res1 = await process_manager.start_server(instance_id="panitasec")
                self.assertTrue(res1.get("success"))
                self.assertEqual(res1.get("status"), "INSTALLING")
                self.assertTrue(res1.get("installing"))
                self.assertEqual(process_manager.get_status("panitasec"), "INSTALLING")

                # 2. Second concurrent start call while installing -> must NOT duplicate SteamCMD
                res2 = await process_manager.start_server(instance_id="panitasec")
                self.assertTrue(res2.get("success"))
                self.assertEqual(res2.get("status"), "INSTALLING")
                self.assertTrue(res2.get("already_installing"))

                # 3. Wait for background install + auto-start to finish
                await asyncio.wait_for(install_gate.wait(), timeout=5.0)
                await asyncio.sleep(0.05)

                self.assertEqual(len(steamcmd_calls), 1, "SteamCMD no debe duplicarse con llamadas concurrentes")
                self.assertEqual(len(server_launch_calls), 1, "El servidor debe arrancar automáticamente tras instalar")
                self.assertTrue((settings.palworld_data_dir / "PalServer.sh").exists())
                self.assertIn(process_manager.get_status("panitasec"), ("STARTING", "RUNNING"))

                # Verify SteamCMD command arguments
                sc_cmd = [str(x) for x in steamcmd_calls[0]]
                self.assertIn("+force_install_dir", sc_cmd)
                self.assertIn(str(settings.palworld_data_dir), sc_cmd)
                self.assertIn("2394010", sc_cmd)
                self.assertIn("validate", sc_cmd)

                # Verify live console log buffer captured SteamCMD output without 'Setup'
                logs_joined = "\n".join(process_manager.log_buffer)
                self.assertIn("[SteamCMD]", logs_joined)
                self.assertNotIn("pestaña 'Setup'", logs_joined)

        asyncio.run(_run_flow())

    def test_http_start_instance_endpoint_triggers_autoinstall(self) -> None:
        steamcmd_calls = []

        async def fake_exec(*cmd, **kwargs):
            cmd_str = " ".join(str(c) for c in cmd)
            if "2394010" in cmd_str:
                steamcmd_calls.append(cmd)
                return _FakeProc(
                    pid=51001,
                    lines=[b"Downloading 2394010...\n"],
                    returncode=0,
                    delay=0.05,
                    on_finish=lambda: (settings.palworld_data_dir / "PalServer.sh").write_text("#!/bin/sh\n", encoding="utf-8"),
                )
            return _FakeProc(pid=51002, lines=[b"Running\n"], returncode=0)

        client = TestClient(app)
        client.cookies.set(SESSION_COOKIE_NAME, self.user_token)

        with (
            patch("asyncio.create_subprocess_exec", side_effect=fake_exec),
            patch.object(process_manager, "_is_pal_process_running", return_value=False),
            patch.object(process_manager, "_watch_server_readiness", return_value=None),
            patch.object(process_manager, "_tail_log_file", return_value=None),
        ):
            r1 = client.post("/api/instances/panitasec/start")
            self.assertEqual(r1.status_code, 200, r1.text)
            body1 = r1.json()
            self.assertTrue(body1.get("success"))
            self.assertEqual(body1.get("status"), "INSTALLING")
            self.assertNotIn("Setup", body1.get("message", ""))

            # Second start while installing should not duplicate SteamCMD
            r2 = client.post("/api/instances/panitasec/start")
            self.assertEqual(r2.status_code, 200, r2.text)
            body2 = r2.json()
            self.assertEqual(body2.get("status"), "INSTALLING")
            self.assertTrue(body2.get("already_installing"))

            time.sleep(0.2)
            self.assertEqual(len(steamcmd_calls), 1)

    def test_preinstall_settings_allowed_for_user_and_admin_resources_blocked_403(self) -> None:
        self.assertFalse((settings.palworld_data_dir / "PalServer.sh").exists())

        client = TestClient(app)
        client.cookies.set(SESSION_COOKIE_NAME, self.user_token)
        headers = {"X-PW-Instance": "panitasec"}

        # 1. User with 'settings' permission can save PalWorldSettings.ini (including Crossplay) BEFORE binary is installed
        r_ok = client.post(
            "/api/settings",
            json={
                "ini_settings": {
                    "ServerName": "PanitasEC Mundo",
                    "ExpRate": 3.0,
                    "PalCaptureRate": 2.0,
                    "CrossplayPlatforms": "(Steam)",
                }
            },
            headers=headers,
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertTrue(r_ok.json().get("success"))

        ini_path = settings.palworld_data_dir / "Pal" / "Saved" / "Config" / "LinuxServer" / "PalWorldSettings.ini"
        self.assertTrue(ini_path.exists(), "Debe crear Pal/Saved/Config/LinuxServer/PalWorldSettings.ini antes de instalar")
        parsed = pal_settings_manager.read_settings()
        self.assertEqual(parsed["ServerName"], "PanitasEC Mundo")
        self.assertAlmostEqual(float(parsed["ExpRate"]), 3.0, places=2)
        self.assertEqual(parsed["CrossplayPlatforms"], "(Steam)")

        # 2. User CANNOT alter admin ports / connectivity toggles / max_players / limits via /api/settings (403)
        for forbidden_key, forbidden_val in (
            ("PublicPort", 9999),
            ("ServerPlayerMaxNum", 64),
            ("RCONEnabled", False),
            ("RESTAPIEnabled", False),
        ):
            r_deny = client.post(
                "/api/settings",
                json={"ini_settings": {forbidden_key: forbidden_val}},
                headers=headers,
            )
            self.assertEqual(r_deny.status_code, 403, f"Esperado 403 para {forbidden_key}: {r_deny.text}")

        # 3. User CANNOT alter instance resources/Playit.gg via PUT /api/instances/{id} (403)
        r_inst = client.put(
            "/api/instances/panitasec",
            json={"server_port": 9999, "max_players": 64, "public_address": "evil.example:9999"},
            headers=headers,
        )
        self.assertEqual(r_inst.status_code, 403, r_inst.text)

        # 4. User CANNOT trigger admin SteamCMD endpoint directly (403)
        r_install = client.post("/api/server/install", json={"validate": True}, headers=headers)
        self.assertEqual(r_install.status_code, 403, r_install.text)

        # 5. Console status still reports assigned instance metadata even when not installed
        r_status = client.get("/api/server/status", headers=headers)
        self.assertEqual(r_status.status_code, 200, r_status.text)
        st = r_status.json()
        self.assertFalse(st["is_installed"])
        self.assertEqual(st["instance_id"], "panitasec")
        self.assertEqual(st["server_name"], "PanitasEC")
        self.assertEqual(st["server_port"], 8211)
        self.assertEqual(st["max_players"], 16)

    def test_no_setup_or_tab_installer_references_remain(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        forbidden = ("pestaña 'Setup'", "tab-installer")
        for folder in ("app", "web"):
            for path in (repo_root / folder).rglob("*"):
                if not path.is_file() or path.suffix not in (".py", ".js", ".html", ".css"):
                    continue
                content = path.read_text(encoding="utf-8", errors="ignore")
                for token in forbidden:
                    self.assertNotIn(token, content, f"Token prohibido '{token}' encontrado en {path}")


if __name__ == "__main__":
    unittest.main()
