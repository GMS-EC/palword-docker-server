import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

from fastapi import HTTPException, Request, status

from app.config import settings

SESSION_COOKIE_NAME = "pw_session"
SESSION_DURATION_SECONDS = 7 * 24 * 60 * 60
SESSION_TIMEOUT_MINUTES = SESSION_DURATION_SECONDS // 60
SESSION_V2_PREFIX = "v2."
MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_DURATION_SECONDS = 10 * 60
ATTEMPT_WINDOW_SECONDS = 15 * 60
MAX_IP_TRACKER_ENTRIES = 1000

_ip_security_tracker: Dict[str, Dict[str, Any]] = {}


def is_auth_bypassed() -> bool:
    if settings.admin_password:
        return False
    return os.getenv("ALLOW_EMPTY_PASSWORD", "").strip().lower() in ("1", "true", "yes")


def _trust_proxy_headers() -> bool:
    return os.getenv("TRUST_PROXY_HEADERS", "").strip().lower() in ("1", "true", "yes")


def is_https_request(request: Request) -> bool:
    if _trust_proxy_headers():
        proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        if proto == "https":
            return True
    return str(getattr(request.url, "scheme", "") or "").lower() == "https"


def get_trusted_client_ip(request: Request) -> str:
    """Extrae la IP del cliente; solo confía en headers de proxy si TRUST_PROXY_HEADERS=true."""
    if _trust_proxy_headers():
        cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf_ip:
            return cf_ip
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            hops = [h.strip() for h in fwd.split(",") if h.strip()]
            if hops:
                try:
                    trusted_hops = max(1, int(os.getenv("TRUSTED_PROXY_HOPS", "1") or "1"))
                except ValueError:
                    trusted_hops = 1
                idx = max(0, len(hops) - trusted_hops)
                return hops[idx]
    return request.client.host if request.client else "unknown"


def get_client_ip(request: Request) -> str:
    return get_trusted_client_ip(request)


_DISCORD_WEBHOOK_HOSTS = frozenset({
    "discord.com",
    "discordapp.com",
    "ptb.discord.com",
    "canary.discord.com",
})
_DISCORD_WEBHOOK_PATH_RE = re.compile(r"^/api/webhooks/\d+/[A-Za-z0-9._-]+$")
_TELEGRAM_TOKEN_RE = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{20,80}$")
_TELEGRAM_CHAT_ID_RE = re.compile(r"^(-?\d{1,20}|@[A-Za-z0-9_]{5,32})$")


def reject_header_crlf(value: str, field_name: str = "campo") -> str:
    val = str(value or "")
    if "\r" in val or "\n" in val or "\x00" in val:
        raise ValueError(f"Caracteres de control no permitidos en {field_name}.")
    return val


def validate_discord_webhook_url(url: str) -> str:
    clean = reject_header_crlf(url, "Discord Webhook URL").strip()
    if not clean:
        return ""
    parsed = urlparse(clean)
    if parsed.scheme.lower() != "https":
        raise ValueError("La URL del webhook de Discord debe usar HTTPS.")
    host = (parsed.hostname or "").lower()
    if host not in _DISCORD_WEBHOOK_HOSTS:
        raise ValueError("Host de webhook de Discord no permitido.")
    if parsed.port not in (None, 443):
        raise ValueError("Puerto no permitido en webhook de Discord.")
    if not _DISCORD_WEBHOOK_PATH_RE.fullmatch(parsed.path or ""):
        raise ValueError("Ruta de webhook de Discord inválida.")
    return clean


def validate_telegram_token(token: str) -> str:
    clean = reject_header_crlf(token, "Bot Token de Telegram").strip()
    if not clean:
        return ""
    if not _TELEGRAM_TOKEN_RE.fullmatch(clean):
        raise ValueError("Formato de Bot Token de Telegram inválido.")
    return clean


def validate_telegram_chat_id(chat_id: str) -> str:
    clean = reject_header_crlf(chat_id, "Chat ID de Telegram").strip()
    if not clean:
        return ""
    if not _TELEGRAM_CHAT_ID_RE.fullmatch(clean):
        raise ValueError("Formato de Chat ID de Telegram inválido.")
    return clean


def validate_outbound_host(host: str, port: int, *, resolve_dns: bool = True) -> Tuple[str, int]:
    clean_host = reject_header_crlf(host, "host").strip()
    if not clean_host or any(ch.isspace() for ch in clean_host) or "/" in clean_host:
        raise ValueError("Host saliente inválido.")
    try:
        port_num = int(port)
    except (TypeError, ValueError):
        raise ValueError("Puerto saliente inválido.")
    if not (1 <= port_num <= 65535):
        raise ValueError("El puerto debe estar entre 1 y 65535.")

    # Reject literal non-global IPs immediately
    try:
        ip_obj = ipaddress.ip_address(clean_host.strip("[]"))
        if not ip_obj.is_global:
            raise ValueError("No se permite conectar a direcciones IP privadas, loopback o reservadas.")
        return clean_host, port_num
    except ValueError as exc:
        if "privadas" in str(exc):
            raise

    low = clean_host.lower()
    if low in ("localhost", "localhost.localdomain") or low.endswith(".local"):
        raise ValueError("No se permite conectar a hosts locales o internos.")

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(clean_host, port_num, type=socket.SOCK_STREAM)
            for info in infos:
                addr = info[4][0]
                ip_obj = ipaddress.ip_address(addr)
                if not ip_obj.is_global:
                    raise ValueError("El host resuelve a una dirección IP privada, loopback o reservada.")
        except socket.gaierror:
            pass
    return clean_host, port_num


def _prune_ip_security_tracker(now: float) -> None:
    stale_keys = []
    for key, rec in _ip_security_tracker.items():
        locked_until = float(rec.get("locked_until", 0.0) or 0.0)
        attempts = [t for t in rec.get("attempts", []) if now - t < ATTEMPT_WINDOW_SECONDS]
        rec["attempts"] = attempts
        if locked_until <= now and not attempts:
            stale_keys.append(key)
    for key in stale_keys:
        _ip_security_tracker.pop(key, None)

    while len(_ip_security_tracker) > MAX_IP_TRACKER_ENTRIES:
        oldest_key = next(iter(_ip_security_tracker))
        _ip_security_tracker.pop(oldest_key, None)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def _extract_token_expiry(token: str) -> float:
    default_exp = time.time() + SESSION_DURATION_SECONDS
    try:
        if isinstance(token, str) and token.startswith(SESSION_V2_PREFIX):
            parts = token.split(".")
            if len(parts) == 3:
                payload_obj = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
                if isinstance(payload_obj, dict) and "iat" in payload_obj:
                    return float(int(payload_obj["iat"]) + SESSION_DURATION_SECONDS)
            return default_exp

        raw = base64.urlsafe_b64decode(token.encode()).decode()
        parts = raw.split(":")
        if len(parts) == 3:
            return float(int(parts[1]) + SESSION_DURATION_SECONDS)
    except Exception:
        pass
    return default_exp


def revoke_session_token(token: str, expires_at: Optional[float] = None) -> bool:
    if not token or not str(token).strip():
        return False
    exp = float(expires_at) if expires_at is not None else _extract_token_expiry(token)
    try:
        from app.core.database import db
        db.add_revoked_token(str(token), expires_at=exp)
        db.revoke_session_by_token(str(token))
        db.prune_revoked_tokens()
        return True
    except Exception:
        return False


def revoke_user_sessions(user_id: int) -> Optional[int]:
    try:
        from app.core.database import db
        if not (db._initialized or db.db_path.exists()):
            return None
        new_tv = db.increment_user_token_version(int(user_id))
        if new_tv is not None:
            db.revoke_other_user_sessions(int(user_id), "")
        return new_tv
    except Exception:
        return None


def is_token_revoked(token: str) -> bool:
    if not token or not str(token).strip():
        return False
    try:
        from app.core.database import db
        if not (db._initialized or db.db_path.exists()):
            return False
        if db.is_token_revoked(str(token)):
            return True
        return bool(db.is_session_revoked_by_token(str(token)))
    except Exception:
        return False


def prune_revoked_tokens(max_rows: int = 10000) -> int:
    try:
        from app.core.database import db
        if not (db._initialized or db.db_path.exists()):
            return 0
        return int(db.prune_revoked_tokens(max_rows=max_rows))
    except Exception:
        return 0


def create_session_token(
    username: str,
    user_id: Optional[int] = None,
    role: Optional[str] = None,
    token_version: Optional[int] = None,
) -> str:
    """Emite token v2 firmado con metadatos RBAC o formato simple si no hay uid/role/tv."""
    issued_at = int(time.time())
    if user_id is None and role is None and token_version is None:
        payload = f"{username}:{issued_at}"
        sig = hmac.new(settings.secret_key.encode(), payload.encode(), hashlib.sha256).hexdigest()
        return base64.urlsafe_b64encode(f"{payload}:{sig}".encode()).decode()

    payload_dict: Dict[str, Any] = {
        "u": str(username),
        "iat": issued_at,
        "jti": secrets.token_hex(6),
    }
    if user_id is not None:
        payload_dict["uid"] = int(user_id)
    if role is not None:
        payload_dict["role"] = str(role)
    if token_version is not None:
        payload_dict["tv"] = int(token_version)

    payload_b64 = _b64url_encode(
        json.dumps(payload_dict, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signing_input = f"{SESSION_V2_PREFIX}{payload_b64}"
    sig = hmac.new(settings.secret_key.encode(), signing_input.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{signing_input}.{sig}"


def _parse_and_verify_signature(token: str) -> Optional[Dict[str, Any]]:
    if not isinstance(token, str) or not token.strip():
        return None
    try:
        if token.startswith(SESSION_V2_PREFIX):
            parts = token.split(".")
            if len(parts) != 3:
                return None
            _, payload_b64, signature = parts
            signing_input = f"{SESSION_V2_PREFIX}{payload_b64}"
            expected_sig = hmac.new(
                settings.secret_key.encode(),
                signing_input.encode("ascii"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(expected_sig, signature):
                return None

            data = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
            if not isinstance(data, dict):
                return None
            username = str(data.get("u") or "").strip()
            issued_at = int(data["iat"])
            if not username or time.time() - issued_at > SESSION_DURATION_SECONDS:
                return None
            if is_token_revoked(token):
                return None

            return {
                "username": username,
                "issued_at": issued_at,
                "uid": int(data["uid"]) if data.get("uid") is not None else None,
                "role": str(data["role"]) if data.get("role") is not None else None,
                "token_version": int(data["tv"]) if data.get("tv") is not None else None,
                "legacy": False,
            }

        raw = base64.urlsafe_b64decode(token.encode()).decode()
        parts = raw.split(":")
        if len(parts) != 3:
            return None
        username, issued_at_str, signature = parts
        issued_at = int(issued_at_str)
        if not username or time.time() - issued_at > SESSION_DURATION_SECONDS:
            return None

        expected_sig = hmac.new(
            settings.secret_key.encode(),
            f"{username}:{issued_at_str}".encode(),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected_sig, signature):
            return None
        if is_token_revoked(token):
            return None

        return {
            "username": username,
            "issued_at": issued_at,
            "uid": None,
            "role": None,
            "token_version": None,
            "legacy": True,
        }
    except Exception:
        return None


def get_session_payload(token: str) -> Optional[Dict[str, Any]]:
    payload = _parse_and_verify_signature(token)
    if payload is None:
        return None

    uid = payload.get("uid")
    tv = payload.get("token_version")
    username = payload["username"]

    try:
        from app.core.database import db
        db_ready = bool(db._initialized or db.db_path.exists())
    except Exception:
        db = None  # type: ignore[assignment]
        db_ready = False

    if not db_ready or db is None:
        return None if uid is not None else payload

    try:
        if uid is not None:
            user = db.get_user(int(uid))
            if not user or not user.get("is_active"):
                return None
            if tv is not None and int(user["token_version"]) != int(tv):
                return None
            payload["username"] = str(user["username"])
            payload["role"] = str(user["role_id"])
            payload["is_owner"] = bool(user["is_owner"])
            payload["token_version"] = int(user["token_version"])
            return payload

        user = db.get_user_by_username(username)
        if user is not None:
            if not user.get("is_active"):
                return None
            if tv is not None:
                if int(user["token_version"]) != int(tv):
                    return None
            elif int(user["token_version"]) != 1:
                return None
            payload["uid"] = int(user["id"])
            payload["username"] = str(user["username"])
            payload["role"] = str(user["role_id"])
            payload["is_owner"] = bool(user["is_owner"])
            payload["token_version"] = int(user["token_version"])
            return payload

        if db.count_users() == 0:
            return payload
        return None
    except Exception:
        return None if uid is not None else payload


def verify_session_token(token: str) -> Optional[str]:
    payload = get_session_payload(token)
    return str(payload["username"]) if payload is not None else None


def verify_admin_credentials(username: str, password: str) -> bool:
    if not settings.admin_password:
        return is_auth_bypassed()
    valid_user = hmac.compare_digest(username.strip(), settings.admin_user.strip())
    valid_pass = hmac.compare_digest(password.strip(), settings.admin_password.strip())
    return valid_user and valid_pass


def is_authenticated(request: Request) -> bool:
    if is_auth_bypassed():
        return True
    if not settings.admin_password:
        return False
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1]
    if not token:
        return False
    return verify_session_token(token) is not None


def require_auth(request: Request) -> None:
    if not is_authenticated(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No autorizado. Inicie sesión en el panel.",
        )


def check_login_rate_limit(ip: str) -> Tuple[bool, int]:
    """Retorna (is_allowed, remaining_lockout_seconds)."""
    now = time.time()
    _prune_ip_security_tracker(now)
    record = _ip_security_tracker.get(ip)
    if not record:
        return True, 0
    locked_until = record.get("locked_until", 0.0)
    if now < locked_until:
        return False, max(int(locked_until - now), 1)
    record["attempts"] = [t for t in record.get("attempts", []) if now - t < ATTEMPT_WINDOW_SECONDS]
    return True, 0


def record_failed_login(ip: str) -> int:
    now = time.time()
    _prune_ip_security_tracker(now)
    if ip not in _ip_security_tracker:
        _ip_security_tracker[ip] = {"attempts": [], "locked_until": 0.0}
    record = _ip_security_tracker[ip]
    recent = [t for t in record.get("attempts", []) if now - t < ATTEMPT_WINDOW_SECONDS]
    recent.append(now)
    record["attempts"] = recent
    if len(recent) >= MAX_LOGIN_ATTEMPTS:
        record["locked_until"] = now + LOCKOUT_DURATION_SECONDS
        record["attempts"] = []
        return LOCKOUT_DURATION_SECONDS
    return 0


def reset_failed_login(ip: str) -> None:
    _ip_security_tracker.pop(ip, None)
