"""Router de actividad y logs de auditoría."""

from typing import Optional

from fastapi import APIRouter, Depends, Query

from app.core.activity_manager import activity_manager
from app.core.security import require_auth

router = APIRouter(prefix="/api/activity", tags=["activity"], dependencies=[Depends(require_auth)])


@router.get("")
async def api_activity(limit: int = Query(50, ge=1, le=500), category: Optional[str] = Query(None)):
    return {"activity": activity_manager.get_recent(limit=limit, category=category)}


@router.get("/logs")
async def api_activity_logs(limit: int = Query(500, ge=1, le=1500), category: Optional[str] = Query(None)):
    return {"logs": activity_manager.get_recent(limit=limit, category=category)}


@router.post("/clear")
async def api_activity_clear():
    activity_manager.clear()
    activity_manager.log("Sistema", "Historial de auditoría vaciado por el administrador")
    return {"success": True}
