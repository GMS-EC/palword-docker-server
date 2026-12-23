"""Gestor de copias de seguridad de Palworld con protección TarSlip y aislamiento por instancia."""

import asyncio
import os
import shutil
import tarfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config import settings
from app.core.instance_registry import resolve_instance_id, resolve_runtime
from app.core.pal_api_client import pal_api_client


class BackupManager:
    def __init__(self) -> None:
        self.backup_dir: Path = settings.backups_dir
        self.saved_dir: Path = settings.palworld_data_dir / "Pal" / "Saved"

    def _resolve_backup_dir(self, instance_id: Optional[str] = None) -> Path:
        iid = resolve_instance_id(instance_id)
        if iid == "main":
            return settings.backups_dir
        return settings.backups_dir / iid

    def _resolve_saved_dir(self, instance_id: Optional[str] = None) -> Optional[Path]:
        iid = resolve_instance_id(instance_id)
        rt = resolve_runtime(iid)
        if rt is not None:
            if iid == "main":
                return settings.palworld_data_dir / "Pal" / "Saved"
            return rt.get_paths()["save_dir"]
        return settings.palworld_data_dir / "Pal" / "Saved"

    def _resolve_backup(self, filename: str, instance_id: Optional[str] = None) -> Optional[Path]:
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return None
        bdir = self._resolve_backup_dir(instance_id)
        target = (bdir / Path(filename).name).resolve()
        if not self._is_subpath(target, bdir):
            return None
        return target if target.exists() and target.is_file() else None

    @staticmethod
    def _is_subpath(path: Path, parent: Path) -> bool:
        try:
            path.resolve().relative_to(parent.resolve())
            return True
        except (ValueError, AttributeError, OSError):
            return False

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        if size_bytes < 1024:
            return f"{size_bytes} B"
        if size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f} KB"
        if size_bytes < 1024 * 1024 * 1024:
            return f"{size_bytes / (1024 * 1024):.1f} MB"
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"

    def get_policy(self) -> Dict[str, Any]:
        cfg = settings.runtime_config
        max_cnt = int(cfg.get("backup_max_count", os.getenv("BACKUP_MAX_COUNT", 10)))
        return {
            "scope": cfg.get("backup_scope", "full"),
            "retention_count": max_cnt,
            "backup_max_count": max_cnt,
            "auto_backup_enabled": bool(cfg.get("auto_backup_enabled", True)),
            "auto_backup_interval_hours": int(cfg.get("auto_backup_interval_hours", os.getenv("BACKUP_INTERVAL_HOURS", 6))),
            "targets": cfg.get("backup_targets", ["Pal/Saved"]),
            "compression": bool(cfg.get("backup_compression", True)),
            "stop_server": bool(cfg.get("backup_stop_server", False)),
            "pre_command": str(cfg.get("backup_pre_command", "") or ""),
            "pre_command_delay_seconds": int(cfg.get("backup_pre_command_delay_seconds", 0) or 0),
            "post_command": str(cfg.get("backup_post_command", "") or ""),
        }

    def save_policy(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        from app.core.task_scheduler import validate_int_range, validate_pre_command_delay, validate_rcon_hook_command

        updates: Dict[str, Any] = {}
        if "scope" in payload and payload["scope"] in ("full", "worlds", "config", "custom"):
            updates["backup_scope"] = str(payload["scope"])
        if "retention_count" in payload:
            updates["backup_max_count"] = validate_int_range(payload["retention_count"], 1, 500, field_name="retention_count")
        elif "backup_max_count" in payload:
            updates["backup_max_count"] = validate_int_range(payload["backup_max_count"], 1, 500, field_name="backup_max_count")
        if "auto_backup_enabled" in payload:
            updates["auto_backup_enabled"] = bool(payload["auto_backup_enabled"])
        if "auto_backup_interval_hours" in payload:
            updates["auto_backup_interval_hours"] = validate_int_range(
                payload["auto_backup_interval_hours"], 1, 168, field_name="auto_backup_interval_hours"
            )
        if "targets" in payload and isinstance(payload["targets"], list):
            updates["backup_targets"] = [str(t) for t in payload["targets"]]
        if "compression" in payload:
            updates["backup_compression"] = bool(payload["compression"])
        if "stop_server" in payload:
            updates["backup_stop_server"] = bool(payload["stop_server"])
        if "pre_command" in payload:
            updates["backup_pre_command"] = validate_rcon_hook_command(payload["pre_command"], field_name="pre_command")
        if "pre_command_delay_seconds" in payload:
            updates["backup_pre_command_delay_seconds"] = validate_pre_command_delay(
                payload["pre_command_delay_seconds"], field_name="pre_command_delay_seconds"
            )
        if "post_command" in payload:
            updates["backup_post_command"] = validate_rcon_hook_command(payload["post_command"], field_name="post_command")

        if updates:
            settings.save_runtime_config(updates)
        return self.get_policy()

    def list_backups(self, instance_id: Optional[str] = None) -> List[Dict[str, Any]]:
        bdir = self._resolve_backup_dir(instance_id)
        bdir.mkdir(parents=True, exist_ok=True)
        results: List[Dict[str, Any]] = []
        valid_exts = (".tar.gz", ".tar.bz2", ".tgz", ".zip")
        try:
            for item in bdir.iterdir():
                if item.is_file() and any(item.name.endswith(ext) for ext in valid_exts):
                    stat = item.stat()
                    size_bytes = stat.st_size
                    name_lower = item.name.lower()
                    scope = "full"
                    if "worlds" in name_lower or "savegames" in name_lower:
                        scope = "worlds"
                    elif "config" in name_lower or "cfg" in name_lower:
                        scope = "config"
                    elif "custom" in name_lower:
                        scope = "custom"
                    results.append({
                        "filename": item.name,
                        "size_bytes": size_bytes,
                        "size_formatted": self._format_size(size_bytes),
                        "size_mb": round(size_bytes / (1024 * 1024), 2),
                        "created_at": datetime.fromtimestamp(stat.st_mtime).strftime("%d/%m/%Y %H:%M:%S"),
                        "timestamp": stat.st_mtime,
                        "is_auto": "auto" in name_lower,
                        "scope": scope,
                    })
        except Exception:
            pass
        results.sort(key=lambda x: x["timestamp"], reverse=True)
        return results

    def get_available_targets(self) -> List[Dict[str, Any]]:
        data_dir = settings.palworld_data_dir
        candidates = [
            ("Pal/Saved", "world", "Directorio Completo de Estado y Mundos (Pal/Saved)"),
            ("Pal/Saved/SaveGames", "world", "Partidas y Datos de Jugadores (SaveGames)"),
            ("Pal/Saved/Config/LinuxServer", "config", "Configuraciones del Servidor (PalWorldSettings.ini)"),
            ("Pal/Content/Paks/~mods", "plugin", "Mods y Extensiones de Motor (~mods)"),
        ]
        targets = []
        for rel_path, t_type, desc in candidates:
            p = data_dir / Path(rel_path)
            exists = p.exists()
            size_bytes = 0
            if exists:
                if p.is_dir():
                    try:
                        size_bytes = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
                    except Exception:
                        size_bytes = 0
                else:
                    try:
                        size_bytes = p.stat().st_size
                    except Exception:
                        size_bytes = 0
            targets.append({
                "name": rel_path,
                "is_dir": p.is_dir() if exists else True,
                "type": t_type,
                "desc": desc,
                "size_bytes": size_bytes,
                "size_fmt": self._format_size(size_bytes) if exists else "No creado aún",
            })
        return targets

    def _safe_extract_tar(self, archive_path: Path, dest_root: Path) -> None:
        dest_root = dest_root.resolve()
        dest_root.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive_path, "r:gz") as tar:
            for member in tar.getmembers():
                if member.issym() or member.islnk():
                    raise ValueError(f"Enlace simbólico no permitido en el respaldo: {member.name}")
                member_target = (dest_root / member.name).resolve()
                if not self._is_subpath(member_target, dest_root):
                    raise ValueError(f"Ruta no permitida detectada en el archivo de respaldo: {member.name}")
            if hasattr(tarfile, "data_filter"):
                tar.extractall(path=dest_root, filter="data")
            else:
                tar.extractall(path=dest_root)

    async def create_backup(
        self,
        custom_label: str = "",
        scope: str = "full",
        targets: Optional[List[str]] = None,
        is_auto: bool = False,
        compression: bool = True,
        instance_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        from app.core.process_manager import process_manager

        iid = resolve_instance_id(instance_id)
        saved_dir = self._resolve_saved_dir(iid)
        if saved_dir is None:
            return {"success": False, "message": f"Instancia '{iid}' no registrada."}

        bdir = self._resolve_backup_dir(iid)
        if process_manager.get_status(iid) == "RUNNING":
            try:
                await pal_api_client.save_world()
                await asyncio.sleep(1)
            except Exception:
                pass

        bdir.mkdir(parents=True, exist_ok=True)
        now_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        prefix = "palworld_auto" if is_auto else "palworld_backup"
        scope_part = f"_{scope}" if scope != "full" else ""
        safe_label = "".join(ch for ch in custom_label.strip() if ch.isalnum() or ch in ("_", "-"))[:40]
        label_part = f"_{safe_label}" if safe_label else ""
        backup_filename = f"{prefix}_{now_str}{scope_part}{label_part}.tar.gz"
        dest_path = bdir / backup_filename
        data_dir = settings.palworld_data_dir

        def _compress() -> None:
            mode = "w:gz" if compression else "w"
            with tarfile.open(dest_path, mode) as tar:
                if scope == "worlds":
                    sg = saved_dir / "SaveGames"
                    if sg.exists():
                        tar.add(sg, arcname="Saved/SaveGames")
                elif scope == "config":
                    cfg = saved_dir / "Config"
                    if cfg.exists():
                        tar.add(cfg, arcname="Saved/Config")
                elif scope == "custom" and targets:
                    for t in targets:
                        target_p = (data_dir / Path(t)).resolve()
                        if self._is_subpath(target_p, data_dir) and target_p.exists():
                            tar.add(target_p, arcname=t)
                else:
                    if saved_dir.exists():
                        tar.add(saved_dir, arcname="Saved")

        try:
            await asyncio.to_thread(_compress)
            size_bytes = dest_path.stat().st_size
            size_mb = round(size_bytes / (1024 * 1024), 2)
            size_fmt = self._format_size(size_bytes)
            try:
                from app.core.webhook_manager import webhook_manager
                await webhook_manager.notify_backup(backup_filename, size_mb)
            except Exception:
                pass
            self.prune_backups(iid)
            return {
                "success": True,
                "filename": backup_filename,
                "size_bytes": size_bytes,
                "size_formatted": size_fmt,
                "size_mb": size_mb,
                "message": f"Respaldo creado con éxito ({size_fmt}).",
            }
        except Exception as exc:
            if dest_path.exists():
                try:
                    dest_path.unlink()
                except OSError:
                    pass
            return {"success": False, "message": f"Error creando respaldo: {exc}"}

    async def restore_backup(self, filename: str, instance_id: Optional[str] = None) -> Dict[str, Any]:
        from app.core.process_manager import process_manager

        iid = resolve_instance_id(instance_id)
        saved_dir = self._resolve_saved_dir(iid)
        if saved_dir is None:
            return {"success": False, "message": f"Instancia '{iid}' no registrada."}

        archive_path = self._resolve_backup(filename, iid)
        if not archive_path:
            return {"success": False, "message": "Archivo de respaldo no encontrado o inválido."}

        was_running = process_manager.get_status(iid) == "RUNNING"
        if was_running:
            await process_manager.stop_server()

        def _extract() -> None:
            if saved_dir.exists():
                pre_restore = saved_dir.parent / f"Saved_pre_restore_{int(time.time())}"
                shutil.move(str(saved_dir), str(pre_restore))
            self._safe_extract_tar(archive_path, saved_dir.parent)

        try:
            await asyncio.to_thread(_extract)
            if was_running:
                await process_manager.start_server()
            return {"success": True, "message": f"Respaldo '{filename}' restaurado exitosamente."}
        except Exception as exc:
            return {"success": False, "message": f"Error durante la restauración: {exc}"}

    def delete_backup(self, filename: str, instance_id: Optional[str] = None) -> Dict[str, Any]:
        archive_path = self._resolve_backup(filename, instance_id)
        if not archive_path:
            return {"success": False, "message": "Archivo no encontrado."}
        try:
            archive_path.unlink()
            return {"success": True, "message": f"Respaldo '{filename}' eliminado."}
        except Exception as exc:
            return {"success": False, "message": f"No se pudo eliminar el archivo: {exc}"}

    def prune_backups(self, instance_id: Optional[str] = None) -> int:
        max_count = int(settings.runtime_config.get("backup_max_count", os.getenv("BACKUP_MAX_COUNT", 10)))
        backups = self.list_backups(instance_id)
        if len(backups) <= max_count:
            return 0
        bdir = self._resolve_backup_dir(instance_id)
        deleted_count = 0
        for b in backups[max_count:]:
            target = bdir / b["filename"]
            if target.exists():
                try:
                    target.unlink()
                    deleted_count += 1
                except OSError:
                    pass
        return deleted_count


backup_manager = BackupManager()
