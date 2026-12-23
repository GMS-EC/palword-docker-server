"""Registro unificado y thread-safe de runtimes por instancia de servidor Palworld.

No importa process_manager, database, backup_manager ni task_scheduler para mantener
el grafo de dependencias acíclico y no tocar el disco al importar.
"""

import asyncio
import re
import threading
import unicodedata
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set

from app.config import settings
from app.core.instance_context import (
    DEFAULT_INSTANCE_ID,
    get_current_instance_id,
    sanitize_instance_id,
    validate_instance_id,
)
from app.core.rcon_client import PalRconClient

ALT_SAVE_DIR_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
DEFAULT_LOG_BUFFER_MAXLEN = 1000
_SECRET_KEY_PARTS = ("password", "secret", "token", "webhook", "api_key")


def validate_alt_save_dir(alt_save_dir: Any, fallback: Optional[str] = None) -> str:
    """Valida el nombre de subcarpeta de guardado contra path traversal."""
    if alt_save_dir is None or (isinstance(alt_save_dir, str) and not alt_save_dir.strip()):
        if fallback is not None:
            alt_save_dir = fallback
        else:
            raise ValueError("alt_save_dir no puede estar vacío.")

    if not isinstance(alt_save_dir, str):
        raise ValueError(f"alt_save_dir inválido (se esperaba str): {alt_save_dir!r}")

    cleaned = alt_save_dir.strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or not ALT_SAVE_DIR_PATTERN.fullmatch(cleaned)
    ):
        raise ValueError(
            f"alt_save_dir inválido o inseguro: {alt_save_dir!r}. "
            "Debe coincidir con ^[a-zA-Z0-9._-]{1,64}$ sin separadores ni '..'."
        )

    saved_root = (settings.palworld_data_dir / "Pal" / "Saved").resolve()
    candidate = (saved_root / cleaned).resolve()
    try:
        candidate.relative_to(saved_root)
    except ValueError as exc:
        raise ValueError(f"alt_save_dir fuera del directorio permitido: {alt_save_dir!r}") from exc

    return cleaned


def generate_save_dir_slug(
    name: str,
    existing_dirs: Optional[Set[str]] = None,
    saved_root: Optional[Path] = None,
) -> str:
    """Genera un nombre de carpeta seguro para Linux desde `name` con sufijo -2, -3 si ya existe."""
    normalized = unicodedata.normalize("NFKD", str(name or ""))
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    ascii_text = re.sub(r"\s+", "-", ascii_text.strip())
    slug = re.sub(r"[^a-z0-9_-]+", "-", ascii_text)
    slug = re.sub(r"-{2,}", "-", slug).strip("_-")
    base = slug[:56] or "server"

    taken = {str(d).strip().lower() for d in (existing_dirs or set()) if str(d).strip()}
    if saved_root is None:
        saved_root = (settings.palworld_data_dir / "Pal" / "Saved").resolve()

    def _is_taken(candidate: str) -> bool:
        if candidate.lower() in taken:
            return True
        try:
            return (saved_root / candidate).exists()
        except OSError:
            return False

    if not _is_taken(base):
        return base

    idx = 2
    while True:
        suffix = f"-{idx}"
        candidate = f"{base[:64 - len(suffix)]}{suffix}"
        if not _is_taken(candidate):
            return candidate
        idx += 1


def strip_secrets(data: Dict[str, Any]) -> Dict[str, Any]:
    clean: Dict[str, Any] = {}
    for key, value in data.items():
        key_lower = str(key).lower()
        if any(part in key_lower for part in _SECRET_KEY_PARTS):
            continue
        clean[key] = value
    return clean


class InstanceRuntime:
    """Estado aislado de consola, RCON, rutas y puertos para una instancia Palworld."""

    def __init__(
        self,
        instance_id: str,
        *,
        name: Optional[str] = None,
        map_name: Optional[str] = None,
        session_name: Optional[str] = None,
        alt_save_dir: Optional[str] = None,
        server_port: Optional[int] = None,
        query_port: Optional[int] = None,
        rcon_port: Optional[int] = None,
        rest_api_port: Optional[int] = None,
        rcon_host: Optional[str] = None,
        rcon_password: Optional[str] = None,
        server_password: Optional[str] = None,
        max_players: Optional[int] = None,
        public_address: Optional[str] = None,
        public_query_address: Optional[str] = None,
        enabled: bool = True,
        is_primary: Optional[bool] = None,
        max_log_lines: int = DEFAULT_LOG_BUFFER_MAXLEN,
    ) -> None:
        self.instance_id: str = validate_instance_id(instance_id)
        self.is_primary: bool = (
            bool(is_primary) if is_primary is not None else (self.instance_id == DEFAULT_INSTANCE_ID)
        )
        self.map_name: str = str(map_name or "Palpagos")
        self.name: str = str(name or self.instance_id)
        self.session_name: str = str(session_name or settings.server_name)
        self.alt_save_dir: str = validate_alt_save_dir(alt_save_dir, fallback="SaveGames")

        self.server_port: int = int(server_port if server_port is not None else settings.server_port)
        self.query_port: int = int(query_port if query_port is not None else settings.query_port)
        self.rcon_port: int = int(rcon_port if rcon_port is not None else settings.rcon_port)
        self.rest_api_port: int = int(rest_api_port if rest_api_port is not None else settings.rest_api_port)
        self.rcon_host: str = str(rcon_host or settings.rcon_host)
        self.max_players: int = int(max_players if max_players is not None else settings.max_players)
        self.public_address: str = str(public_address or "").strip()
        self.public_query_address: str = str(public_query_address or "").strip()
        self.enabled: bool = bool(enabled)

        self._rcon_password: str = (
            str(rcon_password) if rcon_password is not None else settings.admin_server_password
        )
        self._server_password: str = (
            str(server_password) if server_password is not None else settings.server_password
        )

        self.status: str = "OFFLINE"
        self.process: Optional[asyncio.subprocess.Process] = None
        self.reader_task: Optional[asyncio.Task] = None
        self.log_file_task: Optional[asyncio.Task] = None
        self.readiness_task: Optional[asyncio.Task] = None
        self.started_at: Optional[float] = None
        self.intentional_stop: bool = False
        self.server_up_detected: bool = False
        self.is_simulation: bool = False

        self.log_buffer: Deque[str] = deque(maxlen=max(50, int(max_log_lines)))
        self.connected_websockets: Set[Any] = set()

        self.rcon: PalRconClient = PalRconClient(
            host=self.rcon_host,
            port=self.rcon_port,
            password=self._rcon_password,
        )

    def update_config(self, config: Dict[str, Any]) -> None:
        if "name" in config and config["name"] is not None:
            self.name = str(config["name"]).strip() or self.name
        if "map" in config and config["map"] is not None:
            self.map_name = str(config["map"]).strip() or self.map_name
        elif "map_name" in config and config["map_name"] is not None:
            self.map_name = str(config["map_name"]).strip() or self.map_name
        if "session_name" in config and config["session_name"] is not None:
            self.session_name = str(config["session_name"]).strip() or self.session_name
        if "alt_save_dir" in config and config["alt_save_dir"] is not None:
            self.alt_save_dir = validate_alt_save_dir(config["alt_save_dir"], fallback="SaveGames")
        if "server_port" in config and config["server_port"] is not None:
            self.server_port = int(config["server_port"])
        if "query_port" in config and config["query_port"] is not None:
            self.query_port = int(config["query_port"])
        if "rest_api_port" in config and config["rest_api_port"] is not None:
            self.rest_api_port = int(config["rest_api_port"])
        if "max_players" in config and config["max_players"] is not None:
            self.max_players = int(config["max_players"])
        if "public_address" in config and config["public_address"] is not None:
            self.public_address = str(config["public_address"]).strip()
        if "public_query_address" in config and config["public_query_address"] is not None:
            self.public_query_address = str(config["public_query_address"]).strip()
        if "enabled" in config and config["enabled"] is not None:
            self.enabled = bool(config["enabled"])
        if "is_primary" in config and config["is_primary"] is not None:
            self.is_primary = bool(config["is_primary"])
        if "server_password" in config and config["server_password"] is not None:
            self._server_password = str(config["server_password"])

        rcon_changed = False
        if "rcon_port" in config and config["rcon_port"] is not None:
            new_rcon_port = int(config["rcon_port"])
            if new_rcon_port != self.rcon_port:
                self.rcon_port = new_rcon_port
                rcon_changed = True
        if "rcon_host" in config and config["rcon_host"] is not None:
            new_rcon_host = str(config["rcon_host"]).strip() or settings.rcon_host
            if new_rcon_host != self.rcon_host:
                self.rcon_host = new_rcon_host
                rcon_changed = True
        if "rcon_password" in config and config["rcon_password"] is not None:
            new_rcon_pass = str(config["rcon_password"])
            if new_rcon_pass != self._rcon_password:
                self._rcon_password = new_rcon_pass
                rcon_changed = True

        if rcon_changed:
            self.rcon = PalRconClient(
                host=self.rcon_host,
                port=self.rcon_port,
                password=self._rcon_password,
            )

    def get_rcon_password(self) -> str:
        return self._rcon_password

    def get_server_password(self) -> str:
        return self._server_password

    def append_log(self, line: str) -> None:
        clean_line = str(line).rstrip("\r\n")
        if clean_line:
            self.log_buffer.append(clean_line)

    def get_logs(self) -> List[str]:
        return list(self.log_buffer)

    def get_ports(self) -> Dict[str, int]:
        return {
            "server_port": self.server_port,
            "query_port": self.query_port,
            "rcon_port": self.rcon_port,
            "rest_api_port": self.rest_api_port,
        }

    def get_paths(self) -> Dict[str, Path]:
        pw_data_dir = settings.palworld_data_dir
        saved_root = (pw_data_dir / "Pal" / "Saved").resolve()
        safe_alt_save = validate_alt_save_dir(self.alt_save_dir, fallback="SaveGames")
        save_dir = (saved_root / safe_alt_save).resolve()
        save_dir.relative_to(saved_root)

        if self.instance_id == DEFAULT_INSTANCE_ID:
            config_dir = saved_root / "Config" / "LinuxServer"
            log_file = settings.log_file
        else:
            config_dir = save_dir / "Config" / "LinuxServer"
            log_file = save_dir / "Logs" / "Pal.log"

        return {
            "palworld_data_dir": pw_data_dir,
            "saved_root": saved_root,
            "save_dir": save_dir,
            "config_dir": config_dir,
            "log_file": log_file,
            "server_sh": pw_data_dir / "PalServer.sh",
            "server_bin": pw_data_dir / "Pal" / "Binaries" / "Linux" / "PalServer-Linux-Shipping",
        }

    def to_snapshot(self) -> Dict[str, Any]:
        paths = self.get_paths()
        pid = self.process.pid if (self.process and self.process.returncode is None) else None
        return {
            "id": self.instance_id,
            "name": self.name,
            "map": self.map_name,
            "session_name": self.session_name,
            "alt_save_dir": self.alt_save_dir,
            "server_port": self.server_port,
            "query_port": self.query_port,
            "rcon_port": self.rcon_port,
            "rest_api_port": self.rest_api_port,
            "max_players": self.max_players,
            "public_address": self.public_address,
            "public_query_address": self.public_query_address,
            "enabled": self.enabled,
            "is_primary": self.is_primary,
            "status": self.status,
            "pid": pid,
            "started_at": self.started_at,
            "log_lines": len(self.log_buffer),
            "paths": {k: str(v) for k, v in paths.items()},
        }


class InstanceRegistry:
    """Registro thread-safe indexado por instance_id para instancias Palworld."""

    def __init__(self, max_log_lines: int = DEFAULT_LOG_BUFFER_MAXLEN) -> None:
        self._lock = threading.RLock()
        self._runtimes: Dict[str, InstanceRuntime] = {}
        self._max_log_lines: int = max(50, int(max_log_lines))

    def _build_default_main_runtime(self) -> InstanceRuntime:
        return InstanceRuntime(
            instance_id=DEFAULT_INSTANCE_ID,
            name=settings.server_name or DEFAULT_INSTANCE_ID,
            map_name="Palpagos",
            session_name=settings.server_name,
            alt_save_dir="SaveGames",
            server_port=settings.server_port,
            query_port=settings.query_port,
            rcon_port=settings.rcon_port,
            rest_api_port=settings.rest_api_port,
            rcon_host=settings.rcon_host,
            rcon_password=settings.admin_server_password,
            server_password=settings.server_password,
            max_players=settings.max_players,
            enabled=True,
            is_primary=True,
            max_log_lines=self._max_log_lines,
        )

    def register(
        self,
        instance_id: str,
        config: Optional[Dict[str, Any]] = None,
    ) -> InstanceRuntime:
        iid = validate_instance_id(instance_id)
        cfg = dict(config or {})

        with self._lock:
            existing = self._runtimes.get(iid)
            if existing is not None:
                existing.update_config(cfg)
                return existing

            map_name = str(cfg.get("map") or cfg.get("map_name") or "Palpagos")
            rt = InstanceRuntime(
                instance_id=iid,
                name=cfg.get("name") or iid,
                map_name=map_name,
                session_name=cfg.get("session_name") or str(cfg.get("name") or settings.server_name),
                alt_save_dir=cfg.get("alt_save_dir") or ("SaveGames" if iid == DEFAULT_INSTANCE_ID else iid),
                server_port=cfg.get("server_port", settings.server_port),
                query_port=cfg.get("query_port", settings.query_port),
                rcon_port=cfg.get("rcon_port", settings.rcon_port),
                rest_api_port=cfg.get("rest_api_port", settings.rest_api_port),
                rcon_host=cfg.get("rcon_host", settings.rcon_host),
                rcon_password=cfg.get("rcon_password", settings.admin_server_password),
                server_password=cfg.get("server_password", settings.server_password),
                max_players=cfg.get("max_players", settings.max_players),
                public_address=cfg.get("public_address", ""),
                public_query_address=cfg.get("public_query_address", ""),
                enabled=bool(cfg.get("enabled", True)),
                is_primary=bool(cfg.get("is_primary", iid == DEFAULT_INSTANCE_ID)),
                max_log_lines=self._max_log_lines,
            )

            self._runtimes[iid] = rt
            return rt

    def get_or_none(self, instance_id: str) -> Optional[InstanceRuntime]:
        iid = validate_instance_id(instance_id)
        with self._lock:
            return self._runtimes.get(iid)

    def resolve_instance_id(
        self,
        instance_id: Optional[str] = None,
        *,
        default: str = DEFAULT_INSTANCE_ID,
    ) -> str:
        safe_default = sanitize_instance_id(default, default=DEFAULT_INSTANCE_ID)
        if instance_id is not None:
            return sanitize_instance_id(str(instance_id), default=safe_default)
        ctx_iid = get_current_instance_id()
        return sanitize_instance_id(ctx_iid or safe_default, default=DEFAULT_INSTANCE_ID)

    def resolve_runtime(
        self,
        instance_id: Optional[str] = None,
        *,
        default: str = DEFAULT_INSTANCE_ID,
    ) -> Optional[InstanceRuntime]:
        """Devuelve el runtime registrado para instance_id o None si no existe (sin crear fantasmas)."""
        iid = self.resolve_instance_id(instance_id, default=default)
        return self.get_or_none(iid)

    def get(
        self,
        instance_id: Optional[str] = None,
        *,
        fallback_to_main: bool = False,
    ) -> InstanceRuntime:
        target = get_current_instance_id() if instance_id is None else instance_id
        iid = validate_instance_id(target)

        with self._lock:
            rt = self._runtimes.get(iid)
            if rt is not None:
                return rt
            if fallback_to_main and self._runtimes:
                return next(iter(self._runtimes.values()))
            raise KeyError(f"Instancia no registrada en InstanceRegistry: {iid}")

    def get_current(self) -> InstanceRuntime:
        return self.get(get_current_instance_id(), fallback_to_main=True)

    def has(self, instance_id: str) -> bool:
        try:
            iid = validate_instance_id(instance_id)
        except ValueError:
            return False
        with self._lock:
            return iid in self._runtimes

    def unregister(self, instance_id: str) -> Optional[InstanceRuntime]:
        iid = validate_instance_id(instance_id)
        with self._lock:
            return self._runtimes.pop(iid, None)

    def list_ids(self) -> List[str]:
        with self._lock:
            return list(self._runtimes.keys())

    def list_runtimes(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [rt.to_snapshot() for rt in self._runtimes.values()]

    def get_snapshot(self, instance_id: Optional[str] = None) -> Dict[str, Any]:
        rt = self.get(instance_id, fallback_to_main=(instance_id is None))
        return rt.to_snapshot()

    def resolve_paths(self, instance_id: Optional[str] = None) -> Dict[str, Path]:
        rt = self.resolve_runtime(instance_id)
        if rt is not None:
            return rt.get_paths()
        return self._build_default_main_runtime().get_paths()

    def resolve_ports(self, instance_id: Optional[str] = None) -> Dict[str, int]:
        rt = self.resolve_runtime(instance_id)
        if rt is not None:
            return rt.get_ports()
        return self._build_default_main_runtime().get_ports()

    def reset(self) -> None:
        with self._lock:
            self._runtimes.clear()


instance_registry = InstanceRegistry()


def resolve_instance_id(
    instance_id: Optional[str] = None,
    *,
    default: str = DEFAULT_INSTANCE_ID,
) -> str:
    return instance_registry.resolve_instance_id(instance_id, default=default)


def resolve_runtime(
    instance_id: Optional[str] = None,
    *,
    default: str = DEFAULT_INSTANCE_ID,
) -> Optional[InstanceRuntime]:
    return instance_registry.resolve_runtime(instance_id, default=default)
