"""Aplicación principal FastAPI de Palworld Server Manager."""

import asyncio
import json
import logging
import os
import platform
import re
import time
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs

import psutil
from fastapi import (
    Depends,
    FastAPI,
    Form,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware

from app.config import BASE_DIR, get_app_version, settings
from app.core.activity_manager import activity_manager
from app.core.database import db
from app.core.diagnostic_manager import diagnostic_manager
from app.core.instance_context import (
    DEFAULT_INSTANCE_ID,
    get_current_instance_id,
    reset_current_instance_id,
    sanitize_instance_id,
    set_current_instance_id,
)
from app.core.instance_registry import instance_registry
from app.core.metrics_manager import metrics_manager
from app.core.mfa import create_mfa_challenge_token
from app.core.pal_api_client import pal_api_client
from app.core.pal_settings_manager import pal_settings_manager
from app.core.player_manager import player_manager
from app.core.process_manager import process_manager
from app.core.rbac_manager import WILDCARD_PERMISSION, rbac_manager
from app.core.security import (
    SESSION_COOKIE_NAME,
    SESSION_DURATION_SECONDS,
    SESSION_TIMEOUT_MINUTES,
    check_login_rate_limit,
    create_session_token,
    get_trusted_client_ip,
    is_authenticated,
    is_https_request,
    record_failed_login,
    require_auth,
    reset_failed_login,
    revoke_session_token,
    verify_admin_credentials,
)
from app.core.task_scheduler import task_scheduler
from app.core.webhook_manager import webhook_manager
from app.routers import account as account_router
from app.routers import activity as activity_router
from app.routers import backups as backups_router
from app.routers import files as files_router
from app.routers import instances as instances_router
from app.routers import notifications as notifications_router
from app.routers import settings as settings_router
from app.routers import tasks as tasks_router
from app.routers import users as users_router
from app.routers.instances import system_router as instances_system_router


def _safe_json_for_html(obj: Any) -> str:
    return (
        json.dumps(obj)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _extract_request_token(request: Request) -> Optional[str]:
    tok = request.cookies.get(SESSION_COOKIE_NAME)
    if tok:
        return tok
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return None


class InstanceContextMiddleware:
    """Middleware ASGI puro para aislar instance_id en HTTP y WebSocket."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _parse_cookie(cookie_header: str) -> Optional[str]:
        if not cookie_header:
            return None
        cookies = SimpleCookie()
        try:
            cookies.load(cookie_header)
            morsel = cookies.get("pw_instance")
            if morsel and morsel.value.strip():
                return morsel.value.strip()
        except Exception:
            pass
        for part in cookie_header.split(";"):
            if "=" in part:
                name, val = part.split("=", 1)
                if name.strip() == "pw_instance" and val.strip():
                    return val.strip()
        return None

    @classmethod
    def _extract_raw_instance_id(cls, scope: Dict[str, Any]) -> Optional[str]:
        cookie_parts: List[str] = []
        for key_bytes, val_bytes in scope.get("headers") or ():
            key = key_bytes.decode("latin-1").lower()
            if key == "x-pw-instance":
                val = val_bytes.decode("latin-1").strip()
                if val:
                    return val
            elif key == "cookie":
                cval = val_bytes.decode("latin-1").strip()
                if cval:
                    cookie_parts.append(cval)

        query_bytes = scope.get("query_string") or b""
        if query_bytes:
            parsed_qs = parse_qs(query_bytes.decode("latin-1"), keep_blank_values=False)
            vals = parsed_qs.get("instance")
            if vals and vals[0].strip():
                return vals[0].strip()

        return cls._parse_cookie("; ".join(cookie_parts)) if cookie_parts else None

    async def __call__(self, scope, receive, send):
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        raw_iid = self._extract_raw_instance_id(scope)
        if raw_iid is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", raw_iid):
            path = str(scope.get("path") or "/")
            if scope.get("type") == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            if path.startswith("/api/"):
                body = json.dumps({"detail": "Identificador de instancia inválido."}).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 400,
                    "headers": [(b"content-type", b"application/json; charset=utf-8")],
                })
                await send({"type": "http.response.body", "body": body})
                return
        iid = sanitize_instance_id(raw_iid, default=DEFAULT_INSTANCE_ID)
        token = set_current_instance_id(iid)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_current_instance_id(token)


class AppTrafficMiddleware:
    """Contabiliza bytes HTTP/WS propios del panel en memoria sin tocar SQLite."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _estimate_request_head_bytes(scope: Dict[str, Any]) -> int:
        total = len(str(scope.get("method") or "GET")) + len(str(scope.get("path") or "/")) + 12
        qs = scope.get("query_string") or b""
        if qs:
            total += len(qs) + 1
        for k, v in scope.get("headers") or ():
            total += len(k) + len(v) + 4
        return total

    @staticmethod
    def _estimate_response_head_bytes(message: Dict[str, Any]) -> int:
        total = 17
        for k, v in message.get("headers") or ():
            total += len(k) + len(v) + 4
        return total

    async def __call__(self, scope, receive, send):
        scope_type = scope.get("type")
        if scope_type == "http":
            rx_acc = self._estimate_request_head_bytes(scope)
            tx_acc = 0

            async def counting_receive():
                nonlocal rx_acc
                msg = await receive()
                if msg.get("type") == "http.request" and msg.get("body"):
                    rx_acc += len(msg["body"])
                return msg

            async def counting_send(msg):
                nonlocal tx_acc
                mtype = msg.get("type")
                if mtype == "http.response.start":
                    tx_acc += self._estimate_response_head_bytes(msg)
                elif mtype == "http.response.body" and msg.get("body"):
                    tx_acc += len(msg["body"])
                await send(msg)

            try:
                await self.app(scope, counting_receive, counting_send)
            finally:
                metrics_manager.record_app_traffic(rx_bytes=rx_acc, tx_bytes=tx_acc)
            return

        if scope_type == "websocket":
            metrics_manager.record_app_traffic(rx_bytes=self._estimate_request_head_bytes(scope), tx_bytes=0)

            async def ws_receive():
                msg = await receive()
                if msg.get("type") == "websocket.receive":
                    raw = msg.get("bytes")
                    if raw is not None:
                        metrics_manager.record_app_traffic(rx_bytes=len(raw))
                    elif msg.get("text"):
                        metrics_manager.record_app_traffic(rx_bytes=len(msg["text"].encode("utf-8")))
                return msg

            async def ws_send(msg):
                if msg.get("type") == "websocket.send":
                    raw = msg.get("bytes")
                    if raw is not None:
                        metrics_manager.record_app_traffic(tx_bytes=len(raw))
                    elif msg.get("text"):
                        metrics_manager.record_app_traffic(tx_bytes=len(msg["text"].encode("utf-8")))
                await send(msg)

            await self.app(scope, ws_receive, ws_send)
            return

        await self.app(scope, receive, send)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "img-src 'self' data: https:; "
            "connect-src 'self' ws: wss:; "
            "frame-ancestors 'none'; "
            "object-src 'none'; "
            "form-action 'self'; "
            "base-uri 'self'"
        )
        if is_https_request(request):
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


class RbacMiddleware:
    """Middleware ASGI default-deny para /api/* y /ws/* con bypass público previo a SQLite."""

    PUBLIC_PATHS = frozenset({
        "/health",
        "/login",
        "/logout",
        "/manifest.json",
        "/sw.js",
        "/favicon.ico",
        "/api/version",
        "/api/auth/status",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/logout-revoke",
        "/api/auth/login/2fa",
        "/api/auth/passkeys/login/options",
        "/api/auth/passkeys/login/verify",
    })
    AUTH_ONLY_API_PATHS = frozenset({
        "/api/auth/me",
        "/api/auth/profile",
        "/api/auth/sessions",
        "/api/auth/sessions/revoke-others",
        "/api/auth/refresh",
        "/api/auth/2fa/status",
        "/api/auth/2fa/setup",
        "/api/auth/2fa/confirm",
        "/api/auth/2fa/disable",
        "/api/auth/passkeys",
        "/api/permissions",
        "/api/instances",
    })

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _extract_token(scope: Dict[str, Any]) -> Optional[str]:
        cookie_parts: List[str] = []
        bearer: Optional[str] = None
        for kb, vb in scope.get("headers") or ():
            k = kb.decode("latin-1").lower()
            if k == "cookie":
                cookie_parts.append(vb.decode("latin-1").strip())
            elif k == "authorization":
                aval = vb.decode("latin-1").strip()
                if aval.startswith("Bearer "):
                    bearer = aval.split(" ", 1)[1].strip()
        if cookie_parts:
            c_hdr = "; ".join(cookie_parts)
            cookies = SimpleCookie()
            try:
                cookies.load(c_hdr)
                m = cookies.get(SESSION_COOKIE_NAME)
                if m and m.value.strip():
                    return m.value.strip()
            except Exception:
                pass
            for part in c_hdr.split(";"):
                if "=" in part:
                    n, v = part.split("=", 1)
                    if n.strip() == SESSION_COOKIE_NAME and v.strip():
                        return v.strip()
        return bearer or None

    @staticmethod
    def _required_permission(method: str, path: str) -> Optional[str]:
        if path.startswith("/api/users"):
            return "users.manage"
        if path.startswith("/api/roles"):
            return "roles.manage"
        if path.startswith("/api/system/db/backup"):
            return "system.backup"
        if path.startswith("/api/notifications"):
            return "settings"
        if path.startswith("/api/instances"):
            if method == "POST" and path.endswith(("/start", "/stop", "/restart", "/start-all", "/stop-all")):
                return "power"
            return "instances"
        if path.startswith("/api/files"):
            return "files"
        if path.startswith("/api/backups"):
            return "backups"
        if path.startswith("/api/tasks"):
            return "tasks"
        if path.startswith("/api/mods"):
            return "mods"
        if path.startswith(("/api/settings", "/api/config", "/api/webhooks", "/api/server/properties")):
            return "settings"
        if path.startswith("/api/activity/clear") or (path.startswith("/api/activity") and method != "GET"):
            return "settings"
        if path.startswith(("/api/activity", "/api/diagnostics")):
            return "logs"
        if path.startswith("/api/players"):
            return "players"
        if path.startswith(("/api/server/command", "/api/server/announce")):
            return "console"
        if path.startswith("/api/server/install"):
            return "instances"
        if path.startswith(("/api/server/start", "/api/server/stop", "/api/server/restart", "/api/server/kill", "/api/server/save")):
            return "power"
        if path.startswith(("/api/metrics", "/api/system/monitor", "/api/server/status")):
            return "logs" if method == "GET" else "power"
        return "settings"

    @staticmethod
    async def _send_json_error(send, status_code: int, detail: str) -> None:
        body = json.dumps({"detail": detail}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "/")
        norm = path.rstrip("/") or "/"

        # Bypass público antes de tocar SQLite
        if norm.startswith("/static/") or norm in self.PUBLIC_PATHS or norm in ("/", "/api/server/eula"):
            await self.app(scope, receive, send)
            return

        if not norm.startswith("/api/") and not norm.startswith("/ws/"):
            await self.app(scope, receive, send)
            return

        token = self._extract_token(scope)
        actor = await asyncio.to_thread(rbac_manager.resolve_session_actor, token)
        if actor is None:
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await self._send_json_error(send, 401, "No autorizado. Inicie sesión en el panel.")
            return

        state = scope.setdefault("state", {})
        state["rbac_actor"] = actor

        if actor.get("legacy_full_access") or actor.get("user", {}).get("is_owner"):
            await self.app(scope, receive, send)
            return

        uid = int(actor["user"]["id"])
        iid = get_current_instance_id()

        if scope_type == "websocket":
            allowed = await asyncio.to_thread(rbac_manager.has_permission, uid, "console", iid)
            if not allowed:
                await send({"type": "websocket.close", "code": 4403})
                return
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method") or "GET").upper()
        if norm in self.AUTH_ONLY_API_PATHS and method in ("GET", "PUT", "POST", "DELETE"):
            if norm != "/api/instances" or method == "GET":
                await self.app(scope, receive, send)
                return
        if norm.startswith(("/api/auth/sessions/", "/api/auth/passkeys/")) and not norm.startswith("/api/auth/passkeys/login"):
            await self.app(scope, receive, send)
            return

        req_perm = self._required_permission(method, norm)
        target_iid = iid
        if norm.startswith("/api/instances/"):
            parts = norm.split("/")
            if len(parts) >= 4 and parts[3] and parts[3] not in ("start-all", "stop-all", "suggested-ports"):
                target_iid = sanitize_instance_id(parts[3], default=iid)

        if req_perm == "system.backup":
            allowed = await asyncio.to_thread(rbac_manager.has_permission, uid, "system.backup", "*")
        else:
            allowed = await asyncio.to_thread(rbac_manager.has_permission, uid, req_perm, target_iid)
            if not allowed and req_perm == "logs" and method == "GET":
                allowed = await asyncio.to_thread(rbac_manager.has_instance_access, uid, target_iid)

        if not allowed:
            await self._send_json_error(send, 403, f"Permiso denegado: se requiere '{req_perm}'.")
            return

        await self.app(scope, receive, send)


class _QuietAccessLogFilter(logging.Filter):
    """Oculta access logs repetitivos de polling GET 200/304 en la consola de Docker."""

    _QUIET_GET_PATHS = (
        "/health",
        "/api/server/status",
        "/api/instances",
        "/api/system/monitor",
        "/api/metrics/current",
        "/api/metrics/chart",
        "/api/metrics/history",
        "/api/players/online",
        "/api/activity",
        "/api/auth/status",
        "/static/",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if '"GET ' not in msg:
            return True
        if not ('" 200' in msg or '" 304' in msg):
            return True
        return not any(f'"GET {p}' in msg for p in self._QUIET_GET_PATHS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _QuietAccessLogFilter) for f in access_logger.filters):
        access_logger.addFilter(_QuietAccessLogFilter())

    settings.ensure_persisted_secret_key()
    db.init_schema()
    db.migrate_legacy_json(settings)
    rbac_manager.bootstrap_defaults(settings)
    settings.reload_runtime_config()
    webhook_manager.load_config()

    for inst in db.list_instances():
        try:
            inst_cfg = inst.get("config") or {}
            instance_registry.register(inst["id"], {
                "name": inst["name"],
                "map": inst["map_name"],
                "alt_save_dir": inst["alt_save_dir"],
                "server_port": inst["server_port"],
                "query_port": inst["query_port"],
                "rcon_port": inst["rcon_port"],
                "rest_api_port": inst_cfg.get("rest_api_port", settings.rest_api_port),
                "public_address": inst_cfg.get("public_address", ""),
                "public_query_address": inst_cfg.get("public_query_address", ""),
                "max_players": inst["max_players"],
                "enabled": inst["enabled"],
            })
        except Exception:
            pass

    metrics_manager.start()
    task_scheduler.start_loop()
    player_manager.start_monitor()

    if process_manager._is_pal_process_running():
        if await process_manager.is_server_ready():
            process_manager.status = "RUNNING"
        else:
            process_manager.status = "STARTING"
            asyncio.create_task(process_manager._watch_server_readiness())

    autostart_cfg = settings.runtime_config.get(
        "autostart_server",
        os.getenv("AUTOSTART_SERVER", "false").lower() in ("true", "1", "yes"),
    )
    if autostart_cfg and process_manager.is_installed():
        async def _autostart():
            await asyncio.sleep(2)
            if process_manager.get_status() == "OFFLINE":
                activity_manager.log("Servidor", "Inicio automático activado")
                await webhook_manager.notify_starting()
                await process_manager.start_server()
        asyncio.create_task(_autostart())

    yield

    player_manager.stop_monitor()
    task_scheduler.stop_loop()
    metrics_manager.stop()

    await process_manager.cancel_install()
    if process_manager._is_pal_process_running():
        try:
            await process_manager.stop_server(grace_seconds=15)
        except Exception:
            pass
    await pal_api_client.rcon.disconnect()
    db.close()


app = FastAPI(
    title="Palworld Server Manager",
    description="Panel de Control Web & API REST para Servidores de Palworld en Docker",
    version=get_app_version(),
    lifespan=lifespan,
)

# Orden LIFO: AppTrafficMiddleware queda en la capa más externa
app.add_middleware(RbacMiddleware)
app.add_middleware(InstanceContextMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(AppTrafficMiddleware)

static_dir = BASE_DIR / "web" / "static"
static_dir.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

templates_dir = BASE_DIR / "web" / "templates"
templates_dir.mkdir(parents=True, exist_ok=True)
templates = Jinja2Templates(directory=str(templates_dir))

START_TIME_TOKEN = str(int(time.time()))
templates.env.globals["asset_v"] = START_TIME_TOKEN
templates.env.globals["app_version"] = get_app_version()
templates.env.globals["get_app_version"] = get_app_version

# Routers modulares
app.include_router(account_router.router)
app.include_router(users_router.router)
app.include_router(notifications_router.router)
app.include_router(instances_router.router)
app.include_router(instances_system_router)
app.include_router(activity_router.router)
app.include_router(backups_router.router)
app.include_router(files_router.router)
app.include_router(tasks_router.router)
app.include_router(settings_router.router)


class LoginRequest(BaseModel):
    username: Optional[str] = "admin"
    password: str


class ServerCommandRequest(BaseModel):
    command: str


class AnnounceRequest(BaseModel):
    message: str


class PlayerActionRequest(BaseModel):
    player_id: Optional[str] = None
    player: Optional[str] = None
    reason: Optional[str] = "Acción administrativa"


def _build_server_stats_dict() -> Dict[str, Any]:
    rt = instance_registry.resolve_runtime()
    active_iid = rt.instance_id if rt is not None else ""
    installed = process_manager.is_installed(active_iid or None)
    curr_status = process_manager.get_status(active_iid or None)
    metrics = metrics_manager.get_current_metrics()
    ini = pal_settings_manager.read_settings()

    server_name = (rt.name if rt is not None else None) or ini.get("ServerName") or settings.server_name
    server_desc = ini.get("ServerDescription") or settings.server_description
    game_port = (rt.server_port if rt is not None else None) or ini.get("PublicPort") or settings.server_port
    query_port = (rt.query_port if rt is not None else None) or settings.query_port
    rcon_port = (rt.rcon_port if rt is not None else None) or settings.rcon_port
    rest_api_port = (rt.rest_api_port if rt is not None else None) or settings.rest_api_port
    max_players = (rt.max_players if rt is not None else None) or ini.get("ServerPlayerMaxNum") or settings.max_players
    public_address = rt.public_address if rt is not None else ""
    tz_str = os.getenv("TZ", "America/Guayaquil")

    is_off = curr_status in ("OFFLINE", "INSTALLING", "ERROR")
    pid = None if is_off else process_manager.get_server_pid()
    started_at_str = "--"
    if process_manager.started_at and not is_off:
        started_at_str = time.strftime("%d/%m/%Y %H:%M:%S", time.localtime(process_manager.started_at))

    cp_raw = str(ini.get("CrossplayPlatforms", "(Steam,Xbox,PS5)")).lower()
    crossplay_on = any(k in cp_raw for k in ("xbox", "ps5", "true", "activado", "habilitado"))

    return {
        "instance_id": active_iid,
        "status": curr_status,
        "is_installed": installed,
        "install_error": process_manager._last_install_error if curr_status == "ERROR" else None,
        "pid": pid,
        "started_at": None if is_off else process_manager.started_at,
        "started_at_str": started_at_str,
        "uptime_formatted": "--" if is_off else metrics.get("uptime_formatted", "--"),
        "timezone": tz_str,
        "cpu_percent": 0.0 if is_off else metrics.get("cpu_percent", 0.0),
        "memory_mb": 0 if is_off else metrics.get("memory_mb", 0),
        "current_ram_mb": 0 if is_off else metrics.get("memory_mb", 0),
        "current_mem_mb": 0 if is_off else metrics.get("memory_mb", 0),
        "assigned_memory_mb": metrics.get("assigned_memory_mb", 8192),
        "assigned_ram_mb": metrics.get("assigned_memory_mb", 8192),
        "memory_percent": 0.0 if is_off else metrics.get("ram_percent", 0.0),
        "ram_percent": 0.0 if is_off else metrics.get("ram_percent", 0.0),
        "disk_used_mb": metrics.get("disk_used_mb", 0),
        "disk_limit_mb": metrics.get("disk_limit_mb", 102400),
        "disk_percent": metrics.get("disk_percent", 0.0),
        "online_players": 0 if is_off else metrics.get("online_players", 0),
        "max_players": max_players,
        "server_name": server_name,
        "server_port": game_port,
        "query_port": query_port,
        "rcon_port": rcon_port,
        "rest_api_port": rest_api_port,
        "public_address": public_address,
        "motd": server_desc,
        "server_fps": 0.0 if is_off else metrics.get("server_fps", 0.0),
        "server_type": "palworld",
        "server_version": "SteamCMD",
        "crossplay_platforms": "Habilitado" if crossplay_on else "Desactivado",
        "crossplay_enabled": crossplay_on,
        "app_version": get_app_version(),
    }


def _authenticate_credentials(username: str, password: str) -> Optional[Dict[str, Any]]:
    if rbac_manager.has_users():
        return rbac_manager.authenticate_user(username, password)
    if verify_admin_credentials(username, password):
        return {"id": 0, "username": username.strip(), "role_id": "owner", "is_owner": True, "token_version": 1, "legacy": True}
    return None


def _finish_login_response(request: Request, response: Response, user: Dict[str, Any]) -> str:
    if user.get("legacy"):
        token = create_session_token(user["username"])
    else:
        token = create_session_token(
            username=user["username"],
            user_id=int(user["id"]),
            role=str(user["role_id"]),
            token_version=int(user.get("token_version", 1)),
        )
        db.record_user_session(
            int(user["id"]),
            token,
            method="password",
            ip_address=get_trusted_client_ip(request),
            user_agent=request.headers.get("user-agent", ""),
        )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_DURATION_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
    )
    return token


# --- Endpoints Públicos ---
@app.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    ico_path = static_dir / "img" / "favicon.ico"
    if ico_path.is_file():
        return FileResponse(str(ico_path), media_type="image/x-icon")
    return FileResponse(str(static_dir / "img" / "icon-192.png"), media_type="image/png")


@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "server_status": process_manager.get_status(),
        "is_installed": process_manager.is_installed(),
        "version": get_app_version(),
    }


@app.get("/api/version")
async def api_version():
    return {"app": "Palworld Server Manager", "version": get_app_version()}


@app.get("/", response_class=HTMLResponse)
async def index_view(request: Request):
    if not is_authenticated(request):
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    stats_obj = await asyncio.to_thread(_build_server_stats_dict)
    cfg_obj = {k: v for k, v in settings.runtime_config.items() if k not in ("secret_key", "server_password", "admin_server_password", "discord_webhook_url")}
    actor = await asyncio.to_thread(rbac_manager.resolve_request_actor, request)
    registered_ids = instance_registry.list_ids()
    current_iid = get_current_instance_id()
    active_iid = current_iid if current_iid in registered_ids else (registered_ids[0] if registered_ids else "")
    ctx_obj = {
        "active_instance": active_iid,
        "app_version": get_app_version(),
        "user": actor.get("user") if actor else None,
        "permissions": (
            [WILDCARD_PERMISSION]
            if (actor and (actor.get("legacy_full_access") or actor.get("user", {}).get("is_owner")))
            else sorted(rbac_manager.get_effective_permissions(int(actor["user"]["id"]), instance_id=active_iid or "main")) if actor else []
        ),
    }

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "active_instance": active_iid,
            "is_installed": stats_obj["is_installed"],
            "server_status": stats_obj["status"],
            "status": stats_obj["status"],
            "stats": stats_obj,
            "cfg": cfg_obj,
            "stats_json": _safe_json_for_html(stats_obj),
            "cfg_json": _safe_json_for_html(cfg_obj),
            "pw_ctx_json": _safe_json_for_html(ctx_obj),
            "server_name": stats_obj["server_name"],
            "server_port": stats_obj["server_port"],
            "query_port": stats_obj["query_port"],
            "motd": stats_obj["motd"],
            "timezone": stats_obj["timezone"],
            "asset_v": START_TIME_TOKEN,
            "app_version": get_app_version(),
        },
    )


@app.get("/login", response_class=HTMLResponse)
async def login_view(request: Request):
    if is_authenticated(request):
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": None, "asset_v": START_TIME_TOKEN, "app_version": get_app_version()},
    )


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    client_ip = get_trusted_client_ip(request)
    allowed, remaining = check_login_rate_limit(client_ip)
    if not allowed:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": f"Demasiados intentos fallidos. Espere {remaining} segundos.", "asset_v": START_TIME_TOKEN, "app_version": get_app_version()},
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    user = await asyncio.to_thread(_authenticate_credentials, username, password)
    if user:
        if not user.get("legacy"):
            mfa = db.get_user_mfa_state(int(user["id"]))
            if mfa.get("totp_enabled"):
                return templates.TemplateResponse(
                    request=request,
                    name="login.html",
                    context={"error": "Esta cuenta requiere verificación 2FA. Inicie sesión desde el formulario principal.", "asset_v": START_TIME_TOKEN, "app_version": get_app_version()},
                    status_code=status.HTTP_403_FORBIDDEN,
                )
        reset_failed_login(client_ip)
        res = RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
        _finish_login_response(request, res, user)
        activity_manager.log("Seguridad", f"Inicio de sesión exitoso ({user['username']}) desde {client_ip}")
        return res

    record_failed_login(client_ip)
    activity_manager.log("Seguridad", f"Intento fallido de login desde {client_ip}")
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": "Credenciales incorrectas.", "asset_v": START_TIME_TOKEN, "app_version": get_app_version()},
        status_code=status.HTTP_401_UNAUTHORIZED,
    )


@app.get("/logout")
async def logout(request: Request):
    tok = _extract_request_token(request)
    if tok:
        revoke_session_token(tok)
    res = RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
    res.delete_cookie(SESSION_COOKIE_NAME)
    return res


@app.get("/api/auth/status")
async def api_auth_status(request: Request):
    return {
        "authenticated": is_authenticated(request),
        "auth_required": True,
        "session_timeout_minutes": SESSION_TIMEOUT_MINUTES,
    }


@app.post("/api/auth/refresh", dependencies=[Depends(require_auth)])
async def api_auth_refresh(request: Request, response: Response):
    actor = rbac_manager.resolve_request_actor(request)
    if not actor:
        raise HTTPException(status_code=401, detail="Sesión expirada.")
    user = actor.get("user") or {}
    if actor.get("legacy_full_access") or int(user.get("id", 0)) <= 0:
        token = create_session_token(str(user.get("username") or "admin"))
    else:
        token = create_session_token(
            username=user["username"],
            user_id=int(user["id"]),
            role=str(user["role_id"]),
            token_version=int(user.get("token_version", 1)),
        )
        old_token = _extract_request_token(request)
        payload = actor.get("payload") or {}
        issued_at = float(payload.get("iat") or payload.get("issued_at") or 0)
        if old_token and issued_at > 0 and (time.time() - issued_at) < 12 * 3600:
            token = old_token
        else:
            if old_token and old_token != token:
                revoke_session_token(old_token)
            db.record_user_session(
                int(user["id"]),
                token,
                method="refresh",
                ip_address=get_trusted_client_ip(request),
                user_agent=request.headers.get("user-agent", ""),
            )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_DURATION_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
    )
    return {"status": "success", "success": True}


@app.post("/api/auth/logout")
async def api_auth_logout(request: Request, response: Response):
    tok = _extract_request_token(request)
    if tok:
        revoke_session_token(tok)
    response.delete_cookie(SESSION_COOKIE_NAME)
    return {"status": "success", "success": True}


@app.post("/api/auth/login")
async def api_auth_login(req: LoginRequest, request: Request, response: Response):
    client_ip = get_trusted_client_ip(request)
    allowed, remaining = check_login_rate_limit(client_ip)
    if not allowed:
        return JSONResponse(status_code=429, content={"status": "error", "message": f"IP bloqueada ({remaining}s)."})

    user = await asyncio.to_thread(_authenticate_credentials, (req.username or "admin").strip(), req.password)
    if not user:
        record_failed_login(client_ip)
        uname_log = (req.username or "admin").strip().lower()
        reason = "legacy_mismatch"
        if rbac_manager.has_users():
            existing_u = db.get_user_by_username(uname_log)
            if existing_u is None:
                reason = "user_not_found"
            elif not existing_u.get("is_active"):
                reason = "user_inactive"
            else:
                reason = "password_mismatch"
        logging.getLogger("palworldmanager.auth").warning(
            "[Auth] Login fallido vía API: user=%r ip=%s",
            uname_log,
            client_ip,
        )
        activity_manager.log("Seguridad", f"Intento fallido de login vía API desde {client_ip}")
        return JSONResponse(status_code=401, content={"status": "error", "message": "Credenciales incorrectas."})

    if not user.get("legacy"):
        mfa = db.get_user_mfa_state(int(user["id"]))
        if mfa.get("totp_enabled"):
            return {"status": "mfa_required", "mfa_required": True, "mfa_token": create_mfa_challenge_token(user)}

    reset_failed_login(client_ip)
    _finish_login_response(request, response, user)
    activity_manager.log("Seguridad", f"Inicio de sesión exitoso vía API ({user['username']}) desde {client_ip}")
    return {"status": "success", "success": True, "message": "Acceso concedido."}


# --- WebSockets ---
async def _handle_websocket_connection(websocket: WebSocket):
    iid = get_current_instance_id()
    rt = instance_registry.resolve_runtime(iid)
    if instance_registry.list_ids() and rt is None:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    ws_set = rt.connected_websockets if rt is not None else process_manager.connected_websockets
    log_buf = rt.log_buffer if rt is not None else process_manager.log_buffer
    ws_set.add(websocket)
    try:
        await websocket.send_text(json.dumps({
            "type": "init",
            "status": process_manager.get_status(iid),
            "is_installed": process_manager.is_installed(iid),
            "history": list(log_buf),
        }))
        while True:
            raw_data = await websocket.receive_text()
            if not raw_data:
                continue
            cmd_text = raw_data.strip()
            try:
                parsed = json.loads(raw_data)
                if isinstance(parsed, dict) and "command" in parsed:
                    cmd_text = str(parsed["command"]).strip()
            except Exception:
                pass
            if not cmd_text:
                continue
            activity_manager.log("Consola", f"Comando ejecutado: {cmd_text}")
            resp = await pal_api_client.execute_raw_command(cmd_text)
            if resp:
                await websocket.send_text(json.dumps({"type": "log", "data": f"[RCON Response] {resp}"}))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        ws_set.discard(websocket)


@app.websocket("/ws/console")
async def websocket_console(websocket: WebSocket):
    await _handle_websocket_connection(websocket)


@app.websocket("/ws/logs")
async def websocket_logs(websocket: WebSocket):
    await _handle_websocket_connection(websocket)


# --- Control del Servidor ---
@app.get("/api/server/status", dependencies=[Depends(require_auth)])
async def api_server_status():
    return await asyncio.to_thread(_build_server_stats_dict)


@app.post("/api/server/start", dependencies=[Depends(require_auth)])
async def api_server_start():
    activity_manager.log("Servidor", "Iniciando servidor de Palworld...")
    await webhook_manager.notify_starting()
    return await process_manager.start_server()


@app.post("/api/server/stop", dependencies=[Depends(require_auth)])
async def api_server_stop():
    activity_manager.log("Servidor", "Deteniendo servidor de Palworld...")
    return await process_manager.stop_server()


@app.post("/api/server/restart", dependencies=[Depends(require_auth)])
async def api_server_restart():
    activity_manager.log("Servidor", "Reiniciando servidor de Palworld...")
    return await process_manager.restart_server()


@app.post("/api/server/kill", dependencies=[Depends(require_auth)])
async def api_server_kill():
    activity_manager.log("Servidor", "Forzando apagado inmediato (Kill)...")
    return await process_manager.stop_server(grace_seconds=0)


@app.post("/api/server/install", dependencies=[Depends(require_auth)])
async def api_server_install(payload: Optional[Dict[str, Any]] = None):
    validate = bool(payload.get("validate", True)) if payload else True
    activity_manager.log("Servidor", f"Instalando/Actualizando Palworld con SteamCMD (validate={validate})...")
    return await process_manager.install_server(validate=validate)


@app.get("/api/server/eula")
async def api_server_eula_get():
    return {"accepted": True}


@app.post("/api/server/eula")
async def api_server_eula_post():
    return {"accepted": True}


@app.post("/api/server/command", dependencies=[Depends(require_auth)])
async def api_server_command(req: ServerCommandRequest):
    if not req.command.strip():
        return {"success": False, "error": "Comando vacío."}
    activity_manager.log("Consola", f"Comando ejecutado: {req.command}")
    return {"success": True, "response": await pal_api_client.execute_raw_command(req.command.strip())}


@app.post("/api/server/announce", dependencies=[Depends(require_auth)])
async def api_server_announce(req: AnnounceRequest):
    ok = await pal_api_client.announce(req.message)
    activity_manager.log("Consola", f"Anuncio emitido: {req.message}")
    return {"success": ok}


@app.post("/api/server/save", dependencies=[Depends(require_auth)])
async def api_server_save():
    ok = await pal_api_client.save_world()
    activity_manager.log("Servidor", "Guardado del mundo ejecutado")
    return {"success": ok}


# --- Métricas ---
@app.get("/api/metrics/current", dependencies=[Depends(require_auth)])
async def api_metrics_current():
    return await metrics_manager.get_current_metrics_async()


@app.get("/api/metrics/chart", dependencies=[Depends(require_auth)])
async def api_metrics_chart():
    return metrics_manager.get_chart_data()


@app.get("/api/metrics/history", dependencies=[Depends(require_auth)])
async def api_metrics_history():
    return metrics_manager.get_history_data()


@app.post("/api/metrics/reset", dependencies=[Depends(require_auth)])
async def api_metrics_reset():
    metrics_manager.reset_history()
    activity_manager.log("Métricas", "Historial de métricas reiniciado")
    return {"success": True}


# --- Jugadores ---
@app.get("/api/players/online", dependencies=[Depends(require_auth)])
async def api_players_online():
    players = await player_manager.get_online_players()
    return {"count": len(players), "max": settings.max_players, "players": players}


@app.get("/api/players/history", dependencies=[Depends(require_auth)])
async def api_players_history():
    return {"players": player_manager.get_player_history()}


@app.get("/api/players/list", dependencies=[Depends(require_auth)])
async def api_players_list():
    return await player_manager.list_players()


@app.post("/api/players/kick", dependencies=[Depends(require_auth)])
async def api_players_kick(req: PlayerActionRequest):
    target = (req.player or req.player_id or "").strip()
    if not target:
        return {"success": False, "message": "Identificador de jugador requerido."}
    ok = await player_manager.kick_player(target, req.reason or "Expulsado por el administrador")
    activity_manager.log("Jugadores", f"Jugador {target} expulsado: {req.reason}")
    return {"success": ok, "message": f"Jugador {target} expulsado." if ok else "Error al expulsar."}


@app.post("/api/players/ban", dependencies=[Depends(require_auth)])
async def api_players_ban(req: PlayerActionRequest):
    target = (req.player or req.player_id or "").strip()
    if not target:
        return {"success": False, "message": "Identificador de jugador requerido."}
    ok = await player_manager.ban_player(target, req.reason or "Baneado por el administrador")
    activity_manager.log("Jugadores", f"Jugador {target} baneado: {req.reason}")
    return {"success": ok, "message": f"Jugador {target} baneado." if ok else "Error al banear."}


@app.post("/api/players/unban", dependencies=[Depends(require_auth)])
@app.post("/api/players/pardon", dependencies=[Depends(require_auth)])
async def api_players_unban(req: PlayerActionRequest):
    target = (req.player or req.player_id or "").strip()
    if not target:
        return {"success": False, "message": "Identificador de jugador requerido."}
    ok = await player_manager.unban_player(target)
    activity_manager.log("Jugadores", f"Jugador {target} desbaneado")
    return {"success": ok, "message": f"Jugador {target} desbaneado." if ok else "Error al desbanear."}


@app.post("/api/players/kick-all", dependencies=[Depends(require_auth)])
async def api_players_kick_all(payload: Optional[Dict[str, Any]] = None):
    reason = str(payload.get("reason", "Mantenimiento del servidor")) if payload else "Mantenimiento del servidor"
    online = await player_manager.get_online_players()
    count = 0
    for p in online:
        pid = p.get("player_id") or p.get("steam_id") or p.get("name")
        if pid and await player_manager.kick_player(str(pid), reason):
            count += 1
    activity_manager.log("Jugadores", f"Expulsión masiva: {count} jugadores expulsados")
    return {"success": True, "message": f"Se expulsó a {count} jugador(es)."}


# --- Webhooks ---
@app.get("/api/webhooks/config", dependencies=[Depends(require_auth)])
@app.get("/api/webhooks/settings", dependencies=[Depends(require_auth)])
async def api_webhooks_get_config():
    webhook_manager.load_config()
    return webhook_manager.get_public_config()


@app.post("/api/webhooks/config", dependencies=[Depends(require_auth)])
@app.post("/api/webhooks/settings", dependencies=[Depends(require_auth)])
async def api_webhooks_save_config(payload: Dict[str, Any]):
    try:
        webhook_manager.save_config(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("Webhooks", "Configuración de webhooks actualizada")
    return {"status": "saved", "success": True, "config": webhook_manager.get_public_config()}


@app.post("/api/webhooks/test/{channel}", dependencies=[Depends(require_auth)])
async def api_webhooks_test_channel(channel: str):
    res = await webhook_manager.test_channel(channel.lower())
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Error al probar webhook"))
    return res


@app.post("/api/webhooks/test", dependencies=[Depends(require_auth)])
async def api_webhooks_test():
    return {"success": await webhook_manager.notify_test()}


# --- Diagnóstico ---
@app.get("/api/diagnostics/latest", dependencies=[Depends(require_auth)])
@app.get("/api/diagnostics/analyze", dependencies=[Depends(require_auth)])
async def api_diagnostics_latest():
    return await asyncio.to_thread(diagnostic_manager.analyze_latest)


@app.get("/api/diagnostics/system", dependencies=[Depends(require_auth)])
async def api_diagnostics_system():
    vm = psutil.virtual_memory()
    curr_metrics = await metrics_manager.get_current_metrics_async()
    iid = get_current_instance_id()
    rt = instance_registry.resolve_runtime(iid)
    log_buf = rt.log_buffer if rt is not None else process_manager.log_buffer
    recent_logs = [diagnostic_manager._redact_sensitive(str(line)) for line in list(log_buf)[-20:]]
    return {
        "status": process_manager.get_status(iid),
        "is_installed": process_manager.is_installed(iid),
        "server_pid": process_manager.get_server_pid(iid),
        "os": platform.system(),
        "os_release": platform.release(),
        "python_version": platform.python_version(),
        "cpu_count": psutil.cpu_count(logical=True),
        "cpu_percent": curr_metrics.get("cpu_percent", 0.0),
        "ram_total_gb": curr_metrics.get("ram_total_gb", round(vm.total / (1024**3), 2)),
        "ram_used_gb": curr_metrics.get("ram_used_gb", round(vm.used / (1024**3), 2)),
        "ram_percent": curr_metrics.get("ram_percent", vm.percent),
        "disk_total_gb": curr_metrics.get("disk_total_gb", 100.0),
        "disk_used_gb": curr_metrics.get("disk_used_gb", 0.0),
        "disk_percent": curr_metrics.get("disk_percent", 0.0),
        "container_metrics": curr_metrics,
        "network": await asyncio.to_thread(metrics_manager.get_network_stats),
        "ports": {
            "game_udp": settings.server_port,
            "query_udp": settings.query_port,
            "rest_api_tcp": settings.rest_api_port,
            "rcon_tcp": settings.rcon_port,
        },
        "recent_logs": recent_logs,
    }
