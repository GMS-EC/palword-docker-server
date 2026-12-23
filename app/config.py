import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("palworldmanager.config")

BASE_DIR = Path(__file__).resolve().parent.parent

_CHANGELOG_VERSION_PATTERN = re.compile(r"^##\s+\[v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\]")
_DEFAULT_APP_VERSION = "2.0.0"
_version_cache_lock = threading.Lock()
_version_cache: Dict[str, Any] = {"path": None, "mtime_ns": None, "version": _DEFAULT_APP_VERSION}


def get_app_version(changelog_path: Optional[Path] = None, fallback: str = _DEFAULT_APP_VERSION) -> str:
    """Lee la versión más reciente desde CHANGELOG.md con caché invalidado por mtime."""
    env_ver = os.getenv("APP_VERSION", "").strip()
    if env_ver and changelog_path is None:
        return env_ver.lstrip("v")

    target = changelog_path or (BASE_DIR / "CHANGELOG.md")
    target_key = str(target)
    try:
        mtime_ns = target.stat().st_mtime_ns
    except OSError:
        return fallback

    with _version_cache_lock:
        if _version_cache["path"] == target_key and _version_cache["mtime_ns"] == mtime_ns:
            return _version_cache["version"]

    parsed_version = fallback
    try:
        with open(target, "r", encoding="utf-8") as fh:
            for line in fh:
                match = _CHANGELOG_VERSION_PATTERN.match(line.strip())
                if match:
                    parsed_version = match.group(1)
                    break
    except OSError:
        parsed_version = fallback

    with _version_cache_lock:
        _version_cache["path"] = target_key
        _version_cache["mtime_ns"] = mtime_ns
        _version_cache["version"] = parsed_version
    return parsed_version


def _load_dotenv_file(dotenv_path: Path) -> None:
    """Carga variables desde .env (stdlib) sin sobrescribir variables ya definidas."""
    if os.getenv("PW_SKIP_DOTENV", "").strip().lower() in ("1", "true", "yes"):
        return
    try:
        if not dotenv_path.exists() or not dotenv_path.is_file():
            return
        for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if not key:
                continue
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            elif " #" in val:
                val = val.split(" #", 1)[0].strip()
            if (key not in os.environ or os.environ[key] == "") and val != "":
                os.environ[key] = val
    except Exception as exc:
        logger.warning("[Config] No se pudo cargar archivo .env (%s): %s", dotenv_path, exc)


_load_dotenv_file(BASE_DIR / ".env")

_RUNTIME_SECRET_KEYS: Tuple[str, ...] = (
    "secret_key",
    "server_password",
    "admin_server_password",
    "discord_webhook_url",
    "rcon_password",
)

_SENSITIVE_KEY_PARTS: Tuple[str, ...] = (
    "password",
    "secret",
    "token",
    "webhook_url",
    "api_key",
)


def _is_sensitive_config_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    if low in _RUNTIME_SECRET_KEYS:
        return True
    return any(part in low for part in _SENSITIVE_KEY_PARTS)


class Settings:
    @property
    def app_version(self) -> str:
        """Versión de la aplicación sincronizada con CHANGELOG.md."""
        return get_app_version(self.base_dir / "CHANGELOG.md")

    def __init__(self) -> None:
        self.base_dir: Path = BASE_DIR

        # En Docker: /home/steam/steamcmd/palworld y /home/steam/palworld-backups
        # En desarrollo local: consolidado bajo ./data/server y ./data/backups
        self.data_dir: Path = self.base_dir / "data"

        default_data = Path(os.getenv("PALWORLD_DATA_DIR", "/home/steam/steamcmd/palworld"))
        if not default_data.exists() and not os.path.exists("/home/steam"):
            default_data = self.data_dir / "server"
        self.palworld_data_dir: Path = default_data

        default_backups = Path(os.getenv("BACKUP_DIR", "/home/steam/palworld-backups"))
        if not default_backups.exists() and not os.path.exists("/home/steam"):
            default_backups = self.data_dir / "backups"
        self.backups_dir: Path = default_backups

        self.log_file: Path = self.palworld_data_dir / "Pal" / "Saved" / "Logs" / "Pal.log"

        # Web Panel Auth
        self.panel_port: int = int(os.getenv("PANEL_PORT", "8080"))
        self.admin_user: str = os.getenv("PANEL_USER", "admin")
        self.admin_password: str = os.getenv("PANEL_PASSWORD", "adminpassword")

        # Archivo legado (solo lectura como fallback mientras no exista SQLite)
        self._config_file = self.palworld_data_dir / "pal_panel_config.json"

        # Estado SQLite (no crear directorios al importar el módulo)
        env_state_dir = os.getenv("PW_STATE_DIR", "").strip()
        self.state_dir: Path = (
            Path(env_state_dir).expanduser()
            if env_state_dir
            else (self.data_dir / ".pw_state")
        )
        env_db_path = os.getenv("PW_DB_PATH", "").strip()
        self.db_path: Path = (
            Path(env_db_path).expanduser()
            if env_db_path
            else (self.state_dir / "palworldmanager.db")
        )
        self.secret_key_file: Path = self.state_dir / ".secret_key"

        self.secret_key: str = self._resolve_base_secret_key()
        self.runtime_config: Dict[str, Any] = self._load_runtime_config()
        if not self.runtime_config.get("secret_key"):
            self.runtime_config["secret_key"] = self.secret_key

        # Puertos y red de Palworld
        self.server_port: int = int(os.getenv("PORT", os.getenv("SERVER_PORT", "8211")))
        self.query_port: int = int(os.getenv("QUERY_PORT", "27015"))
        self.rcon_port: int = int(os.getenv("RCON_PORT", "25575"))
        self.rcon_host: str = os.getenv("RCON_HOST", "127.0.0.1")
        self.rcon_enabled: bool = os.getenv("RCON_ENABLED", "true").lower() in ("true", "1", "yes")

        self.rest_api_port: int = int(os.getenv("REST_API_PORT", "8212"))
        self.rest_api_host: str = os.getenv("REST_API_HOST", "127.0.0.1")
        self.rest_api_enabled: bool = os.getenv("REST_API_ENABLED", "true").lower() in ("true", "1", "yes")

        self.community: bool = os.getenv("COMMUNITY", "false").lower() in ("true", "1", "yes")
        self.public_ip: str = os.getenv("PUBLIC_IP", "")
        self.public_port: int = int(os.getenv("PUBLIC_PORT", str(self.server_port)))

        self._sync_attributes_from_runtime_config()

        # Caché TTL de disco en hilo daemon para no bloquear el event loop
        self._disk_usage_lock = threading.Lock()
        self._disk_usage_ttl_seconds: float = 150.0
        self._disk_usage_bytes: int = 0
        self._disk_usage_ts: float = 0.0
        self._disk_usage_key: Optional[Tuple[str, str, str]] = None
        self._disk_usage_refreshing: bool = False

    def _sync_attributes_from_runtime_config(self) -> None:
        self.server_name: str = self.runtime_config.get(
            "server_name", os.getenv("SERVER_NAME", "Palworld Dedicated Server")
        )
        self.server_description: str = self.runtime_config.get(
            "server_description", os.getenv("SERVER_DESCRIPTION", "Palworld Server hosted with Docker")
        )
        self.server_password: str = self.runtime_config.get(
            "server_password", os.getenv("SERVER_PASSWORD", "")
        )
        self.admin_server_password: str = self.runtime_config.get(
            "admin_server_password", os.getenv("ADMIN_PASSWORD", "adminpassword")
        )
        try:
            self.max_players: int = int(
                self.runtime_config.get("max_players", os.getenv("PLAYERS", os.getenv("MAX_PLAYERS", "32")))
            )
        except Exception:
            self.max_players = 32

    def _read_legacy_json(self) -> Dict[str, Any]:
        if not self._config_file.exists():
            return {}
        try:
            with open(self._config_file, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def _read_persisted_secret_key(self) -> str:
        key_file = self.state_dir / ".secret_key"
        try:
            if key_file.exists() and key_file.is_file() and not key_file.is_symlink():
                val = key_file.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except Exception:
            pass
        return ""

    def _resolve_base_secret_key(self) -> str:
        env_secret = os.getenv("SECRET_KEY", "").strip()
        if env_secret:
            return env_secret

        legacy = self._read_legacy_json()
        saved_secret = str(legacy.get("secret_key", "") or "").strip()
        if saved_secret and not saved_secret.startswith("enc1$"):
            return saved_secret

        persisted = self._read_persisted_secret_key()
        if persisted:
            return persisted

        return secrets.token_hex(32)

    def ensure_persisted_secret_key(self) -> str:
        """Persiste SECRET_KEY en <state_dir>/.secret_key (0600) solo en arranque real (lifespan)."""
        env_secret = os.getenv("SECRET_KEY", "").strip()
        if env_secret:
            self.secret_key = env_secret
            self.runtime_config["secret_key"] = env_secret
            return self.secret_key

        key_file = self.state_dir / ".secret_key"
        existing = self._read_persisted_secret_key()
        if existing:
            try:
                if not key_file.is_symlink() and key_file.exists():
                    os.chmod(key_file, 0o600)
            except OSError:
                pass
            self.secret_key = existing
            self.runtime_config["secret_key"] = existing
            return existing

        self.state_dir.mkdir(parents=True, exist_ok=True)
        if not key_file.is_symlink():
            fd = os.open(str(key_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(self.secret_key + "\n")
            try:
                os.chmod(key_file, 0o600)
            except OSError:
                pass
        self.runtime_config["secret_key"] = self.secret_key
        return self.secret_key

    def _get_crypto_key(self, db_obj: Any = None) -> str:
        if db_obj is not None and getattr(db_obj, "_secret_key_override", None):
            return str(db_obj._secret_key_override)
        env_secret = os.getenv("SECRET_KEY", "").strip()
        if env_secret:
            return env_secret
        return self.secret_key

    def _get_db_for_read(self) -> Optional[Any]:
        try:
            from app.core.database import PalDatabase, db
        except Exception:
            return None

        resolved_self_db = self.db_path.resolve()
        if db._initialized and db.db_path == resolved_self_db:
            return db
        if resolved_self_db.exists():
            if not db._initialized and db.db_path == resolved_self_db:
                return db
            return PalDatabase(
                db_path=resolved_self_db,
                secret_key=self._get_crypto_key(),
                auto_init=False,
            )
        if db._initialized and db.db_path.exists():
            return db
        return None

    def _get_db_for_write(self) -> Any:
        from app.core.database import db

        if not db._initialized:
            resolved_self_db = self.db_path.resolve()
            if db.db_path != resolved_self_db:
                db.rebind(resolved_self_db, secret_key=self._get_crypto_key())
        return db

    def _decrypt_runtime_dict(self, raw_data: Dict[str, Any], secret_key: str) -> Dict[str, Any]:
        from app.core.database import ENC_PREFIX, decrypt_secret

        out: Dict[str, Any] = {}
        for key, value in raw_data.items():
            if isinstance(value, str) and value.startswith(ENC_PREFIX):
                decrypted = decrypt_secret(value, secret_key=secret_key)
                out[key] = self.secret_key if (key == "secret_key" and not decrypted) else decrypted
            else:
                out[key] = value
        return out

    def _encrypt_runtime_dict(self, plain_data: Dict[str, Any], secret_key: str) -> Dict[str, Any]:
        from app.core.database import encrypt_secret

        out: Dict[str, Any] = {}
        for key, value in plain_data.items():
            if _is_sensitive_config_key(key) and isinstance(value, str) and value.strip():
                out[key] = encrypt_secret(value, secret_key=secret_key)
            else:
                out[key] = value
        return out

    def _apply_runtime_defaults(self, data: Dict[str, Any]) -> Dict[str, Any]:
        defaults: Dict[str, Any] = {
            "server_name": os.getenv("SERVER_NAME", "Palworld Dedicated Server"),
            "server_description": os.getenv("SERVER_DESCRIPTION", "Palworld Server hosted with Docker"),
            "server_password": os.getenv("SERVER_PASSWORD", ""),
            "admin_server_password": os.getenv("ADMIN_PASSWORD", "adminpassword"),
            "max_players": int(os.getenv("PLAYERS", os.getenv("MAX_PLAYERS", "32"))),
            "multithreading": True,
            "community": os.getenv("COMMUNITY", "false").lower() in ("true", "1", "yes"),
            "update_on_start": os.getenv("UPDATE_ON_START", "true").lower() in ("true", "1", "yes"),
            "autostart_server": os.getenv("AUTOSTART_SERVER", "false").lower() in ("true", "1", "yes"),
            "discord_webhook_url": os.getenv("DISCORD_WEBHOOK_URL", "").strip(),
            "discord_language": os.getenv("DISCORD_LANGUAGE", "es"),
            "schedule_enabled": os.getenv("SCHEDULE_ENABLED", "false").lower() in ("true", "1", "yes"),
            "schedule_start": os.getenv("SCHEDULE_START", "18:00"),
            "schedule_stop": os.getenv("SCHEDULE_STOP", "00:00"),
            "schedule_warn_mins": int(os.getenv("SCHEDULE_WARN_MINUTES", "10")),
            "auto_backup_enabled": os.getenv("BACKUP_ENABLED", "true").lower() in ("true", "1", "yes"),
            "auto_backup_interval_hours": int(os.getenv("BACKUP_INTERVAL_HOURS", "6")),
            "backup_max_count": int(os.getenv("BACKUP_MAX_COUNT", "10")),
            "auto_restart_hours": int(os.getenv("AUTO_RESTART_HOURS", "0")),
            "auto_save_interval_mins": int(os.getenv("AUTO_SAVE_INTERVAL_MINS", "30")),
        }
        for k, v in defaults.items():
            if k not in data:
                data[k] = v
        return data

    def _load_runtime_config(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {}
        loaded_from_db = False

        db_obj = self._get_db_for_read()
        if db_obj is not None:
            try:
                stored = db_obj.get_meta_json("runtime_config")
                if isinstance(stored, dict):
                    crypto_key = self._get_crypto_key(db_obj)
                    data = self._decrypt_runtime_dict(stored, secret_key=crypto_key)
                    loaded_from_db = True
            except Exception:
                data = {}

        if not loaded_from_db:
            legacy = self._read_legacy_json()
            if legacy:
                data = legacy

        return self._apply_runtime_defaults(data)

    def reload_runtime_config(self) -> Dict[str, Any]:
        """Recarga runtime_config desde SQLite kv_meta y sincroniza atributos."""
        self.runtime_config = self._load_runtime_config()
        if not self.runtime_config.get("secret_key"):
            self.runtime_config["secret_key"] = self.secret_key
        self._sync_attributes_from_runtime_config()
        return self.runtime_config

    def save_runtime_config(self, new_config: Dict[str, Any]) -> None:
        self.runtime_config.update(new_config)
        self._sync_attributes_from_runtime_config()
        try:
            db_obj = self._get_db_for_write()
            crypto_key = self._get_crypto_key(db_obj)
            encrypted_payload = self._encrypt_runtime_dict(self.runtime_config, secret_key=crypto_key)
            db_obj.set_meta_json("runtime_config", encrypted_payload)

            if any(k in new_config for k in ("discord_webhook_url", "discord_language", "discord_events")):
                from app.core.instance_context import get_current_instance_id
                active_iid = get_current_instance_id()
                if db_obj.get_instance(active_iid) is not None:
                    wh_url = str(self.runtime_config.get("discord_webhook_url") or "").strip()
                    wh_lang = str(self.runtime_config.get("discord_language") or "es").strip().lower()
                    wh_events = self.runtime_config.get("discord_events")
                    if not isinstance(wh_events, dict):
                        wh_events = {}
                    db_obj.save_webhook(
                        active_iid,
                        {
                            "url": wh_url,
                            "enabled": bool(wh_url),
                            "language": wh_lang,
                            "events": wh_events,
                        },
                    )
        except Exception as exc:
            logger.error("[Config] Error guardando runtime_config en SQLite: %s", exc)

    # Límites configurables de recursos (CPU_LIMIT, MEM_LIMIT, DISK_QUOTA_GB)
    @staticmethod
    def parse_mem_limit_bytes(raw: Optional[str]) -> Optional[int]:
        val = str(raw or "").strip().lower()
        if not val or val in ("0", "none", "unlimited", "max"):
            return None
        try:
            if val.endswith("gb"):
                n = float(val[:-2])
                return int(n * (1024 ** 3)) if n > 0 else None
            if val.endswith("g"):
                n = float(val[:-1])
                return int(n * (1024 ** 3)) if n > 0 else None
            if val.endswith("mb"):
                n = float(val[:-2])
                return int(n * (1024 ** 2)) if n > 0 else None
            if val.endswith("m"):
                n = float(val[:-1])
                return int(n * (1024 ** 2)) if n > 0 else None
            if val.endswith("kb"):
                n = float(val[:-2])
                return int(n * 1024) if n > 0 else None
            if val.endswith("k"):
                n = float(val[:-1])
                return int(n * 1024) if n > 0 else None
            n = float(val)
            if n <= 0:
                return None
            # Si viene un número pequeño sin sufijo (ej. MEM_LIMIT=8 en CasaOS/Compose), interpretarlo como GB
            if n < 1024:
                return int(n * (1024 ** 3))
            return int(n)
        except Exception:
            return None

    @property
    def cpu_limit(self) -> Optional[float]:
        rt_val = self.runtime_config.get("cpu_limit") if isinstance(self.runtime_config, dict) else None
        if rt_val not in (None, "", 0, "0"):
            try:
                v = float(rt_val)
                if v > 0:
                    return round(v, 2)
            except Exception:
                pass
        raw = os.getenv("CPU_LIMIT", "").strip()
        if not raw:
            return None
        try:
            v = float(raw)
            return round(v, 2) if v > 0 else None
        except Exception:
            return None

    @property
    def mem_limit_bytes(self) -> Optional[int]:
        rt_val = self.runtime_config.get("mem_limit_gb") if isinstance(self.runtime_config, dict) else None
        if rt_val not in (None, "", 0, "0"):
            parsed = self.parse_mem_limit_bytes(str(rt_val))
            if parsed and parsed > 0:
                return parsed
        return self.parse_mem_limit_bytes(os.getenv("MEM_LIMIT", os.getenv("MEMORY_LIMIT", "")))

    @property
    def disk_quota_gb(self) -> float:
        rt_val = self.runtime_config.get("disk_quota_gb") if isinstance(self.runtime_config, dict) else None
        if rt_val not in (None, "", 0, "0"):
            try:
                v = float(rt_val)
                if v > 0:
                    return v
            except Exception:
                pass
        raw = os.getenv("DISK_QUOTA_GB", os.getenv("MAX_DISK_GB", "")).strip()
        if not raw:
            return 0.0
        try:
            v = float(raw)
            return v if v > 0 else 0.0
        except Exception:
            return 0.0

    @property
    def disk_quota_bytes(self) -> int:
        gb = self.disk_quota_gb
        return int(gb * (1024 ** 3)) if gb > 0 else 0

    @property
    def net_interface(self) -> str:
        """Interfaz de red opcional a monitorear (ej. eth0). Vacío = autodetección."""
        return os.getenv("NET_INTERFACE", "").strip()

    @property
    def net_metrics_mode(self) -> str:
        """Modo de medición de red: 'auto', 'app_http', 'container_nic' o 'host_nic'."""
        raw = os.getenv("NET_METRICS_MODE", "auto").strip().lower()
        if raw in ("app", "app_http", "panel"):
            return "app_http"
        if raw in ("nic", "container", "container_nic"):
            return "container_nic"
        if raw in ("host", "host_nic"):
            return "host_nic"
        return "auto"

    def _scan_app_disk_usage_bytes(self) -> int:
        """Recorrido real de disco con deduplicación por (st_dev, st_ino) para evitar doble conteo en montajes solapados."""
        candidates = []
        for p in (self.palworld_data_dir, self.backups_dir, self.data_dir):
            if p is None:
                continue
            try:
                rp = Path(p).resolve()
                if rp.exists():
                    candidates.append(rp)
            except Exception:
                continue

        roots = []
        for p in sorted(set(candidates), key=lambda x: len(x.parts)):
            if any(p == r or r in p.parents for r in roots):
                continue
            roots.append(p)

        seen_dirs = set()
        seen_files = set()
        total = 0
        for root in roots:
            try:
                for dirpath, dirnames, filenames in os.walk(root):
                    try:
                        dst = os.stat(dirpath)
                        dir_key = (dst.st_dev, dst.st_ino)
                        if dir_key != (0, 0):
                            if dir_key in seen_dirs:
                                dirnames[:] = []
                                continue
                            seen_dirs.add(dir_key)
                    except OSError:
                        pass

                    for fn in filenames:
                        fpath = os.path.join(dirpath, fn)
                        try:
                            st = os.lstat(fpath)
                            if st.st_ino:
                                fkey = (st.st_dev, st.st_ino)
                                if fkey in seen_files:
                                    continue
                                seen_files.add(fkey)
                            total += int(st.st_size)
                        except OSError:
                            pass
            except OSError:
                pass
        return total

    def _refresh_disk_usage_worker(self, scan_key: Tuple[str, str, str]) -> None:
        try:
            total = self._scan_app_disk_usage_bytes()
        except Exception:
            total = 0
        finally:
            with self._disk_usage_lock:
                if self._disk_usage_key == scan_key:
                    self._disk_usage_bytes = total
                    self._disk_usage_ts = time.monotonic()
                self._disk_usage_refreshing = False

    def get_app_disk_usage_bytes(self, *, force_refresh: bool = False) -> int:
        """Devuelve espacio usado en disco con caché TTL (150s) y refresco en hilo daemon."""
        cur_key = (str(self.palworld_data_dir), str(self.backups_dir), str(self.data_dir))
        if force_refresh:
            total = self._scan_app_disk_usage_bytes()
            with self._disk_usage_lock:
                self._disk_usage_key = cur_key
                self._disk_usage_bytes = total
                self._disk_usage_ts = time.monotonic()
                self._disk_usage_refreshing = False
            return total

        now = time.monotonic()
        with self._disk_usage_lock:
            if self._disk_usage_key != cur_key:
                self._disk_usage_key = cur_key
                self._disk_usage_bytes = 0
                self._disk_usage_ts = 0.0

            is_fresh = (
                self._disk_usage_ts > 0.0
                and (now - self._disk_usage_ts) < self._disk_usage_ttl_seconds
            )
            if not is_fresh and not self._disk_usage_refreshing:
                self._disk_usage_refreshing = True
                worker = threading.Thread(
                    target=self._refresh_disk_usage_worker,
                    args=(cur_key,),
                    daemon=True,
                    name="pw-disk-usage-scan",
                )
                worker.start()
            return self._disk_usage_bytes

    def invalidate_disk_usage_cache(self) -> None:
        with self._disk_usage_lock:
            self._disk_usage_ts = 0.0

    def check_disk_quota(self, additional_bytes: int = 0) -> Tuple[bool, int, int]:
        """Devuelve (allowed, used_bytes, quota_bytes)."""
        quota = self.disk_quota_bytes
        if quota <= 0:
            return True, 0, 0
        force = (self._disk_usage_ts == 0.0)
        used = self.get_app_disk_usage_bytes(force_refresh=force)
        add = max(0, int(additional_bytes or 0))
        return (used + add) <= quota, used, quota


settings = Settings()
