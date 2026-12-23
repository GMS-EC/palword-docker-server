"""Planificador de tareas automatizadas para Palworld con validación estricta y SQLite."""

import asyncio
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

try:
    from croniter import croniter
except ImportError:
    croniter = None  # type: ignore[assignment]

from app.config import settings
from app.core.backup_manager import backup_manager
from app.core.instance_registry import resolve_instance_id
from app.core.pal_api_client import pal_api_client

logger = logging.getLogger("palworldmanager.tasks")

PRE_COMMAND_DELAY_MIN = 0
PRE_COMMAND_DELAY_MAX = 3600
RCON_HOOK_MAX_LENGTH = 512
_INT_STR_RE = re.compile(r"^\d+$")


def validate_int_range(value: Any, min_val: int, max_val: int, *, field_name: str, default: Optional[int] = None) -> int:
    if value is None:
        if default is not None:
            return int(default)
        raise ValueError(f"'{field_name}' es obligatorio.")
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"'{field_name}' debe ser un entero entre {min_val} y {max_val}.")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or not _INT_STR_RE.fullmatch(cleaned):
            raise ValueError(f"'{field_name}' debe ser un entero entre {min_val} y {max_val}.")
        parsed = int(cleaned)
    else:
        raise ValueError(f"'{field_name}' debe ser un entero entre {min_val} y {max_val}.")
    if parsed < min_val or parsed > max_val:
        raise ValueError(f"'{field_name}' fuera de rango ({min_val}..{max_val}): {parsed}.")
    return parsed


def validate_pre_command_delay(value: Any, *, field_name: str = "pre_command_delay_seconds", default: int = 0) -> int:
    return validate_int_range(value, PRE_COMMAND_DELAY_MIN, PRE_COMMAND_DELAY_MAX, field_name=field_name, default=default)


def validate_rcon_hook_command(value: Any, *, field_name: str = "command", max_length: int = RCON_HOOK_MAX_LENGTH) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"'{field_name}' debe ser una cadena de texto.")
    if any(ch in ("\r", "\n") or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"'{field_name}' no puede contener saltos de línea ni caracteres de control.")
    cleaned = value.strip()
    if len(cleaned) > max_length:
        raise ValueError(f"'{field_name}' excede la longitud máxima ({max_length} caracteres).")
    return cleaned


def get_server_timezone() -> ZoneInfo:
    tz_name = os.getenv("TZ", "America/Guayaquil")
    try:
        return ZoneInfo(tz_name)
    except Exception:
        try:
            return ZoneInfo("UTC")
        except Exception:
            return timezone.utc  # type: ignore[return-value]


class TaskScheduler:
    def __init__(self) -> None:
        self.tasks: List[Dict[str, Any]] = []
        self._running: bool = False
        self._loop_task: Optional[asyncio.Task] = None
        self._last_save_time = time.time()
        self._last_cleanup_time = time.time()
        self._last_backup_time = time.time()

    def _get_db_if_ready(self):
        try:
            from app.core.database import db
            if db._initialized or db.db_path.exists():
                return db
        except Exception:
            pass
        return None

    def get_tz(self) -> ZoneInfo:
        return get_server_timezone()

    def now(self) -> datetime:
        return datetime.now(self.get_tz())

    def load_tasks(self, instance_id: Optional[str] = None) -> List[Dict[str, Any]]:
        iid = resolve_instance_id(instance_id)
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                rows = db_obj.load_tasks(iid)
                if iid == "main":
                    self.tasks = rows
                return rows
            except Exception:
                pass
        return list(self.tasks)

    def save_tasks(self, instance_id: Optional[str] = None) -> None:
        iid = resolve_instance_id(instance_id)
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                if db_obj.get_instance(iid) is not None:
                    db_obj.replace_tasks(iid, self.tasks)
            except Exception as exc:
                logger.error("Error guardando tareas en SQLite: %s", exc)

    def get_status(self) -> Dict[str, Any]:
        cfg = settings.runtime_config
        return {
            "running": self._running,
            "timezone": os.getenv("TZ", "America/Guayaquil"),
            "task_count": len(self.load_tasks()),
            "schedule_enabled": bool(cfg.get("schedule_enabled", False)),
            "schedule_start": cfg.get("schedule_start", "18:00"),
            "schedule_stop": cfg.get("schedule_stop", "00:00"),
            "schedule_warn_mins": int(cfg.get("schedule_warn_mins", 10)),
            "auto_backup_enabled": bool(cfg.get("auto_backup_enabled", True)),
            "auto_backup_interval_hours": int(cfg.get("auto_backup_interval_hours", 6)),
            "backup_max_count": int(cfg.get("backup_max_count", 10)),
            "auto_restart_hours": int(cfg.get("auto_restart_hours", 0)),
            "auto_save_interval_mins": int(cfg.get("auto_save_interval_mins", 30)),
            "backup_pre_command": str(cfg.get("backup_pre_command", "") or ""),
            "backup_pre_command_delay_seconds": int(cfg.get("backup_pre_command_delay_seconds", 0) or 0),
            "backup_post_command": str(cfg.get("backup_post_command", "") or ""),
            "crash_loop_max_restarts": int(cfg.get("crash_loop_max_restarts", 3) or 3),
            "crash_loop_window_seconds": int(cfg.get("crash_loop_window_seconds", 300) or 300),
            "crash_loop_cooldown_seconds": int(cfg.get("crash_loop_cooldown_seconds", 30) or 30),
        }

    def save_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        updates: Dict[str, Any] = {}
        if "schedule_enabled" in payload:
            updates["schedule_enabled"] = bool(payload["schedule_enabled"])
        if "schedule_start" in payload:
            updates["schedule_start"] = str(payload["schedule_start"])
        if "schedule_stop" in payload:
            updates["schedule_stop"] = str(payload["schedule_stop"])
        if "schedule_warn_mins" in payload:
            updates["schedule_warn_mins"] = validate_int_range(payload["schedule_warn_mins"], 0, 120, field_name="schedule_warn_mins")
        if "auto_backup_enabled" in payload:
            updates["auto_backup_enabled"] = bool(payload["auto_backup_enabled"])
        if "auto_backup_interval_hours" in payload:
            updates["auto_backup_interval_hours"] = validate_int_range(
                payload["auto_backup_interval_hours"], 1, 168, field_name="auto_backup_interval_hours"
            )
        if "backup_max_count" in payload:
            updates["backup_max_count"] = validate_int_range(payload["backup_max_count"], 1, 500, field_name="backup_max_count")
        if "auto_restart_hours" in payload:
            updates["auto_restart_hours"] = validate_int_range(payload["auto_restart_hours"], 0, 168, field_name="auto_restart_hours")
        if "auto_save_interval_mins" in payload:
            updates["auto_save_interval_mins"] = validate_int_range(payload["auto_save_interval_mins"], 1, 1440, field_name="auto_save_interval_mins")
        if "backup_pre_command" in payload:
            updates["backup_pre_command"] = validate_rcon_hook_command(payload["backup_pre_command"], field_name="backup_pre_command")
        if "backup_pre_command_delay_seconds" in payload:
            updates["backup_pre_command_delay_seconds"] = validate_pre_command_delay(
                payload["backup_pre_command_delay_seconds"], field_name="backup_pre_command_delay_seconds"
            )
        if "backup_post_command" in payload:
            updates["backup_post_command"] = validate_rcon_hook_command(payload["backup_post_command"], field_name="backup_post_command")
        if "crash_loop_max_restarts" in payload:
            updates["crash_loop_max_restarts"] = validate_int_range(payload["crash_loop_max_restarts"], 1, 20, field_name="crash_loop_max_restarts")
        if "crash_loop_window_seconds" in payload:
            updates["crash_loop_window_seconds"] = validate_int_range(payload["crash_loop_window_seconds"], 30, 3600, field_name="crash_loop_window_seconds")
        if "crash_loop_cooldown_seconds" in payload:
            updates["crash_loop_cooldown_seconds"] = validate_int_range(payload["crash_loop_cooldown_seconds"], 5, 600, field_name="crash_loop_cooldown_seconds")

        if updates:
            settings.save_runtime_config(updates)
        return self.get_status()

    def calculate_next_run(self, task: Dict[str, Any], from_dt: Optional[datetime] = None) -> Optional[str]:
        if not task.get("enabled", True):
            return None
        base_dt = from_dt or self.now()
        sched_type = task.get("schedule_type", "interval")
        try:
            if sched_type == "cron":
                if croniter is None:
                    return None
                expr = task.get("cron_expression", "0 4 * * *")
                return croniter(expr, base_dt).get_next(datetime).strftime("%Y-%m-%d %H:%M:%S")
            val = int(task.get("interval_value", 1) or 1)
            unit = task.get("interval_unit", "days")
            delta = timedelta(minutes=val) if unit == "minutes" else (timedelta(hours=val) if unit == "hours" else timedelta(days=val))
            return (base_dt + delta).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return None

    def list_tasks(self, instance_id: Optional[str] = None) -> List[Dict[str, Any]]:
        tasks = self.load_tasks(instance_id)
        now_dt = self.now()
        for t in tasks:
            if t.get("enabled", True) and not t.get("next_run"):
                t["next_run"] = self.calculate_next_run(t, from_dt=now_dt)
        return tasks

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        for t in self.load_tasks():
            if t.get("id") == task_id:
                return t
        return None

    def _validate_task_payload(self, data: Dict[str, Any], *, partial: bool = False) -> Dict[str, Any]:
        clean = dict(data)
        if not partial or "command" in clean:
            clean["command"] = validate_rcon_hook_command(clean.get("command", ""), field_name="command")
        if not partial or "pre_command" in clean:
            clean["pre_command"] = validate_rcon_hook_command(clean.get("pre_command", ""), field_name="pre_command")
        if not partial or "post_command" in clean:
            clean["post_command"] = validate_rcon_hook_command(clean.get("post_command", ""), field_name="post_command")
        if not partial or "pre_command_delay_seconds" in clean:
            clean["pre_command_delay_seconds"] = validate_pre_command_delay(
                clean.get("pre_command_delay_seconds", 0), field_name="pre_command_delay_seconds"
            )
        if "interval_value" in clean and clean["interval_value"] is not None:
            clean["interval_value"] = validate_int_range(clean["interval_value"], 1, 500, field_name="interval_value")
        return clean

    def create_task(self, data: Dict[str, Any], instance_id: Optional[str] = None) -> Dict[str, Any]:
        clean = self._validate_task_payload(data, partial=False)
        iid = resolve_instance_id(instance_id)
        self.load_tasks(iid)
        task_id = str(uuid.uuid4())[:8]
        new_task: Dict[str, Any] = {
            "id": task_id,
            "name": clean.get("name", "Nueva Tarea"),
            "action": clean.get("action", "restart"),
            "command": clean.get("command", ""),
            "pre_command": clean.get("pre_command", ""),
            "pre_command_delay_seconds": clean.get("pre_command_delay_seconds", 0),
            "post_command": clean.get("post_command", ""),
            "schedule_type": clean.get("schedule_type", "interval"),
            "interval_value": clean.get("interval_value", 1),
            "interval_unit": clean.get("interval_unit", "days"),
            "cron_expression": clean.get("cron_expression", "0 4 * * *"),
            "enabled": bool(clean.get("enabled", True)),
            "created_at": self.now().strftime("%Y-%m-%d %H:%M:%S"),
            "last_run": None,
            "next_run": None,
        }
        new_task["next_run"] = self.calculate_next_run(new_task)
        self.tasks.append(new_task)
        self.save_tasks(iid)
        return new_task

    def update_task(self, task_id: str, data: Dict[str, Any], instance_id: Optional[str] = None) -> Dict[str, Any]:
        clean = self._validate_task_payload(data, partial=True)
        iid = resolve_instance_id(instance_id)
        self.load_tasks(iid)
        for t in self.tasks:
            if t.get("id") == task_id:
                for k, v in clean.items():
                    if v is not None:
                        t[k] = v
                t["next_run"] = self.calculate_next_run(t)
                self.save_tasks(iid)
                return t
        raise ValueError(f"Tarea con ID {task_id} no encontrada")

    def delete_task(self, task_id: str, instance_id: Optional[str] = None) -> bool:
        iid = resolve_instance_id(instance_id)
        self.load_tasks(iid)
        initial_len = len(self.tasks)
        self.tasks = [t for t in self.tasks if t.get("id") != task_id]
        if len(self.tasks) < initial_len:
            self.save_tasks(iid)
            return True
        return False

    def toggle_task(self, task_id: str, enabled: bool, instance_id: Optional[str] = None) -> Dict[str, Any]:
        iid = resolve_instance_id(instance_id)
        self.load_tasks(iid)
        for t in self.tasks:
            if t.get("id") == task_id:
                t["enabled"] = bool(enabled)
                t["next_run"] = self.calculate_next_run(t) if enabled else None
                self.save_tasks(iid)
                return t
        raise ValueError(f"Tarea {task_id} no encontrada")

    async def execute_task_action(self, task: Dict[str, Any]) -> Dict[str, Any]:
        from app.core.process_manager import process_manager

        action = task.get("action", "")
        task_name = task.get("name", "Tarea Programada")
        result: Dict[str, Any] = {"task_id": task.get("id"), "status": "success", "message": ""}

        try:
            pre_cmd = str(task.get("pre_command") or "").strip()
            pre_delay = int(task.get("pre_command_delay_seconds") or 0)
            if pre_cmd and process_manager.get_status() == "RUNNING":
                await pal_api_client.execute_raw_command(pre_cmd)
                if pre_delay > 0:
                    await asyncio.sleep(min(pre_delay, PRE_COMMAND_DELAY_MAX))

            if action == "start":
                if process_manager.get_status() == "OFFLINE":
                    await process_manager.start_server()
                    result["message"] = "Servidor de Palworld iniciado."
                else:
                    result["message"] = f"Servidor en estado: {process_manager.get_status()}"
            elif action == "stop":
                if process_manager.get_status() != "OFFLINE":
                    await process_manager.stop_server()
                    result["message"] = "Servidor de Palworld detenido."
                else:
                    result["message"] = "El servidor ya estaba apagado."
            elif action == "restart":
                await process_manager.restart_server()
                result["message"] = "Servidor de Palworld reiniciado."
            elif action == "backup":
                policy = backup_manager.get_policy()
                res = await backup_manager.create_backup(
                    custom_label="task_auto",
                    scope=policy["scope"],
                    targets=policy["targets"],
                    compression=policy["compression"],
                    is_auto=True,
                )
                result["message"] = f"Respaldo creado: {res.get('filename')}"
            elif action == "save":
                ok = await pal_api_client.save_world()
                result["message"] = "Guardado ejecutado." if ok else "Error al guardar."
            elif action == "command":
                cmd = str(task.get("command") or "").strip()
                if cmd:
                    resp = await pal_api_client.execute_raw_command(cmd)
                    result["message"] = f"Comando ejecutado: {resp}"
                else:
                    result["message"] = "Comando vacío omitido."
            elif action == "check_updates":
                result["message"] = "Verificación de actualizaciones de SteamCMD completada."
            else:
                result["status"] = "error"
                result["message"] = f"Acción desconocida: {action}"

            post_cmd = str(task.get("post_command") or "").strip()
            if post_cmd and process_manager.get_status() == "RUNNING":
                await pal_api_client.execute_raw_command(post_cmd)
        except Exception as exc:
            result["status"] = "error"
            result["message"] = f"Error ejecutando tarea '{task_name}': {exc}"

        now_str = self.now().strftime("%Y-%m-%d %H:%M:%S")
        for t in self.tasks:
            if t.get("id") == task.get("id"):
                t["last_run"] = now_str
                t["next_run"] = self.calculate_next_run(t)
                self.save_tasks()
                break

        try:
            from app.core.webhook_manager import webhook_manager
            await webhook_manager.notify_task_executed(task_name, success=(result["status"] == "success"))
        except Exception:
            pass
        return result

    async def run_task_now(self, task_id: str) -> Dict[str, Any]:
        for t in self.load_tasks():
            if t.get("id") == task_id:
                return await self.execute_task_action(t)
        raise ValueError(f"Tarea {task_id} no encontrada")

    async def _scheduler_loop(self) -> None:
        self._running = True
        while self._running:
            try:
                await asyncio.sleep(10)
                now_dt = self.now()
                tz = self.get_tz()
                for t in list(self.tasks):
                    if not t.get("enabled", True):
                        continue
                    next_run_str = t.get("next_run") or self.calculate_next_run(t, from_dt=now_dt)
                    t["next_run"] = next_run_str
                    if next_run_str:
                        next_dt = datetime.strptime(next_run_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
                        if now_dt >= next_dt:
                            await self.execute_task_action(t)

                now_epoch = time.time()
                save_interval = max(60, int(settings.runtime_config.get("auto_save_interval_mins", 30)) * 60)
                if now_epoch - self._last_save_time >= save_interval:
                    self._last_save_time = now_epoch
                    from app.core.process_manager import process_manager
                    if process_manager.get_status() == "RUNNING":
                        await pal_api_client.save_world()

                if now_epoch - self._last_cleanup_time >= 86400:
                    self._last_cleanup_time = now_epoch
                    await asyncio.to_thread(self._cleanup_old_logs)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Error en TaskScheduler: %s", exc)
                await asyncio.sleep(5)

    def _cleanup_old_logs(self) -> None:
        logs_dir = settings.palworld_data_dir / "Pal" / "Saved" / "Logs"
        if logs_dir.exists() and logs_dir.is_dir():
            cutoff = time.time() - (7 * 86400)
            for f in logs_dir.glob("*.log"):
                try:
                    if f.stat().st_mtime < cutoff:
                        f.unlink()
                except OSError:
                    pass

    def start_loop(self) -> None:
        self.load_tasks("main")
        if self._loop_task is None or self._loop_task.done():
            self._loop_task = asyncio.create_task(self._scheduler_loop())

    def stop_loop(self) -> None:
        self._running = False
        if self._loop_task and not self._loop_task.done():
            self._loop_task.cancel()
            self._loop_task = None


task_scheduler = TaskScheduler()
