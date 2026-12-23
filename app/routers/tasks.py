"""Router de tareas programadas y automatizaciones de Palworld."""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from app.core.activity_manager import activity_manager
from app.core.security import require_auth
from app.core.task_scheduler import task_scheduler

router = APIRouter(prefix="/api/tasks", tags=["tasks"], dependencies=[Depends(require_auth)])


class TaskCreateRequest(BaseModel):
    id: Optional[str] = None
    name: str
    action: str
    command: Optional[str] = ""
    pre_command: Optional[str] = ""
    pre_command_delay_seconds: Optional[int] = 0
    post_command: Optional[str] = ""
    schedule_type: Optional[str] = "interval"
    interval_value: Optional[int] = 1
    interval_unit: Optional[str] = "days"
    cron_expression: Optional[str] = "0 4 * * *"
    enabled: Optional[bool] = True


@router.get("/status")
async def api_tasks_status():
    return task_scheduler.get_status()


@router.post("/settings")
async def api_tasks_settings(payload: Dict[str, Any]):
    try:
        status_obj = task_scheduler.save_settings(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("Tareas", "Configuración de automatizaciones actualizada")
    return {"success": True, "status": status_obj}


@router.get("")
async def api_tasks_list():
    return task_scheduler.list_tasks()


@router.post("")
async def api_tasks_create(req: TaskCreateRequest):
    try:
        new_task = task_scheduler.create_task(req.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("Tareas", f"Tarea programada creada: {req.name}")
    return new_task


@router.put("/{task_id}")
async def api_tasks_update(task_id: str, req: TaskCreateRequest):
    try:
        updated = task_scheduler.update_task(task_id, req.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("Tareas", f"Tarea programada actualizada: {req.name}")
    return updated


@router.delete("/{task_id}")
async def api_tasks_delete_by_path(task_id: str):
    ok = task_scheduler.delete_task(task_id)
    activity_manager.log("Tareas", f"Tarea eliminada ID: {task_id}")
    return {"success": ok}


@router.delete("")
async def api_tasks_delete_query(id: str = Query(...)):
    ok = task_scheduler.delete_task(id)
    activity_manager.log("Tareas", f"Tarea eliminada ID: {id}")
    return {"success": ok, "tasks": task_scheduler.list_tasks()}


@router.post("/{task_id}/toggle")
async def api_tasks_toggle(task_id: str, payload: Dict[str, Any]):
    enabled = bool(payload.get("enabled", True))
    try:
        updated = task_scheduler.toggle_task(task_id, enabled)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    activity_manager.log("Tareas", f"Tarea {task_id} {'activada' if enabled else 'desactivada'}")
    return updated


@router.post("/{task_id}/run")
async def api_tasks_run_path(task_id: str):
    try:
        res = await task_scheduler.run_task_now(task_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    activity_manager.log("Tareas", f"Ejecución inmediata de tarea ID: {task_id}")
    return res


_ALLOWED_AD_HOC_ACTIONS = frozenset({
    "backup", "restart", "start", "stop", "save", "announce", "broadcast", "command", "rcon",
})


@router.post("/run")
async def api_tasks_run(payload: Dict[str, Any], request: Request):
    task_id = payload.get("id")
    if task_id:
        return await task_scheduler.run_task_now(task_id)
    action = str(payload.get("action") or "").strip().lower()
    if action not in _ALLOWED_AD_HOC_ACTIONS:
        raise HTTPException(status_code=400, detail=f"Acción de tarea no permitida: '{action}'.")
    command = str(payload.get("command") or "")
    if command:
        from app.core.task_scheduler import validate_rcon_hook_command
        try:
            command = validate_rcon_hook_command(command)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    from app.core.instance_context import get_current_instance_id
    from app.core.rbac_manager import rbac_manager
    actor = rbac_manager.resolve_request_actor(request)
    is_priv = bool(actor and (actor.get("legacy_full_access") or actor.get("user", {}).get("is_owner")))
    if not is_priv and actor and actor.get("user", {}).get("id") is not None:
        uid = int(actor["user"]["id"])
        iid = get_current_instance_id()
        if action in ("start", "stop", "restart") and not rbac_manager.has_permission(uid, "power", iid):
            raise HTTPException(status_code=403, detail="Permiso denegado: se requiere 'power' para ejecutar esta acción.")
        if action in ("command", "rcon") and not rbac_manager.has_permission(uid, "console", iid):
            raise HTTPException(status_code=403, detail="Permiso denegado: se requiere 'console' para ejecutar comandos RCON.")

    return await task_scheduler.execute_task_action(
        {"action": action, "command": command, "name": "Ejecución Manual"}
    )
