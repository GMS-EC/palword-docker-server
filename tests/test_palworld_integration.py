"""Pruebas de integración Palworld: contrato pw_*, instancias, TarSlip, validaciones, INI, RCON/REST y red."""

import asyncio
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.config import settings
from app.core.backup_manager import BackupManager
from app.core.database import db
from app.core.instance_registry import InstanceRegistry
from app.core.metrics_manager import MetricsManager
from app.core.pal_api_client import PalApiClient
from app.core.pal_settings_manager import PalSettingsManager
from app.core.security import SESSION_COOKIE_NAME
from app.core.task_scheduler import TaskScheduler, validate_pre_command_delay, validate_rcon_hook_command
from app.main import app


class TestPalworldIntegration(unittest.TestCase):
    def test_naming_contract_anti_collision(self) -> None:
        self.assertEqual(SESSION_COOKIE_NAME, "pw_session")

    def test_empty_registry_and_instance_lifecycle(self) -> None:
        reg = InstanceRegistry()
        self.assertEqual(reg.list_ids(), [])
        self.assertEqual(reg.list_runtimes(), [])
        self.assertIsNone(reg.resolve_runtime("main"))
        self.assertIsNone(reg.resolve_runtime("no_existe"))

        rt = reg.register("palpagos_pve", {
            "name": "Palpagos PvE",
            "server_port": 8211,
            "query_port": 27015,
            "rcon_port": 25575,
            "rest_api_port": 8212,
            "public_address": "mi-servidor.at.ply.gg:19821",
            "public_query_address": "query.mi-servidor.at.ply.gg:27015",
        })
        snap = rt.to_snapshot()
        self.assertEqual(snap["name"], "Palpagos PvE")
        self.assertEqual(snap["public_address"], "mi-servidor.at.ply.gg:19821")
        self.assertEqual(snap["public_query_address"], "query.mi-servidor.at.ply.gg:27015")
        self.assertIsNotNone(reg.resolve_runtime("palpagos_pve"))
        self.assertIsNone(reg.resolve_runtime("no_existe"))

        removed = reg.unregister("palpagos_pve")
        self.assertIsNotNone(removed)
        self.assertEqual(reg.list_runtimes(), [])

    def test_instances_suggested_ports_and_rbac_install(self) -> None:
        from app.core.instance_registry import instance_registry
        from app.main import RbacMiddleware
        from app.routers.instances import _suggest_next_ports

        instance_registry.reset()
        try:
            first_ports = _suggest_next_ports()
            self.assertEqual(first_ports, {
                "server_port": 8211,
                "query_port": 27015,
                "rcon_port": 25575,
                "rest_api_port": 8212,
            })
            instance_registry.register("srv1", {"name": "Srv 1", **first_ports})
            second_ports = _suggest_next_ports()
            self.assertEqual(second_ports["server_port"], 8213)
            self.assertEqual(second_ports["query_port"], 27016)
            self.assertEqual(second_ports["rcon_port"], 25576)
            self.assertEqual(second_ports["rest_api_port"], 8214)
        finally:
            instance_registry.reset()

        self.assertEqual(RbacMiddleware._required_permission("POST", "/api/server/install"), "instances")

    def test_task_validations_strict(self) -> None:
        self.assertEqual(validate_pre_command_delay("0"), 0)
        self.assertEqual(validate_pre_command_delay(3600), 3600)
        with self.assertRaises(ValueError):
            validate_pre_command_delay(-1)
        with self.assertRaises(ValueError):
            validate_pre_command_delay(3601)
        with self.assertRaises(ValueError):
            validate_pre_command_delay("12.5")
        with self.assertRaises(ValueError):
            validate_pre_command_delay(True)

        self.assertEqual(validate_rcon_hook_command("Save"), "Save")
        with self.assertRaises(ValueError):
            validate_rcon_hook_command("Save\nShutdown")
        with self.assertRaises(ValueError):
            validate_rcon_hook_command("x" * 513)

    def test_tasks_config_and_backup_policy_sync_and_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db.rebind(Path(tmp) / "sync_test.db", secret_key="sync-secret")
            try:
                bm = BackupManager()
                ts = TaskScheduler()
                bm.save_policy({
                    "retention_count": 25,
                    "auto_backup_interval_hours": 12,
                    "pre_command": "Broadcast Backup",
                    "pre_command_delay_seconds": 30,
                    "post_command": "Broadcast Done",
                })
                st = ts.get_status()
                self.assertEqual(st["backup_max_count"], 25)
                self.assertEqual(st["auto_backup_interval_hours"], 12)
                self.assertEqual(st["backup_pre_command"], "Broadcast Backup")
                self.assertEqual(st["backup_pre_command_delay_seconds"], 30)
                self.assertEqual(st["backup_post_command"], "Broadcast Done")

                ts.save_settings({"backup_max_count": 40, "auto_backup_interval_hours": 4})
                pol = bm.get_policy()
                self.assertEqual(pol["retention_count"], 40)
                self.assertEqual(pol["auto_backup_interval_hours"], 4)
            finally:
                db.close()

    def test_tar_slip_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "evil.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                payload = root / "p.txt"
                payload.write_text("bad", encoding="utf-8")
                tar.add(payload, arcname="../outside.txt")
            bm = BackupManager()
            with self.assertRaises(ValueError):
                bm._safe_extract_tar(archive, root / "dest")

    def test_palworld_settings_ini_atomic_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PalSettingsManager()
            mgr.config_dir = Path(tmp) / "Pal" / "Saved" / "Config" / "LinuxServer"
            mgr.settings_file = mgr.config_dir / "PalWorldSettings.ini"
            ok = mgr.update_settings({"ServerName": "Palpagos Test", "ExpRate": 2.5, "ServerPlayerMaxNum": 16})
            self.assertTrue(ok)
            parsed = mgr.read_settings()
            self.assertEqual(parsed["ServerName"], "Palpagos Test")
            self.assertAlmostEqual(float(parsed["ExpRate"]), 2.5, places=2)
            self.assertEqual(parsed["ServerPlayerMaxNum"], 16)

    def test_pal_api_client_simulated_rcon_fallback(self) -> None:
        client = PalApiClient()
        with patch.object(settings, "rest_api_enabled", False):
            client._rcon.broadcast = AsyncMock(return_value="Broadcasted")
            ok = asyncio.run(client.announce("Hola Palworld"))
            self.assertTrue(ok)
            client._rcon.broadcast.assert_awaited_once_with("Hola Palworld")

    def test_network_metrics_app_http_and_pernic_excludes_loopback(self) -> None:
        mm = MetricsManager()
        mm.record_app_traffic(rx_bytes=120, tx_bytes=340)
        with patch.dict(os.environ, {"NET_METRICS_MODE": "app_http"}):
            stats = mm.get_network_stats()
        self.assertEqual(stats["source"], "app_http")
        self.assertEqual(stats["scope"], "app")
        self.assertEqual(stats["app_http_rx_bytes"], 120)
        self.assertEqual(stats["app_http_tx_bytes"], 340)

        fake_pernic = {
            "lo": SimpleNamespace(bytes_recv=99999, bytes_sent=99999, errin=0, errout=0, dropin=0, dropout=0),
            "eth0": SimpleNamespace(bytes_recv=5000, bytes_sent=2500, errin=0, errout=0, dropin=0, dropout=0),
        }
        with patch.dict(os.environ, {"NET_METRICS_MODE": "container_nic", "NET_INTERFACE": ""}):
            with patch("psutil.net_io_counters", return_value=fake_pernic):
                cstats = mm.get_network_stats()
        self.assertEqual(cstats["source"], "container_nic")
        self.assertEqual(cstats["interface"], "eth0")

    def test_app_traffic_middleware_counts_http_bytes(self) -> None:
        from app.core.metrics_manager import metrics_manager as global_mm

        before_rx, before_tx = global_mm.get_app_traffic_totals()
        client = TestClient(app)
        res = client.get("/health")
        self.assertEqual(res.status_code, 200)
        after_rx, after_tx = global_mm.get_app_traffic_totals()
        self.assertGreater(after_rx, before_rx)
        self.assertGreater(after_tx, before_tx)

    def test_generate_save_dir_slug_and_collisions(self) -> None:
        from app.core.instance_registry import generate_save_dir_slug

        with tempfile.TemporaryDirectory() as tmp:
            saved_root = Path(tmp) / "Pal" / "Saved"
            saved_root.mkdir(parents=True)
            self.assertEqual(
                generate_save_dir_slug("Palpagos América PvE #1!", saved_root=saved_root),
                "palpagos-america-pve-1",
            )
            self.assertEqual(
                generate_save_dir_slug("   !!!   ", saved_root=saved_root),
                "server",
            )
            # Collision via existing_dirs
            self.assertEqual(
                generate_save_dir_slug(
                    "Mi Servidor",
                    existing_dirs={"mi-servidor"},
                    saved_root=saved_root,
                ),
                "mi-servidor-2",
            )
            # Collision via existing directory on disk + existing_dirs
            (saved_root / "mi-servidor-2").mkdir()
            self.assertEqual(
                generate_save_dir_slug(
                    "Mi Servidor",
                    existing_dirs={"mi-servidor"},
                    saved_root=saved_root,
                ),
                "mi-servidor-3",
            )

    def test_create_and_update_instance_autoassign_and_preserve_ports(self) -> None:
        from app.core.instance_registry import instance_registry
        from app.core.rbac_manager import rbac_manager
        from app.core.security import create_session_token

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orig_data_dir = settings.data_dir
            orig_pw_dir = settings.palworld_data_dir
            orig_bkp_dir = settings.backups_dir
            orig_state_dir = settings.state_dir
            settings.data_dir = root / "data"
            settings.palworld_data_dir = settings.data_dir / "server"
            settings.backups_dir = settings.data_dir / "backups"
            settings.state_dir = settings.data_dir / ".pw_state"
            settings.palworld_data_dir.mkdir(parents=True, exist_ok=True)
            settings.backups_dir.mkdir(parents=True, exist_ok=True)

            instance_registry.reset()
            db.rebind(settings.state_dir / "test_inst.db", secret_key="inst-auto-secret")
            try:
                rbac_manager.bootstrap_defaults(settings)
                owner = rbac_manager.create_user(
                    username="owner_inst",
                    password="OwnerPassword123!",
                    role_id="owner",
                    is_owner=True,
                )
                tok = create_session_token(
                    username=owner["username"],
                    user_id=int(owner["id"]),
                    role="owner",
                    token_version=int(owner["token_version"]),
                )
                client = TestClient(app)
                ck = {SESSION_COOKIE_NAME: tok}

                # Create first instance with only simplified modal fields
                r1 = client.post(
                    "/api/instances",
                    json={
                        "name": "Palpagos Café",
                        "server_port": 8211,
                        "public_address": "uno.at.ply.gg:19821",
                        "max_players": 16,
                    },
                    cookies=ck,
                )
                self.assertEqual(r1.status_code, 201, r1.text)
                inst1 = r1.json()["instance"]
                self.assertEqual(inst1["server_port"], 8211)
                self.assertEqual(inst1["query_port"], 27015)
                self.assertEqual(inst1["rcon_port"], 25575)
                self.assertEqual(inst1["rest_api_port"], 8212)
                self.assertEqual(inst1["alt_save_dir"], "palpagos-cafe")

                # Create second instance without internal ports or save_dir
                r2 = client.post(
                    "/api/instances",
                    json={
                        "id": "palpagos_cafe_2",
                        "name": "Palpagos Café",
                        "server_port": 8213,
                        "max_players": 24,
                    },
                    cookies=ck,
                )
                self.assertEqual(r2.status_code, 201, r2.text)
                inst2 = r2.json()["instance"]
                self.assertEqual(inst2["server_port"], 8213)
                self.assertEqual(inst2["query_port"], 27016)
                self.assertEqual(inst2["rcon_port"], 25576)
                self.assertEqual(inst2["rest_api_port"], 8214)
                self.assertEqual(inst2["alt_save_dir"], "palpagos-cafe-2")

                # Update second instance omitting internal ports -> must preserve them
                r_upd = client.put(
                    "/api/instances/palpagos_cafe_2",
                    json={
                        "name": "Palpagos Café Editado",
                        "server_port": 8215,
                        "public_address": "dos.at.ply.gg:19822",
                        "max_players": 32,
                    },
                    cookies=ck,
                )
                self.assertEqual(r_upd.status_code, 200, r_upd.text)
                inst2_upd = r_upd.json()["instance"]
                self.assertEqual(inst2_upd["name"], "Palpagos Café Editado")
                self.assertEqual(inst2_upd["server_port"], 8215)
                self.assertEqual(inst2_upd["max_players"], 32)
                self.assertEqual(inst2_upd["public_address"], "dos.at.ply.gg:19822")
                self.assertEqual(inst2_upd["query_port"], 27016)
                self.assertEqual(inst2_upd["rcon_port"], 25576)
                self.assertEqual(inst2_upd["rest_api_port"], 8214)
                self.assertEqual(inst2_upd["alt_save_dir"], "palpagos-cafe-2")
            finally:
                instance_registry.reset()
                db.close()
                settings.data_dir = orig_data_dir
                settings.palworld_data_dir = orig_pw_dir
                settings.backups_dir = orig_bkp_dir
                settings.state_dir = orig_state_dir

    def test_simplified_modals_and_i18n_parity(self) -> None:
        import json
        import re

        modals_html = (Path(__file__).resolve().parent.parent / "web" / "templates" / "components" / "modals.html").read_text(encoding="utf-8")
        # Kept inputs
        for kept in (
            "add-inst-name",
            "add-inst-port",
            "add-inst-public-address",
            "add-inst-players",
            "edit-inst-name",
            "edit-inst-server-port",
            "edit-inst-public-address",
            "edit-inst-max-players",
        ):
            self.assertIn(f'id="{kept}"', modals_html)
        # Removed inputs
        for removed in (
            "add-inst-query",
            "add-inst-rcon",
            "add-inst-rest",
            "add-inst-altsave",
            "edit-inst-query-port",
            "edit-inst-rcon-port",
            "edit-inst-rest-port",
        ):
            self.assertNotIn(f'id="{removed}"', modals_html)

        # ES == EN parity in i18n-hub.js
        i18n_text = (Path(__file__).resolve().parent.parent / "web" / "static" / "js" / "i18n-ext" / "i18n-hub.js").read_text(encoding="utf-8")
        blocks = re.findall(r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", i18n_text)
        self.assertGreaterEqual(len(blocks), 2)
        es_dict = json.loads(blocks[0])
        en_dict = json.loads(blocks[1])
        self.assertEqual(set(es_dict.keys()), set(en_dict.keys()))
        for dead_key in (
            "hub.field_query_port",
            "hub.field_rcon_port",
            "hub.field_rest_port",
            "hub.field_altsave",
            "hub.edit_query_port",
            "hub.edit_rcon_port",
            "hub.edit_rest_port",
        ):
            self.assertNotIn(dead_key, es_dict)
            self.assertNotIn(dead_key, en_dict)


if __name__ == "__main__":
    unittest.main()
