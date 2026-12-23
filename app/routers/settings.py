"""Router de configuración de Palworld (PalWorldSettings.ini) y mods .pak/UE4SS."""

from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.config import settings
from app.core.activity_manager import activity_manager
from app.core.fs_utils import atomic_write_text
from app.core.pal_settings_manager import DEFAULT_PALWORLD_SETTINGS, pal_settings_manager
from app.core.rbac_manager import rbac_manager
from app.core.security import require_auth

router = APIRouter(tags=["settings"], dependencies=[Depends(require_auth)])

_ADMIN_ONLY_INI_KEYS = frozenset({
    "PublicPort",
    "RCONPort",
    "RESTAPIPort",
    "RCONEnabled",
    "RESTAPIEnabled",
    "ServerPlayerMaxNum",
    "PublicIP",
})

_ADMIN_ONLY_RUNTIME_KEYS = frozenset({
    "server_port",
    "query_port",
    "rcon_port",
    "rest_api_port",
    "max_players",
    "public_address",
    "public_query_address",
    "palworld_data_dir",
    "data_dir",
    "backups_dir",
    "memory_limit",
    "mem_limit_gb",
    "cpu_limit",
    "disk_limit",
    "disk_quota_gb",
    "assigned_memory_mb",
    "disk_limit_mb",
    "secret_key",
    "admin_server_password",
    "server_password",
    "rcon_password",
    "discord_webhook_url",
})

_ALWAYS_BLOCKED_RUNTIME_KEYS = frozenset({"secret_key"})
_MAX_RAW_INI_BYTES = 256 * 1024


def _sanitize_runtime_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in (cfg or {}).items() if k not in _ALWAYS_BLOCKED_RUNTIME_KEYS}


def _is_admin_actor(request: Request) -> bool:
    actor = rbac_manager.resolve_request_actor(request)
    if not actor:
        return False
    if actor.get("legacy_full_access"):
        return True
    user = actor.get("user") or {}
    if user.get("is_owner") or user.get("role_id") == "admin":
        return True
    uid = user.get("id")
    if uid is not None:
        return rbac_manager.has_permission(int(uid), "instances", "*")
    return False


def _values_differ(old_val: Any, new_val: Any) -> bool:
    if old_val == new_val:
        return False
    return str(old_val).strip() != str(new_val).strip()


@router.get("/api/settings")
async def api_get_settings():
    from app.core.instance_registry import instance_registry

    ini_settings = pal_settings_manager.read_settings()
    rt = instance_registry.resolve_runtime()
    return {
        "ini_settings": ini_settings,
        "runtime_config": _sanitize_runtime_config(settings.runtime_config),
        "server_name": (rt.name if rt is not None else None) or ini_settings.get("ServerName") or settings.server_name,
        "server_description": ini_settings.get("ServerDescription") or settings.server_description,
        "server_password": ini_settings.get("ServerPassword", ""),
        "admin_password": ini_settings.get("AdminPassword", "adminpassword"),
        "max_players": (rt.max_players if rt is not None else None) or ini_settings.get("ServerPlayerMaxNum", 32),
        "server_port": (rt.server_port if rt is not None else None) or ini_settings.get("PublicPort", 8211),
        "query_port": (rt.query_port if rt is not None else None) or settings.query_port,
        "rcon_port": (rt.rcon_port if rt is not None else None) or ini_settings.get("RCONPort", 25575),
        "rest_api_port": (rt.rest_api_port if rt is not None else None) or ini_settings.get("RESTAPIPort", 8212),
        "public_address": rt.public_address if rt is not None else "",
        "public_query_address": rt.public_query_address if rt is not None else "",
        "instance_id": rt.instance_id if rt is not None else "",
    }


@router.post("/api/settings")
async def api_save_settings(payload: Dict[str, Any], request: Request):
    ini_updates = dict(payload.get("ini_settings") or {})
    runtime_updates = dict(payload.get("runtime_config") or {})
    for blocked_key in _ALWAYS_BLOCKED_RUNTIME_KEYS:
        runtime_updates.pop(blocked_key, None)

    is_admin = _is_admin_actor(request)
    if not is_admin:
        current_ini = pal_settings_manager.read_settings()
        for restricted_key in _ADMIN_ONLY_INI_KEYS:
            if restricted_key in ini_updates:
                if _values_differ(current_ini.get(restricted_key), ini_updates[restricted_key]):
                    raise HTTPException(
                        status_code=403,
                        detail=f"Permiso denegado: solo un administrador puede modificar '{restricted_key}'.",
                    )
                ini_updates.pop(restricted_key, None)

        for restricted_rt in _ADMIN_ONLY_RUNTIME_KEYS:
            if restricted_rt in payload or restricted_rt in runtime_updates:
                submitted = payload.get(restricted_rt, runtime_updates.get(restricted_rt))
                current_val = settings.runtime_config.get(restricted_rt, getattr(settings, restricted_rt, None))
                if _values_differ(current_val, submitted):
                    raise HTTPException(
                        status_code=403,
                        detail=f"Permiso denegado: solo un administrador puede modificar '{restricted_rt}'.",
                    )
                runtime_updates.pop(restricted_rt, None)

    allowed_top_keys = ("server_name", "server_description", "server_password", "admin_server_password")
    if is_admin:
        allowed_top_keys = allowed_top_keys + ("max_players",)
    for key in allowed_top_keys:
        if key in payload:
            runtime_updates[key] = payload[key]
    if "autostart_server" in payload:
        runtime_updates["autostart_server"] = bool(payload["autostart_server"])
    if "autostart_server" in ini_updates:
        val = ini_updates.pop("autostart_server")
        runtime_updates["autostart_server"] = (val is True or str(val).lower() in ("true", "1", "yes"))

    mapping = {
        "ServerName": "server_name",
        "ServerDescription": "server_description",
        "ServerPassword": "server_password",
        "AdminPassword": "admin_server_password",
    }
    if is_admin:
        mapping["ServerPlayerMaxNum"] = "max_players"
    for ini_key, rt_key in mapping.items():
        if ini_key in ini_updates:
            runtime_updates[rt_key] = ini_updates[ini_key]

    if runtime_updates:
        settings.save_runtime_config(runtime_updates)
    if ini_updates:
        try:
            pal_settings_manager.update_settings(ini_updates)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("Ajustes", "Configuraciones de Palworld actualizadas")
    return {"success": True, "message": "Configuración guardada exitosamente."}


@router.get("/api/settings/raw")
@router.get("/api/server/properties/raw")
async def api_settings_raw_get():
    pal_settings_manager._ensure_paths()
    content = ""
    if pal_settings_manager.settings_file.exists():
        content = pal_settings_manager.settings_file.read_text(encoding="utf-8", errors="replace")
    if not content:
        pairs = [f"{k}={pal_settings_manager.format_value(k, v)}" for k, v in pal_settings_manager.read_settings().items()]
        content = "[/Script/Pal.PalGameWorldSettings]\nOptionSettings=(" + ",".join(pairs) + ")\n"
    return Response(content=content, media_type="text/plain; charset=utf-8")


@router.post("/api/settings/raw")
@router.post("/api/server/properties/raw")
async def api_settings_raw_post(request: Request):
    raw_bytes = await request.body()
    if len(raw_bytes) > _MAX_RAW_INI_BYTES:
        raise HTTPException(status_code=413, detail="Archivo PalWorldSettings.ini demasiado grande (máx. 256 KB).")
    text = raw_bytes.decode("utf-8", errors="replace")
    if not text.strip():
        return {"success": False, "message": "Contenido del archivo INI vacío."}
    if not _is_admin_actor(request):
        current_ini = pal_settings_manager.read_settings()
        current_low = {k.lower(): v for k, v in current_ini.items()}
        submitted_ini = pal_settings_manager.parse_option_settings(text)
        submitted_low = {k.lower(): v for k, v in submitted_ini.items()}
        for restricted_key in _ADMIN_ONLY_INI_KEYS:
            rk_low = restricted_key.lower()
            if rk_low in submitted_low and _values_differ(current_low.get(rk_low), submitted_low[rk_low]):
                raise HTTPException(
                    status_code=403,
                    detail=f"Permiso denegado: solo un administrador puede modificar '{restricted_key}' en PalWorldSettings.ini.",
                )
    pal_settings_manager.config_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(pal_settings_manager.settings_file, text)
    activity_manager.log("Ajustes", "PalWorldSettings.ini actualizado en modo RAW")
    return {"success": True, "message": "Archivo PalWorldSettings.ini guardado exitosamente."}


@router.post("/api/settings/reset")
async def api_settings_reset():
    current = pal_settings_manager.read_settings()
    defaults = dict(DEFAULT_PALWORLD_SETTINGS)
    for k in ("ServerPassword", "AdminPassword", "PublicPort", "RCONPort", "RESTAPIPort", "ServerPlayerMaxNum", "PublicIP", "ServerName"):
        if k in current:
            defaults[k] = current[k]
    pal_settings_manager.write_all_settings(defaults)
    activity_manager.log("Ajustes", "Configuración de Palworld restablecida por defecto")
    return {"success": True, "message": "Valores por defecto restablecidos."}


@router.get("/api/server/properties")
async def api_server_properties_get():
    return {"properties": pal_settings_manager.read_settings()}


@router.get("/api/config")
async def api_config_get():
    return _sanitize_runtime_config(settings.runtime_config)


@router.post("/api/config")
async def api_config_post(payload: Dict[str, Any], request: Request):
    clean_payload = dict(payload or {})
    for blocked_key in _ALWAYS_BLOCKED_RUNTIME_KEYS:
        if blocked_key in clean_payload:
            raise HTTPException(
                status_code=403,
                detail=f"Permiso denegado: '{blocked_key}' no puede modificarse vía API.",
            )
    if not _is_admin_actor(request):
        for restricted_rt in _ADMIN_ONLY_RUNTIME_KEYS:
            if restricted_rt in clean_payload:
                raise HTTPException(
                    status_code=403,
                    detail=f"Permiso denegado: solo un administrador puede modificar '{restricted_rt}'.",
                )
    settings.save_runtime_config(clean_payload)
    activity_manager.log("Ajustes", "Configuración de runtime actualizada")
    return {"success": True, "config": _sanitize_runtime_config(settings.runtime_config)}


@router.get("/api/mods/list")
async def api_mods_list():
    mods_cfg = settings.runtime_config.get("mods", [])
    mods_dir = settings.palworld_data_dir / "Pal" / "Content" / "Paks" / "~mods"
    installed_paks = [f.name for f in mods_dir.glob("*.pak")] if mods_dir.exists() else []
    catalog = [
        {"id": "PalDefender", "name": "PalDefender", "author": "Ultimeit", "desc": "Anti-cheat y protección contra exploits para servidores dedicados."},
        {"id": "PalSchema", "name": "PalSchema (UE4SS)", "author": "Community", "desc": "Framework base para carga de mods Lua y Unreal Engine 4/5."},
        {"id": "MapUnlocker", "name": "Map Unlocker", "author": "Community", "desc": "Desbloquea el mapa y niebla de guerra para todos los jugadores."},
        {"id": "IncreasedBaseLimits", "name": "Increased Base Limits", "author": "Community", "desc": "Aumenta la capacidad de construcción y radio de bases."},
        {"id": "BetterBreeding", "name": "Better Breeding HUD", "author": "Community", "desc": "Muestra estadísticas y genes de Pals en granjas de cría."},
    ]
    return {"active_mods": mods_cfg, "installed_paks": installed_paks, "catalog": catalog}


@router.post("/api/mods/add")
async def api_mods_add(payload: Dict[str, Any]):
    mod_name = str(payload.get("name", "")).strip()
    if not mod_name:
        return {"success": False, "message": "Nombre del mod vacío."}
    mods = list(settings.runtime_config.get("mods", []))
    if mod_name not in mods:
        mods.append(mod_name)
        settings.save_runtime_config({"mods": mods})
        activity_manager.log("Mods", f"Mod añadido: {mod_name}")
    return {"success": True, "mods": mods}


@router.post("/api/mods/remove")
async def api_mods_remove(payload: Dict[str, Any]):
    mod_name = str(payload.get("name", "")).strip()
    mods = list(settings.runtime_config.get("mods", []))
    if mod_name in mods:
        mods.remove(mod_name)
        settings.save_runtime_config({"mods": mods})
        activity_manager.log("Mods", f"Mod removido: {mod_name}")
    return {"success": True, "mods": mods}
