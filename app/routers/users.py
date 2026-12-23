"""Router de usuarios, roles y permisos RBAC."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.core.activity_manager import activity_manager
from app.core.database import db
from app.core.instance_context import get_current_instance_id
from app.core.rbac_manager import (
    AntiLockoutError,
    PERMISSION_CATALOG,
    RBACError,
    SYSTEM_ROLES,
    rbac_manager,
    sanitize_user,
)
from app.core.security import require_auth, revoke_user_sessions

router = APIRouter(
    tags=["rbac"],
    dependencies=[Depends(require_auth)],
)


class RoleCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    permissions: List[str] = Field(default_factory=list)
    description: str = Field(default="", max_length=256)
    id: Optional[str] = Field(default=None, max_length=32)


class RoleUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=64)
    description: Optional[str] = Field(default=None, max_length=256)
    permissions: Optional[List[str]] = None


class UserCreateRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=1, max_length=256)
    role_id: str = Field(..., min_length=1, max_length=32)
    display_name: str = Field(default="", max_length=64)
    is_owner: bool = False
    is_active: bool = True
    instances: Union[str, List[str], None] = None
    permissions_override: Optional[List[str]] = None


class UserUpdateRequest(BaseModel):
    display_name: Optional[str] = Field(default=None, max_length=64)
    role_id: Optional[str] = Field(default=None, min_length=1, max_length=32)
    is_owner: Optional[bool] = None
    is_active: Optional[bool] = None
    instances: Union[str, List[str], None] = None
    permissions_override: Optional[List[str]] = None


class UserPasswordChangeRequest(BaseModel):
    new_password: str = Field(..., min_length=1, max_length=256)
    current_password: Optional[str] = Field(default=None, max_length=256)


def _get_actor_or_401(request: Request) -> Dict[str, Any]:
    actor = rbac_manager.resolve_request_actor(request)
    if actor is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="No autorizado.")
    return actor


def _is_actor_owner(actor: Dict[str, Any]) -> bool:
    return bool(actor.get("legacy_full_access") or actor.get("user", {}).get("is_owner"))


def _format_user_response(user: Dict[str, Any]) -> Dict[str, Any]:
    safe = sanitize_user(user) or {}
    safe["instance_members"] = list(safe.get("memberships") or [])
    uid = safe.get("id")
    if uid is not None:
        try:
            mfa_st = db.get_user_mfa_state(int(uid))
            safe["mfa"] = {
                "totp_enabled": bool(mfa_st.get("totp_enabled")),
                "passkeys_count": int(mfa_st.get("passkeys_count", 0)),
            }
        except Exception:
            safe["mfa"] = {"totp_enabled": False, "passkeys_count": 0}
    return safe


def _enforce_role_permissions_anti_escalation(actor: Dict[str, Any], permissions: List[str], instance_id: str) -> None:
    ok, reason = rbac_manager.check_grant_permissions_allowed(actor, permissions, instance_id=instance_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=reason)


def _enforce_user_assignment_anti_escalation(
    actor: Dict[str, Any],
    *,
    role_id: Optional[str],
    is_owner: Optional[bool],
    instances: Union[str, List[str], None],
    permissions_override: Optional[List[str]],
    override_provided: bool,
    instance_id: str,
) -> None:
    if _is_actor_owner(actor):
        return
    if is_owner is True or (role_id and str(role_id).strip().lower() == "owner"):
        raise HTTPException(status_code=403, detail="Solo un usuario owner puede asignar el rol owner.")
    if role_id is not None:
        role_obj = rbac_manager.get_role(role_id)
        if role_obj is not None:
            _enforce_role_permissions_anti_escalation(actor, list(role_obj.get("permissions") or []), instance_id)
    if override_provided and permissions_override is not None:
        _enforce_role_permissions_anti_escalation(actor, permissions_override, instance_id)
    if instances is not None:
        ok, reason = rbac_manager.check_grant_instances_allowed(actor, instances)
        if not ok:
            raise HTTPException(status_code=403, detail=reason)


@router.get("/api/permissions")
async def api_list_permissions():
    return {"permissions": list(PERMISSION_CATALOG)}


@router.get("/api/roles")
async def api_list_roles():
    roles = rbac_manager.list_roles_with_counts()
    return {"roles": roles, "count": len(roles)}


@router.post("/api/roles", status_code=status.HTTP_201_CREATED)
async def api_create_role(req: RoleCreateRequest, request: Request):
    actor = _get_actor_or_401(request)
    _enforce_role_permissions_anti_escalation(actor, req.permissions, get_current_instance_id())
    try:
        role = rbac_manager.create_role(
            name=req.name,
            permissions=req.permissions,
            description=req.description,
            role_id=req.id,
        )
    except RBACError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("RBAC", f"Rol creado: {role['name']} ({role['id']})")
    return {"success": True, "role": role}


@router.put("/api/roles/{role_id}")
async def api_update_role(role_id: str, req: RoleUpdateRequest, request: Request):
    actor = _get_actor_or_401(request)
    if req.permissions is not None:
        _enforce_role_permissions_anti_escalation(actor, req.permissions, get_current_instance_id())
    try:
        role = rbac_manager.update_role(
            role_id,
            name=req.name,
            description=req.description,
            permissions=req.permissions,
        )
    except RBACError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("RBAC", f"Rol actualizado: {role['id']}")
    return {"success": True, "role": role}


@router.delete("/api/roles/{role_id}")
async def api_delete_role(role_id: str):
    if role_id in SYSTEM_ROLES:
        raise HTTPException(status_code=400, detail="No se pueden eliminar roles del sistema.")
    try:
        rbac_manager.delete_role(role_id)
    except RBACError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("RBAC", f"Rol eliminado: {role_id}")
    return {"success": True, "deleted": role_id}


@router.get("/api/users")
async def api_list_users():
    users = [_format_user_response(u) for u in rbac_manager.list_users()]
    return {"users": users, "count": len(users)}


@router.post("/api/users", status_code=status.HTTP_201_CREATED)
async def api_create_user(req: UserCreateRequest, request: Request):
    actor = _get_actor_or_401(request)
    _enforce_user_assignment_anti_escalation(
        actor,
        role_id=req.role_id,
        is_owner=req.is_owner,
        instances=req.instances,
        permissions_override=req.permissions_override,
        override_provided=("permissions_override" in req.model_fields_set),
        instance_id=get_current_instance_id(),
    )
    try:
        user = rbac_manager.create_user(
            username=req.username,
            password=req.password,
            role_id=req.role_id,
            display_name=req.display_name,
            is_owner=req.is_owner,
            is_active=req.is_active,
            instances=req.instances,
            permissions_override=req.permissions_override,
        )
    except RBACError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("RBAC", f"Usuario creado: {user['username']} ({user['role_id']})")
    return {"success": True, "user": _format_user_response(user)}


def _guard_owner_target(actor: Dict[str, Any], user_id: int) -> None:
    target = rbac_manager.get_user(user_id)
    if target and target.get("is_owner") and not _is_actor_owner(actor):
        raise HTTPException(status_code=403, detail="Solo un owner puede modificar cuentas owner.")


@router.put("/api/users/{user_id}")
async def api_update_user(user_id: int, req: UserUpdateRequest, request: Request):
    actor = _get_actor_or_401(request)
    _guard_owner_target(actor, user_id)
    _enforce_user_assignment_anti_escalation(
        actor,
        role_id=req.role_id,
        is_owner=req.is_owner,
        instances=req.instances,
        permissions_override=req.permissions_override,
        override_provided=("permissions_override" in req.model_fields_set),
        instance_id=get_current_instance_id(),
    )
    kwargs: Dict[str, Any] = {
        "display_name": req.display_name,
        "role_id": req.role_id,
        "is_owner": req.is_owner,
        "is_active": req.is_active,
        "instances": req.instances,
    }
    if "permissions_override" in req.model_fields_set:
        kwargs["permissions_override"] = req.permissions_override
    try:
        user = rbac_manager.update_user(user_id, **kwargs)
    except AntiLockoutError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except RBACError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("RBAC", f"Usuario actualizado: {user['username']}")
    return {"success": True, "user": _format_user_response(user)}


@router.post("/api/users/{user_id}/password")
async def api_change_user_password(user_id: int, req: UserPasswordChangeRequest, request: Request):
    actor = _get_actor_or_401(request)
    _guard_owner_target(actor, user_id)
    is_self = int(actor.get("user", {}).get("id", -1)) == int(user_id)
    if is_self and not _is_actor_owner(actor):
        if not req.current_password:
            raise HTTPException(status_code=400, detail="Debe proporcionar la contraseña actual.")
        if not rbac_manager.verify_user_password(user_id, req.current_password):
            raise HTTPException(status_code=400, detail="Contraseña actual incorrecta.")
    try:
        user = rbac_manager.change_user_password(user_id, req.new_password)
    except RBACError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("RBAC", f"Contraseña actualizada para usuario: {user['username']}")
    return {"success": True, "user": _format_user_response(user)}


@router.post("/api/users/{user_id}/revoke-sessions")
async def api_revoke_user_sessions(user_id: int, request: Request):
    actor = _get_actor_or_401(request)
    _guard_owner_target(actor, user_id)
    new_tv = revoke_user_sessions(user_id)
    if new_tv is None:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")
    activity_manager.log("RBAC", f"Sesiones revocadas para usuario ID {user_id}")
    return {"success": True, "token_version": new_tv}


@router.post("/api/users/{user_id}/2fa/disable")
async def api_admin_disable_user_2fa(user_id: int, request: Request):
    actor = _get_actor_or_401(request)
    _guard_owner_target(actor, user_id)
    target = rbac_manager.get_user(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")
    db.disable_user_totp(int(user_id))
    activity_manager.log("Seguridad", f"2FA desactivado por administrador para usuario: {target['username']}")
    return {"success": True}


@router.delete("/api/users/{user_id}/passkeys")
async def api_admin_clear_user_passkeys(user_id: int, request: Request):
    actor = _get_actor_or_401(request)
    _guard_owner_target(actor, user_id)
    target = rbac_manager.get_user(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")
    deleted = db.delete_all_user_passkeys(int(user_id))
    activity_manager.log("Seguridad", f"Passkeys eliminados por administrador para usuario: {target['username']} ({deleted})")
    return {"success": True, "deleted_count": deleted}


@router.delete("/api/users/{user_id}")
async def api_delete_user(user_id: int, request: Request):
    actor = _get_actor_or_401(request)
    _guard_owner_target(actor, user_id)
    try:
        rbac_manager.delete_user(user_id)
    except AntiLockoutError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except RBACError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("RBAC", f"Usuario eliminado ID: {user_id}")
    return {"success": True, "deleted": user_id}
