"""Router de respaldos (backups) y políticas de retención de Palworld."""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.core.activity_manager import activity_manager
from app.core.backup_manager import backup_manager
from app.core.security import require_auth

router = APIRouter(prefix="/api/backups", tags=["backups"], dependencies=[Depends(require_auth)])


class BackupFilenameRequest(BaseModel):
    filename: str


class BackupCreateRequest(BaseModel):
    name: Optional[str] = ""
    tag: Optional[str] = ""
    label: Optional[str] = ""
    scope: Optional[str] = "full"
    targets: Optional[List[str]] = None
    compression: Optional[bool] = True


@router.get("")
async def api_backups_get():
    return {
        "backups": backup_manager.list_backups(),
        "policy": backup_manager.get_policy(),
    }


@router.get("/list")
async def api_backups_list():
    return backup_manager.list_backups()


@router.get("/targets")
async def api_backups_targets():
    return backup_manager.get_available_targets()


@router.get("/config")
@router.get("/policy")
async def api_backups_policy_get():
    return backup_manager.get_policy()


@router.post("/config")
@router.post("/policy")
async def api_backups_policy_post(payload: Dict[str, Any]):
    try:
        policy = backup_manager.save_policy(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("Respaldos", "Política de respaldos actualizada")
    return {"success": True, "policy": policy, "message": "Política de respaldos actualizada."}


@router.post("/create")
async def api_backups_create(req: BackupCreateRequest):
    custom_label = (req.name or req.label or req.tag or "").strip()
    res = await backup_manager.create_backup(
        custom_label=custom_label,
        scope=req.scope or "full",
        targets=req.targets,
        compression=bool(req.compression if req.compression is not None else True),
    )
    if res.get("success"):
        activity_manager.log("Respaldos", f"Respaldo creado: {res.get('filename')}")
    return res


@router.post("/restore")
async def api_backups_restore(req: BackupFilenameRequest):
    res = await backup_manager.restore_backup(req.filename)
    if res.get("success"):
        activity_manager.log("Respaldos", f"Respaldo restaurado: {req.filename}")
    return res


@router.post("/delete")
async def api_backups_delete_post(req: BackupFilenameRequest):
    res = backup_manager.delete_backup(req.filename)
    if res.get("success"):
        activity_manager.log("Respaldos", f"Respaldo eliminado: {req.filename}")
    return res


@router.delete("/delete")
async def api_backups_delete_query(filename: str = Query(...)):
    res = backup_manager.delete_backup(filename)
    if res.get("success"):
        activity_manager.log("Respaldos", f"Respaldo eliminado: {filename}")
    return res


@router.get("/download")
async def api_backups_download_query(filename: str = Query(...)):
    archive = backup_manager._resolve_backup(filename)
    if not archive:
        raise HTTPException(status_code=404, detail="Archivo no encontrado.")
    return FileResponse(str(archive), filename=archive.name, media_type="application/gzip")


@router.get("/download/{filename}")
async def api_backups_download_path(filename: str):
    archive = backup_manager._resolve_backup(filename)
    if not archive:
        raise HTTPException(status_code=404, detail="Archivo no encontrado.")
    return FileResponse(str(archive), filename=archive.name, media_type="application/gzip")


@router.delete("/{filename}")
async def api_backups_delete_path(filename: str):
    res = backup_manager.delete_backup(filename)
    if not res.get("success"):
        raise HTTPException(status_code=404, detail=res.get("message", "Archivo no encontrado."))
    activity_manager.log("Respaldos", f"Respaldo eliminado: {filename}")
    return res
