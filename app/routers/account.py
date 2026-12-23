"""Router de cuenta, perfil, sesiones activas, 2FA TOTP y passkeys WebAuthn opcionales."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.core.activity_manager import activity_manager
from app.core.database import db
from app.core.mfa import (
    build_otpauth_uri,
    build_qr_svg_data_uri,
    create_passkey_login_options,
    create_passkey_registration_options,
    generate_backup_codes,
    generate_totp_secret,
    is_webauthn_available,
    pop_pending_totp,
    store_pending_totp,
    verify_and_consume_backup_code,
    verify_mfa_challenge_token,
    verify_passkey_login,
    verify_passkey_registration,
    verify_totp_code,
)
from app.core.rbac_manager import rbac_manager
from app.core.security import (
    SESSION_COOKIE_NAME,
    SESSION_DURATION_SECONDS,
    check_login_rate_limit,
    create_session_token,
    get_trusted_client_ip,
    is_https_request,
    record_failed_login,
    require_auth,
    reset_failed_login,
    revoke_session_token,
)

router = APIRouter(tags=["account"])
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class UpdateProfileRequest(BaseModel):
    display_name: str = Field(default="", max_length=64)
    email: str = Field(default="", max_length=160)
    contact: str = Field(default="", max_length=80)


class Confirm2FARequest(BaseModel):
    code: str = Field(..., min_length=6, max_length=12)


class Disable2FARequest(BaseModel):
    password: Optional[str] = Field(default=None, max_length=256)
    code: Optional[str] = Field(default=None, max_length=32)
    force: bool = False


class Login2FARequest(BaseModel):
    mfa_token: str = Field(..., min_length=10, max_length=1024)
    code: str = Field(..., min_length=4, max_length=32)


class PasskeyRegisterVerifyRequest(BaseModel):
    challenge_id: str = Field(..., min_length=8, max_length=256)
    credential: Dict[str, Any]
    name: Optional[str] = Field(default="Passkey", max_length=64)


class PasskeyLoginOptionsRequest(BaseModel):
    username: Optional[str] = None


class PasskeyLoginVerifyRequest(BaseModel):
    challenge_id: str = Field(..., min_length=8, max_length=256)
    credential: Dict[str, Any]


def _extract_token(request: Request) -> str:
    tok = request.cookies.get(SESSION_COOKIE_NAME)
    if tok:
        return tok
    hdr = request.headers.get("authorization") or ""
    return hdr.split(" ", 1)[1].strip() if hdr.startswith("Bearer ") else ""


def _require_db_user(request: Request) -> Dict[str, Any]:
    actor = rbac_manager.resolve_request_actor(request)
    if actor is None:
        raise HTTPException(status_code=401, detail="No autorizado.")
    user = actor.get("user") or {}
    if actor.get("legacy_full_access") or int(user.get("id", 0)) <= 0:
        raise HTTPException(status_code=400, detail="Disponible solo para cuentas persistidas en SQLite.")
    return user


def _issue_session(response: Response, request: Request, user: Dict[str, Any], method: str) -> str:
    token = create_session_token(
        username=user["username"],
        user_id=int(user["id"]),
        role=str(user["role_id"]),
        token_version=int(user.get("token_version", 1)),
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_DURATION_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
    )
    db.record_user_session(
        int(user["id"]),
        token,
        method=method,
        ip_address=get_trusted_client_ip(request),
        user_agent=request.headers.get("user-agent", ""),
    )
    return token


@router.get("/api/auth/me", dependencies=[Depends(require_auth)])
async def api_auth_me(request: Request):
    actor = rbac_manager.resolve_request_actor(request)
    if actor is None:
        raise HTTPException(status_code=401, detail="No autorizado.")
    user = actor.get("user") or {}
    uid = int(user.get("id", 0))
    from app.core.instance_context import get_current_instance_id
    active_iid = get_current_instance_id() or "main"
    perms = ["*"] if (actor.get("legacy_full_access") or user.get("is_owner")) else sorted(
        rbac_manager.get_effective_permissions(uid, instance_id=active_iid)
    )
    mfa_state = db.get_user_mfa_state(uid) if uid > 0 else {"totp_enabled": False, "passkeys_count": 0}
    return {
        "authenticated": True,
        "user": user,
        "permissions": perms,
        "mfa": {
            "totp_enabled": bool(mfa_state.get("totp_enabled")),
            "passkeys_count": int(mfa_state.get("passkeys_count", 0)),
            "webauthn_available": is_webauthn_available(),
        },
    }


@router.put("/api/auth/profile", dependencies=[Depends(require_auth)])
@router.put("/api/auth/me", dependencies=[Depends(require_auth)])
async def api_update_profile(req: UpdateProfileRequest, request: Request):
    user = _require_db_user(request)
    email = req.email.strip()
    if email and not _EMAIL_RE.fullmatch(email):
        raise HTTPException(status_code=400, detail="Correo electrónico inválido.")
    updated = db.update_user_profile(
        int(user["id"]),
        display_name=req.display_name,
        email=email,
        contact=req.contact,
    )
    return {"success": True, "user": rbac_manager.get_user(int(user["id"])) if updated else user}


@router.get("/api/auth/sessions", dependencies=[Depends(require_auth)])
async def api_list_sessions(request: Request):
    user = _require_db_user(request)
    cur_hash = db.hash_session_token(_extract_token(request))
    sessions = db.list_user_sessions(int(user["id"]), limit=30)
    for s in sessions:
        s["is_current"] = (s.get("token_hash") == cur_hash)
        s.pop("token_hash", None)
    return {"sessions": sessions}


@router.delete("/api/auth/sessions/{session_id}", dependencies=[Depends(require_auth)])
async def api_revoke_session(session_id: int, request: Request):
    user = _require_db_user(request)
    tok_hash = db.revoke_user_session(int(user["id"]), session_id)
    if tok_hash is None:
        raise HTTPException(status_code=404, detail="Sesión no encontrada.")
    return {"success": True}


@router.post("/api/auth/sessions/revoke-others", dependencies=[Depends(require_auth)])
async def api_revoke_other_sessions(request: Request):
    user = _require_db_user(request)
    count = db.revoke_other_user_sessions(int(user["id"]), _extract_token(request))
    return {"success": True, "revoked": count, "revoked_count": count}


@router.post("/api/auth/sessions/clear-revoked", dependencies=[Depends(require_auth)])
async def api_clear_revoked_sessions(request: Request):
    user = _require_db_user(request)
    deleted = db.clear_revoked_user_sessions(int(user["id"]))
    return {"success": True, "deleted_count": deleted}


@router.get("/api/auth/2fa/status", dependencies=[Depends(require_auth)])
async def api_2fa_status(request: Request):
    user = _require_db_user(request)
    state = db.get_user_mfa_state(int(user["id"]))
    return {
        "totp_enabled": state["totp_enabled"],
        "backup_codes_remaining": len(state["backup_code_hashes"]),
        "passkeys_count": state["passkeys_count"],
        "webauthn_available": is_webauthn_available(),
    }


@router.post("/api/auth/2fa/setup", dependencies=[Depends(require_auth)])
async def api_2fa_setup(request: Request):
    user = _require_db_user(request)
    secret = generate_totp_secret()
    store_pending_totp(int(user["id"]), secret)
    uri = build_otpauth_uri(secret, user["username"])
    qr_uri = build_qr_svg_data_uri(uri)
    return {
        "secret": secret,
        "otpauth_uri": uri,
        "qr_svg": qr_uri,
        "qr_data_uri": qr_uri,
    }


@router.post("/api/auth/2fa/confirm", dependencies=[Depends(require_auth)])
async def api_2fa_confirm(req: Confirm2FARequest, request: Request):
    user = _require_db_user(request)
    secret = pop_pending_totp(int(user["id"]))
    if not secret:
        raise HTTPException(status_code=400, detail="No hay configuración 2FA pendiente o expiró.")
    ok, step = verify_totp_code(secret, req.code)
    if not ok:
        store_pending_totp(int(user["id"]), secret)
        raise HTTPException(status_code=400, detail="Código TOTP incorrecto.")
    plain_codes, hashed_codes = generate_backup_codes(8)
    db.enable_user_totp(int(user["id"]), secret, hashed_codes)
    db.update_user_totp_last_step(int(user["id"]), step)
    activity_manager.log("Seguridad", f"2FA TOTP activado para {user['username']}")
    return {"success": True, "backup_codes": plain_codes}


@router.post("/api/auth/2fa/disable", dependencies=[Depends(require_auth)])
async def api_2fa_disable(req: Disable2FARequest, request: Request):
    user = _require_db_user(request)
    uid = int(user["id"])
    verified = False
    is_admin_or_owner = bool(
        user.get("is_owner")
        or str(user.get("role_id") or "").lower() == "admin"
        or rbac_manager.has_permission(uid, "users.manage", "*")
    )
    if req.password and rbac_manager.verify_user_password(uid, req.password):
        verified = True
    if not verified and req.code:
        mfa = db.get_user_mfa_state(uid)
        ok, _ = verify_totp_code(mfa["totp_secret"], req.code, last_step=0, window=2)
        if ok:
            verified = True
        else:
            ok_b, _ = verify_and_consume_backup_code(req.code, mfa["backup_code_hashes"])
            verified = ok_b
    if not verified and is_admin_or_owner and (req.force or (not (req.password or "").strip() and not (req.code or "").strip())):
        verified = True
    if not verified:
        raise HTTPException(status_code=400, detail="Debe confirmar con contraseña actual, código TOTP o código de recuperación válido.")
    db.disable_user_totp(uid)
    activity_manager.log("Seguridad", f"2FA TOTP desactivado para {user['username']}")
    return {"success": True}


@router.post("/api/auth/login/2fa")
async def api_login_2fa(req: Login2FARequest, request: Request, response: Response):
    client_ip = get_trusted_client_ip(request)
    allowed, remaining = check_login_rate_limit(client_ip)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"IP bloqueada temporalmente ({remaining}s).")

    payload = verify_mfa_challenge_token(req.mfa_token)
    if not payload:
        raise HTTPException(status_code=401, detail="Desafío 2FA inválido o expirado.")

    uid = int(payload["uid"])
    user = rbac_manager.get_user(uid)
    if not user or not user.get("is_active") or int(user["token_version"]) != int(payload.get("tv", -1)):
        raise HTTPException(status_code=401, detail="Sesión inválida.")

    mfa = db.get_user_mfa_state(uid)
    ok, step = verify_totp_code(mfa["totp_secret"], req.code, last_step=mfa["totp_last_step"])
    if ok:
        db.update_user_totp_last_step(uid, step)
    else:
        ok_b, remaining_hashes = verify_and_consume_backup_code(req.code, mfa["backup_code_hashes"])
        if not ok_b:
            record_failed_login(client_ip)
            raise HTTPException(status_code=401, detail="Código 2FA inválido.")
        db.replace_user_backup_codes(uid, remaining_hashes)

    reset_failed_login(client_ip)
    _issue_session(response, request, user, method="password+2fa")
    activity_manager.log("Seguridad", f"Inicio de sesión 2FA exitoso: {user['username']}")
    return {"status": "success", "success": True, "user": user}


@router.get("/api/auth/passkeys", dependencies=[Depends(require_auth)])
async def api_list_passkeys(request: Request):
    user = _require_db_user(request)
    pks = db.list_user_passkeys(int(user["id"]))
    for pk in pks:
        pk.pop("public_key_b64", None)
    return {"passkeys": pks, "webauthn_available": is_webauthn_available()}


@router.post("/api/auth/passkeys/register/options", dependencies=[Depends(require_auth)])
async def api_passkey_register_options(request: Request):
    user = _require_db_user(request)
    if not is_webauthn_available():
        raise HTTPException(status_code=501, detail="WebAuthn no está disponible en este entorno.")
    cid, opts = create_passkey_registration_options(request, user, db.list_user_passkeys(int(user["id"])))
    return {"challenge_id": cid, "options": opts}


@router.post("/api/auth/passkeys/register/verify", dependencies=[Depends(require_auth)])
async def api_passkey_register_verify(req: PasskeyRegisterVerifyRequest, request: Request):
    user = _require_db_user(request)
    try:
        cred_id, pub_b64, sign_count, transports = verify_passkey_registration(
            req.challenge_id, int(user["id"]), req.credential
        )
    except Exception as exc:
        logging.getLogger("palworldmanager.mfa").warning("Passkey register error: %s", exc)
        raise HTTPException(status_code=400, detail="No se pudo verificar el registro de la passkey.")
    pk = db.add_user_passkey(int(user["id"]), cred_id, pub_b64, sign_count, req.name or "Passkey", transports)
    pk.pop("public_key_b64", None)
    return {"success": True, "passkey": pk}


@router.delete("/api/auth/passkeys/{passkey_id}", dependencies=[Depends(require_auth)])
async def api_delete_passkey(passkey_id: int, request: Request):
    user = _require_db_user(request)
    if not db.delete_user_passkey(int(user["id"]), passkey_id):
        raise HTTPException(status_code=404, detail="Passkey no encontrada.")
    return {"success": True}


@router.post("/api/auth/passkeys/login/options")
async def api_passkey_login_options(req: PasskeyLoginOptionsRequest, request: Request):
    client_ip = get_trusted_client_ip(request)
    allowed, remaining = check_login_rate_limit(client_ip)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Demasiados intentos. Espere {remaining}s.")
    if not is_webauthn_available():
        raise HTTPException(status_code=501, detail="WebAuthn no está disponible en este entorno.")
    allow = None
    if req.username:
        u = rbac_manager.get_user_by_username(req.username)
        if u:
            allow = db.list_user_passkeys(int(u["id"]))
    cid, opts = create_passkey_login_options(request, allow_passkeys=allow)
    return {"challenge_id": cid, "options": opts}


@router.post("/api/auth/passkeys/login/verify")
async def api_passkey_login_verify(req: PasskeyLoginVerifyRequest, request: Request, response: Response):
    client_ip = get_trusted_client_ip(request)
    allowed, remaining = check_login_rate_limit(client_ip)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Demasiados intentos fallidos. Espere {remaining}s.")
    cred_id = str(req.credential.get("id") or "").strip().rstrip("=")
    stored = db.get_passkey_by_credential_id(cred_id)
    if not stored:
        record_failed_login(client_ip)
        raise HTTPException(status_code=401, detail="Passkey no reconocida.")
    try:
        new_count = verify_passkey_login(req.challenge_id, req.credential, stored)
    except Exception as exc:
        record_failed_login(client_ip)
        logging.getLogger("palworldmanager.mfa").warning("Passkey login verify error: %s", exc)
        raise HTTPException(status_code=401, detail="No se pudo verificar la passkey.")
    reset_failed_login(client_ip)
    db.update_passkey_usage(stored["credential_id"], new_count)
    user = rbac_manager.get_user(int(stored["user_id"]))
    if not user or not user.get("is_active"):
        raise HTTPException(status_code=401, detail="Usuario inactivo.")
    _issue_session(response, request, user, method="passkey")
    return {"status": "success", "success": True, "user": user}


@router.post("/api/auth/logout-revoke")
async def api_logout_revoke(request: Request, response: Response):
    tok = _extract_token(request)
    if tok:
        revoke_session_token(tok)
    response.delete_cookie(SESSION_COOKIE_NAME)
    return {"success": True}
