"""Router de instancias Palworld y monitor/respaldo de sistema (sin clústeres ni tributos)."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import psutil
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app.config import settings
from app.core.activity_manager import activity_manager
from app.core.database import db
from app.core.instance_context import reset_current_instance_id, set_current_instance_id
from app.core.instance_registry import generate_save_dir_slug, instance_registry, validate_alt_save_dir
from app.core.metrics_manager import metrics_manager
from app.core.player_manager import player_manager
from app.core.process_manager import process_manager
from app.core.rbac_manager import WILDCARD_PERMISSION, rbac_manager
from app.core.security import require_auth

router = APIRouter(
    prefix="/api/instances",
    tags=["instances"],
    dependencies=[Depends(require_auth)],
)

system_router = APIRouter(
    prefix="/api/system",
    tags=["system"],
    dependencies=[Depends(require_auth)],
)

_SAFE_INSTANCE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


class InstanceCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    id: Optional[str] = Field(default=None, max_length=64)
    map: str = Field(default="Palpagos", max_length=64)
    server_port: Optional[int] = Field(default=None, ge=1, le=65535)
    query_port: Optional[int] = Field(default=None, ge=1, le=65535)
    rcon_port: Optional[int] = Field(default=None, ge=1, le=65535)
    rest_api_port: Optional[int] = Field(default=None, ge=1, le=65535)
    max_players: int = Field(default=32, ge=1, le=500)
    alt_save_dir: Optional[str] = Field(default=None, max_length=64)
    save_dir: Optional[str] = Field(default=None, max_length=64)
    public_address: Optional[str] = Field(default="", max_length=255)
    public_query_address: Optional[str] = Field(default="", max_length=255)


class InstanceUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, max_length=64)
    server_port: Optional[int] = Field(default=None, ge=1, le=65535)
    query_port: Optional[int] = Field(default=None, ge=1, le=65535)
    rcon_port: Optional[int] = Field(default=None, ge=1, le=65535)
    rest_api_port: Optional[int] = Field(default=None, ge=1, le=65535)
    max_players: Optional[int] = Field(default=None, ge=1, le=500)
    public_address: Optional[str] = Field(default=None, max_length=255)
    public_query_address: Optional[str] = Field(default=None, max_length=255)
    cpu_limit: Optional[float] = Field(default=None, ge=0, le=256)
    mem_limit_gb: Optional[float] = Field(default=None, ge=0, le=1024)
    disk_quota_gb: Optional[float] = Field(default=None, ge=0, le=100000)
    enabled: Optional[bool] = None


_RFC1123_HOST_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


def _sanitize_public_address(raw: Optional[str]) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if "://" in val or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in val):
        raise HTTPException(
            status_code=400,
            detail="Dirección pública (Playit.gg / Dominio) inválida: use solo host o host:puerto sin espacios ni esquemas.",
        )
    if "/" in val or "?" in val or "#" in val or "@" in val:
        raise HTTPException(
            status_code=400,
            detail="Dirección pública (Playit.gg / Dominio) inválida: caracteres no permitidos.",
        )
    host_part = val
    port_part: Optional[str] = None
    if val.startswith("["):
        end_idx = val.find("]")
        if end_idx == -1:
            raise HTTPException(status_code=400, detail="Dirección IPv6 inválida.")
        host_part = val[1:end_idx]
        rest = val[end_idx + 1:]
        if rest:
            if not rest.startswith(":"):
                raise HTTPException(status_code=400, detail="Formato de host:puerto inválido.")
            port_part = rest[1:]
    elif ":" in val:
        if val.count(":") == 1:
            host_part, port_part = val.split(":", 1)
        else:
            # Bare IPv6 literal
            try:
                ipaddress.ip_address(val)
            except ValueError:
                raise HTTPException(status_code=400, detail="Dirección pública inválida.")
            return val

    if port_part is not None:
        if not port_part.isdigit():
            raise HTTPException(status_code=400, detail="Puerto público inválido.")
        pnum = int(port_part)
        if not (1 <= pnum <= 65535):
            raise HTTPException(status_code=400, detail="El puerto público debe estar entre 1 y 65535.")

    is_ip = False
    try:
        ipaddress.ip_address(host_part)
        is_ip = True
    except ValueError:
        pass
    if not is_ip and not _RFC1123_HOST_RE.fullmatch(host_part):
        raise HTTPException(
            status_code=400,
            detail="Dirección pública (Playit.gg / Dominio) inválida: host no cumple formato de dominio o IP.",
        )
    return val


def _suggest_next_ports(reserved: Optional[set[int]] = None) -> Dict[str, int]:
    """Sugiere puertos por defecto (8211/27015/25575/8212) si no hay instancias, o los siguientes libres sin colisiones."""
    runtimes = instance_registry.list_runtimes()
    used = set(reserved or ())
    for it in runtimes:
        for k in ("server_port", "query_port", "rcon_port", "rest_api_port"):
            if it.get(k):
                used.add(int(it[k]))

    if not used:
        return {
            "server_port": 8211,
            "query_port": 27015,
            "rcon_port": 25575,
            "rest_api_port": 8212,
        }

    def _next_free(start: int, step: int) -> int:
        p = start
        while p in used and p < 65530:
            p += step
        used.add(p)
        return p

    return {
        "server_port": _next_free(8211, 2),
        "query_port": _next_free(27015, 1),
        "rcon_port": _next_free(25575, 1),
        "rest_api_port": _next_free(8212, 2),
    }


def _slug_id(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip().lower()).strip("_-")
    return (slug[:48] or "palworld_inst")


@router.get("")
async def api_list_instances(request: Request):
    actor = rbac_manager.resolve_request_actor(request)
    accessible = None
    if actor and not actor.get("legacy_full_access") and not actor.get("user", {}).get("is_owner"):
        accessible = set(rbac_manager.get_accessible_instances(int(actor["user"]["id"])))

    items = instance_registry.list_runtimes()
    if accessible is not None and WILDCARD_PERMISSION not in accessible:
        items = [it for it in items if it.get("id") in accessible]
    rt_cfg = settings.runtime_config if isinstance(settings.runtime_config, dict) else {}
    cur_cpu = rt_cfg.get("cpu_limit") or settings.cpu_limit
    cur_mem_gb = rt_cfg.get("mem_limit_gb") or (
        round(settings.mem_limit_bytes / (1024 ** 3), 2) if settings.mem_limit_bytes else None
    )
    cur_disk_gb = rt_cfg.get("disk_quota_gb") or (settings.disk_quota_gb if settings.disk_quota_gb > 0 else None)

    for it in items:
        st = process_manager.get_status(it["id"])
        it["status"] = st
        it["is_installed"] = process_manager.is_installed(it["id"])
        it["cpu_limit"] = cur_cpu
        it["mem_limit_gb"] = cur_mem_gb
        it["disk_quota_gb"] = cur_disk_gb
        if st == "RUNNING":
            metrics = metrics_manager.get_current_metrics()
            it["players_online"] = len(player_manager._current_online)
            it["ram_gb"] = round((metrics.get("memory_mb", 0) or 0) / 1024.0, 2)
        else:
            it["players_online"] = 0
            it["ram_gb"] = 0.0
    return {"instances": items, "count": len(items), "suggested_ports": _suggest_next_ports()}


@router.post("/start-all")
async def api_start_all_instances(request: Request):
    actor = rbac_manager.resolve_request_actor(request)
    is_priv = bool(actor and (actor.get("legacy_full_access") or actor.get("user", {}).get("is_owner")))
    uid = int(actor["user"]["id"]) if (actor and actor.get("user", {}).get("id") is not None) else -1
    items = [
        it for it in instance_registry.list_runtimes()
        if is_priv or (uid > 0 and rbac_manager.has_permission(uid, "power", it["id"]))
    ]
    results = []
    for it in items:
        iid = it["id"]
        if process_manager.get_status(iid) in ("RUNNING", "STARTING", "INSTALLING"):
            results.append({"id": iid, "status": "already_running"})
            continue
        tok = set_current_instance_id(iid)
        try:
            res = await process_manager.start_server(instance_id=iid)
            results.append({"id": iid, "result": res})
        finally:
            reset_current_instance_id(tok)
    activity_manager.log("Instancias", f"Inicio masivo solicitado ({len(items)} instancias).")
    return {"success": True, "results": results}


@router.post("/stop-all")
async def api_stop_all_instances(request: Request):
    actor = rbac_manager.resolve_request_actor(request)
    is_priv = bool(actor and (actor.get("legacy_full_access") or actor.get("user", {}).get("is_owner")))
    uid = int(actor["user"]["id"]) if (actor and actor.get("user", {}).get("id") is not None) else -1
    items = [
        it for it in instance_registry.list_runtimes()
        if is_priv or (uid > 0 and rbac_manager.has_permission(uid, "power", it["id"]))
    ]
    results = []
    for it in items:
        iid = it["id"]
        if process_manager.get_status(iid) == "OFFLINE":
            results.append({"id": iid, "status": "already_offline"})
            continue
        tok = set_current_instance_id(iid)
        try:
            res = await process_manager.stop_server()
            results.append({"id": iid, "result": res})
        finally:
            reset_current_instance_id(tok)
    activity_manager.log("Instancias", f"Detención masiva solicitada ({len(items)} instancias).")
    return {"success": True, "results": results}


@router.post("/{instance_id}/start")
async def api_start_instance(instance_id: str):
    if not instance_registry.has(instance_id):
        raise HTTPException(status_code=404, detail="Instancia no encontrada.")
    tok = set_current_instance_id(instance_id)
    try:
        res = await process_manager.start_server(instance_id=instance_id)
    finally:
        reset_current_instance_id(tok)
    activity_manager.log("Instancias", f"Iniciando instancia '{instance_id}'.")
    return res


@router.post("/{instance_id}/stop")
async def api_stop_instance(instance_id: str):
    if not instance_registry.has(instance_id):
        raise HTTPException(status_code=404, detail="Instancia no encontrada.")
    tok = set_current_instance_id(instance_id)
    try:
        res = await process_manager.stop_server()
    finally:
        reset_current_instance_id(tok)
    activity_manager.log("Instancias", f"Deteniendo instancia '{instance_id}'.")
    return res


@router.post("/{instance_id}/restart")
async def api_restart_instance(instance_id: str):
    if not instance_registry.has(instance_id):
        raise HTTPException(status_code=404, detail="Instancia no encontrada.")
    tok = set_current_instance_id(instance_id)
    try:
        res = await process_manager.restart_server()
    finally:
        reset_current_instance_id(tok)
    activity_manager.log("Instancias", f"Reiniciando instancia '{instance_id}'.")
    return res


@router.post("", status_code=status.HTTP_201_CREATED)
async def api_create_instance(req: InstanceCreateRequest):
    iid = (req.id or _slug_id(req.name)).strip()
    if not _SAFE_INSTANCE_ID_RE.fullmatch(iid):
        raise HTTPException(status_code=400, detail="ID de instancia inválido.")
    if instance_registry.has(iid):
        raise HTTPException(status_code=409, detail=f"Ya existe una instancia con ID '{iid}'.")

    # Autoasignación de puertos internos libres evitando colisiones
    explicit_ports = {
        int(p)
        for p in (req.server_port, req.query_port, req.rcon_port, req.rest_api_port)
        if p is not None
    }
    suggested = _suggest_next_ports(reserved=explicit_ports)
    server_port = req.server_port if req.server_port is not None else suggested["server_port"]
    query_port = req.query_port if req.query_port is not None else suggested["query_port"]
    rcon_port = req.rcon_port if req.rcon_port is not None else suggested["rcon_port"]
    rest_api_port = req.rest_api_port if req.rest_api_port is not None else suggested["rest_api_port"]

    # Carpeta de guardado automática (slug seguro para Linux) si no se especifica
    raw_save_dir = (req.alt_save_dir or req.save_dir or "").strip()
    if raw_save_dir:
        try:
            alt_save = validate_alt_save_dir(raw_save_dir)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        existing_dirs = {str(it.get("alt_save_dir") or "") for it in instance_registry.list_runtimes()}
        alt_save = generate_save_dir_slug(req.name, existing_dirs=existing_dirs)

    public_addr = _sanitize_public_address(req.public_address)
    public_query_addr = _sanitize_public_address(req.public_query_address)
    rt = instance_registry.register(
        iid,
        {
            "name": req.name.strip(),
            "map": req.map.strip(),
            "alt_save_dir": alt_save,
            "server_port": server_port,
            "query_port": query_port,
            "rcon_port": rcon_port,
            "rest_api_port": rest_api_port,
            "max_players": req.max_players,
            "public_address": public_addr,
            "public_query_address": public_query_addr,
            "enabled": True,
        },
    )
    await asyncio.to_thread(
        db.upsert_instance,
        iid,
        req.name.strip(),
        req.map.strip(),
        alt_save,
        server_port,
        query_port,
        rcon_port,
        req.max_players,
        True,
        {
            "rest_api_port": rest_api_port,
            "public_address": public_addr,
            "public_query_address": public_query_addr,
        },
    )
    activity_manager.log("Instancias", f"Instancia creada: {req.name} ({iid})")
    return {"success": True, "instance": rt.to_snapshot()}


@router.put("/{instance_id}")
async def api_update_instance(instance_id: str, req: InstanceUpdateRequest):
    rt = instance_registry.resolve_runtime(instance_id)
    if rt is None:
        raise HTTPException(status_code=404, detail="Instancia no encontrada.")
    updates = req.model_dump(exclude_unset=True)
    resource_updates: Dict[str, Any] = {}
    for rkey in ("cpu_limit", "mem_limit_gb", "disk_quota_gb"):
        if rkey in updates:
            val = updates.pop(rkey)
            resource_updates[rkey] = float(val) if (val is not None and float(val) > 0) else None
    if resource_updates:
        settings.save_runtime_config(resource_updates)

    if "public_address" in updates:
        updates["public_address"] = _sanitize_public_address(updates["public_address"])
    if "public_query_address" in updates:
        updates["public_query_address"] = _sanitize_public_address(updates["public_query_address"])
    rt.update_config(updates)
    await asyncio.to_thread(
        db.upsert_instance,
        rt.instance_id,
        rt.name,
        rt.map_name,
        rt.alt_save_dir,
        rt.server_port,
        rt.query_port,
        rt.rcon_port,
        rt.max_players,
        rt.enabled,
        {
            "rest_api_port": rt.rest_api_port,
            "public_address": rt.public_address,
            "public_query_address": rt.public_query_address,
        },
    )
    activity_manager.log("Instancias", f"Instancia actualizada: {rt.instance_id}")
    return {"success": True, "instance": rt.to_snapshot()}


@router.delete("/{instance_id}")
async def api_delete_instance(instance_id: str, request: Request, response: Response):
    if not instance_registry.has(instance_id):
        raise HTTPException(status_code=404, detail="Instancia no encontrada.")
    cur_status = process_manager.get_status(instance_id)
    if cur_status in ("INSTALLING", "STOPPING"):
        raise HTTPException(
            status_code=409,
            detail=f"No se puede eliminar la instancia mientras está en estado '{cur_status}'.",
        )
    if cur_status in ("RUNNING", "STARTING"):
        tok = set_current_instance_id(instance_id)
        try:
            await process_manager.stop_server(grace_seconds=10)
        except Exception as exc:
            logging.getLogger("palworldmanager.instances").warning("Error deteniendo '%s' antes de eliminar: %s", instance_id, exc)
        finally:
            reset_current_instance_id(tok)
        if process_manager.get_status(instance_id) != "OFFLINE":
            raise HTTPException(
                status_code=409,
                detail="No se pudo detener la instancia antes de eliminarla. Inténtelo de nuevo.",
            )
    instance_registry.unregister(instance_id)
    await asyncio.to_thread(db.delete_instance, instance_id)
    try:
        def _cleanup_members() -> None:
            with db._connection(write=True) as conn:
                conn.execute("DELETE FROM instance_members WHERE instance_id = ?", (instance_id,))
        await asyncio.to_thread(_cleanup_members)
    except Exception:
        pass
    if request.cookies.get("pw_instance") == instance_id:
        response.delete_cookie("pw_instance")
    activity_manager.log("Instancias", f"Instancia eliminada: {instance_id}")
    return {"success": True, "deleted": instance_id}


@system_router.get("/monitor")
async def api_system_monitor(request: Request):
    metrics = await metrics_manager.get_current_metrics_async()
    net = await asyncio.to_thread(metrics_manager.get_network_stats)
    players_online = len(player_manager._current_online)
    actor = rbac_manager.resolve_request_actor(request)
    is_priv = bool(actor and (actor.get("legacy_full_access") or actor.get("user", {}).get("is_owner")))
    uid = int(actor["user"]["id"]) if (actor and actor.get("user", {}).get("id") is not None) else -1
    all_instances = instance_registry.list_runtimes()
    if is_priv:
        instances = all_instances
    elif uid > 0:
        accessible = set(rbac_manager.get_accessible_instances(uid))
        instances = [it for it in all_instances if it["id"] in accessible] if "*" not in accessible else all_instances
    else:
        instances = []
    online_instances = 0
    for it in instances:
        st = process_manager.get_status(it["id"])
        it["status"] = st
        it["is_installed"] = process_manager.is_installed(it["id"])
        if st == "RUNNING":
            online_instances += 1
            it["players_online"] = players_online
            it["ram_gb"] = round(float(metrics.get("pal_ram_gb") or ((metrics.get("memory_mb", 0) or 0) / 1024.0)), 2)
        else:
            it["players_online"] = 0
            it["ram_gb"] = 0.0
    return {
        "metrics": metrics,
        "current": metrics,
        "network": net,
        "players_online": players_online,
        "players_online_total": players_online,
        "online_instances": online_instances,
        "total_instances": len(instances),
        "instances": instances,
        "history": metrics_manager.get_chart_data(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@system_router.get("/db/backup")
async def api_system_db_backup():
    if not (db._initialized or db.db_path.exists()):
        raise HTTPException(status_code=404, detail="Base de datos no inicializada.")
    fd, tmp_name = tempfile.mkstemp(prefix="pw_db_backup_", suffix=".db")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        await asyncio.to_thread(db.create_backup_file, tmp_path)
    except Exception as exc:
        logging.getLogger("palworldmanager.instances").error("Error generando respaldo de BD: %s", exc)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise HTTPException(status_code=500, detail="Error interno generando el respaldo de la base de datos.")

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"palworldmanager_{ts}.db"

    def _cleanup() -> None:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass

    return FileResponse(
        path=str(tmp_path),
        filename=filename,
        media_type="application/octet-stream",
        background=BackgroundTask(_cleanup),
    )
