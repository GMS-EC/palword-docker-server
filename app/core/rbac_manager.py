"""RBAC: roles, usuarios, membresías por instancia, PBKDF2-SHA256 y anti-lockout."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union

from app.core.instance_context import is_valid_instance_id

logger = logging.getLogger("palworldmanager.rbac")

USERNAME_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{3,32}$")
ROLE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")

PASSWORD_HASH_ALGO = "pbkdf2_sha256"
PASSWORD_HASH_ITERATIONS = 260000
PASSWORD_SALT_BYTES = 16
MIN_PASSWORD_LENGTH = 8

WILDCARD_PERMISSION = "*"
LOCKOUT_PROTECTED_PERMISSIONS: Tuple[str, ...] = ("users.manage", "roles.manage")

_UNSET = object()

PERMISSION_CATALOG: Tuple[Dict[str, str], ...] = (
    {
        "key": "console",
        "label": "Consola RCON",
        "group": "server",
        "description": "Ver la consola en vivo y enviar comandos RCON/REST al servidor Palworld.",
    },
    {
        "key": "power",
        "label": "Control de Energía",
        "group": "server",
        "description": "Iniciar, detener, reiniciar y guardar servidores Palworld.",
    },
    {
        "key": "players",
        "label": "Jugadores",
        "group": "server",
        "description": "Consultar domadores, expulsar, banear y emitir anuncios.",
    },
    {
        "key": "files",
        "label": "Archivos",
        "group": "server",
        "description": "Explorar, editar, subir, comprimir, extraer y descargar archivos.",
    },
    {
        "key": "backups",
        "label": "Respaldos",
        "group": "operations",
        "description": "Crear, descargar, restaurar y eliminar respaldos del mundo.",
    },
    {
        "key": "tasks",
        "label": "Tareas Programadas",
        "group": "operations",
        "description": "Configurar horarios, reinicios automáticos, guardados y respaldos periódicos.",
    },
    {
        "key": "mods",
        "label": "Mods (.pak / UE4SS)",
        "group": "server",
        "description": "Gestionar mods y complementos del servidor Palworld.",
    },
    {
        "key": "settings",
        "label": "Ajustes del Servidor",
        "group": "configuration",
        "description": "Editar PalWorldSettings.ini, webhooks y ajustes del panel.",
    },
    {
        "key": "logs",
        "label": "Registros y Diagnóstico",
        "group": "observability",
        "description": "Leer registros de auditoría, Pal.log y diagnósticos.",
    },
    {
        "key": "instances",
        "label": "Instancias",
        "group": "instances",
        "description": "Crear, configurar y administrar instancias independientes de Palworld.",
    },
    {
        "key": "users.manage",
        "label": "Gestión de Usuarios",
        "group": "administration",
        "description": "Crear, editar, activar/desactivar y eliminar cuentas de usuario.",
    },
    {
        "key": "roles.manage",
        "label": "Gestión de Roles",
        "group": "administration",
        "description": "Crear, editar y eliminar roles personalizados.",
    },
    {
        "key": "system.backup",
        "label": "Respaldo de Base de Datos",
        "group": "administration",
        "description": "Descargar respaldo completo de la base de datos SQLite (palworldmanager.db).",
    },
)

VALID_PERMISSION_KEYS: Set[str] = {item["key"] for item in PERMISSION_CATALOG}

SYSTEM_ROLES: Dict[str, Dict[str, Any]] = {
    "owner": {
        "id": "owner",
        "name": "Owner",
        "description": "Propietario con control total del panel y respaldo de base de datos.",
        "permissions": [WILDCARD_PERMISSION],
        "is_system": True,
    },
    "admin": {
        "id": "admin",
        "name": "Admin",
        "description": "Administrador completo de servidores, instancias, usuarios y roles (sin descarga directa de palworldmanager.db).",
        "permissions": [
            "console",
            "power",
            "players",
            "files",
            "backups",
            "tasks",
            "mods",
            "settings",
            "logs",
            "instances",
            "users.manage",
            "roles.manage",
        ],
        "is_system": True,
    },
    "operator": {
        "id": "operator",
        "name": "Operator",
        "description": "Operador de servidor con acceso a consola, energía, jugadores, archivos, respaldos, tareas, mods y logs.",
        "permissions": [
            "console",
            "power",
            "players",
            "files",
            "backups",
            "tasks",
            "mods",
            "logs",
        ],
        "is_system": True,
    },
    "moderator": {
        "id": "moderator",
        "name": "Moderator",
        "description": "Moderador con acceso a consola, jugadores y lectura de logs.",
        "permissions": [
            "console",
            "players",
            "logs",
        ],
        "is_system": True,
    },
    "viewer": {
        "id": "viewer",
        "name": "Viewer",
        "description": "Acceso de solo lectura operativa básica (registros y diagnóstico).",
        "permissions": ["logs"],
        "is_system": True,
    },
}


class RBACError(ValueError):
    """Error de validación o regla de negocio RBAC."""


class AntiLockoutError(RBACError):
    """Intento de dejar el sistema sin ningún usuario owner activo."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_username(username: Any) -> str:
    if not isinstance(username, str):
        raise RBACError("El nombre de usuario debe ser una cadena de texto.")
    cleaned = username.strip()
    if not USERNAME_PATTERN.fullmatch(cleaned):
        raise RBACError(
            "Nombre de usuario inválido. Debe tener entre 3 y 32 caracteres y solo usar letras, números, '.', '_' o '-'."
        )
    return cleaned.lower()


def validate_scope_instance_id(instance_id: Any) -> str:
    if not isinstance(instance_id, str):
        raise RBACError(f"instance_id inválido: {instance_id!r}")
    cleaned = instance_id.strip()
    if cleaned == "*":
        return "*"
    if not is_valid_instance_id(cleaned):
        raise RBACError(
            f"instance_id inválido: {instance_id!r}. Debe ser '*' o cumplir ^[a-zA-Z0-9_-]{{1,64}}$."
        )
    return cleaned


def validate_permissions(permissions: Iterable[str], *, allow_wildcard: bool = False) -> List[str]:
    if permissions is None or isinstance(permissions, (str, bytes)):
        raise RBACError("Los permisos deben proporcionarse como una lista de claves.")
    out: List[str] = []
    seen: Set[str] = set()
    for raw in permissions:
        if not isinstance(raw, str):
            raise RBACError(f"Permiso inválido: {raw!r}")
        key = raw.strip()
        if key == WILDCARD_PERMISSION:
            if not allow_wildcard:
                raise RBACError("El permiso comodín '*' está reservado exclusivamente para el rol 'owner'.")
        elif key not in VALID_PERMISSION_KEYS:
            raise RBACError(f"Permiso desconocido: '{key}'.")
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _slugify_role_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "_", name.strip().lower()).strip("_-")
    if len(slug) < 2:
        slug = f"role_{secrets.token_hex(3)}"
    return slug[:32]


def validate_role_id(role_id: Any) -> str:
    if not isinstance(role_id, str):
        raise RBACError("El identificador de rol debe ser texto.")
    cleaned = role_id.strip().lower()
    if not ROLE_ID_PATTERN.fullmatch(cleaned):
        raise RBACError(
            "ID de rol inválido. Debe iniciar con letra o número y contener entre 2 y 32 caracteres [a-z0-9_-]."
        )
    return cleaned


def hash_password(password: str, *, validate_length: bool = True) -> str:
    """Hash PBKDF2-HMAC-SHA256 con salt aleatorio de 16 bytes (stdlib)."""
    if not isinstance(password, str) or not password:
        raise RBACError("La contraseña no puede estar vacía.")
    if validate_length and len(password) < MIN_PASSWORD_LENGTH:
        raise RBACError(f"La contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres.")
    salt = secrets.token_bytes(PASSWORD_SALT_BYTES)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_HASH_ITERATIONS)
    return f"{PASSWORD_HASH_ALGO}${PASSWORD_HASH_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, password_hash: str) -> bool:
    if not isinstance(password, str) or not isinstance(password_hash, str):
        return False
    if not password or not password_hash:
        return False
    try:
        parts = password_hash.split("$")
        if len(parts) != 4:
            return False
        algo, iter_str, salt_hex, dk_hex = parts
        if algo != PASSWORD_HASH_ALGO:
            return False
        iterations = int(iter_str)
        if iterations <= 0:
            return False
        salt = bytes.fromhex(salt_hex)
        expected_dk = bytes.fromhex(dk_hex)
        computed_dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(computed_dk, expected_dk)
    except Exception:
        return False


_SENSITIVE_USER_FIELDS = frozenset({
    "password_hash",
    "totp_secret_enc",
    "backup_codes_json",
    "totp_last_step",
})


def sanitize_user(user: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if user is None:
        return None
    return {k: v for k, v in user.items() if k not in _SENSITIVE_USER_FIELDS}


def _normalize_instances_input(
    instances: Union[str, Iterable[str], None],
    *,
    default_scope: List[str],
) -> List[str]:
    if instances is None:
        raw_list = list(default_scope)
    elif isinstance(instances, str):
        raw_list = [instances]
    else:
        raw_list = list(instances)

    normalized: List[str] = []
    seen: Set[str] = set()
    for item in raw_list:
        iid = validate_scope_instance_id(item)
        if iid not in seen:
            seen.add(iid)
            normalized.append(iid)

    return ["*"] if "*" in seen else normalized


class RBACManager:
    def __init__(self, db_instance: Optional[Any] = None) -> None:
        self._db_override = db_instance

    def _get_db(self, *, require_ready: bool = False) -> Optional[Any]:
        if self._db_override is not None:
            db_obj = self._db_override
        else:
            from app.core.database import db as db_obj
        if require_ready and not (db_obj._initialized or db_obj.db_path.exists()):
            return None
        return db_obj

    def _attach_user_details(self, db_obj: Any, user: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        safe = sanitize_user(user)
        if safe is None:
            return None
        members = db_obj.list_instance_members(user_id=safe["id"])
        role = db_obj.get_role(safe["role_id"])
        safe["role_name"] = role["name"] if role else safe["role_id"]
        safe["instances"] = ["*"] if safe["is_owner"] else [m["instance_id"] for m in members]
        safe["memberships"] = members
        return safe

    def _check_not_last_active_owner(self, db_obj: Any, user: Dict[str, Any], *, action_desc: str) -> None:
        if user.get("is_owner") and user.get("is_active") and db_obj.count_active_owners() <= 1:
            raise AntiLockoutError(
                f"Operación bloqueada (anti-lockout): no se puede {action_desc} al último usuario owner activo."
            )

    def bootstrap_defaults(self, settings_obj: Any = None) -> Dict[str, Any]:
        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None
        if settings_obj is None:
            from app.config import settings as settings_obj

        roles_created: List[str] = []
        for role_id, spec in SYSTEM_ROLES.items():
            if db_obj.get_role(role_id) is None:
                db_obj.create_role(
                    role_id=spec["id"],
                    name=spec["name"],
                    permissions=spec["permissions"],
                    description=spec["description"],
                    is_system=True,
                )
                roles_created.append(role_id)

        owner_created = False
        owner_synced = False
        owner_user: Optional[Dict[str, Any]] = None

        raw_user = getattr(settings_obj, "panel_user", None) or getattr(settings_obj, "admin_user", None) or "admin"
        raw_pass = getattr(settings_obj, "panel_password", None)
        if raw_pass is None:
            raw_pass = getattr(settings_obj, "admin_password", None)

        try:
            env_username = validate_username(str(raw_user))
        except RBACError:
            env_username = "admin"

        env_pass_str = str(raw_pass or "")
        env_sig = (
            hashlib.sha256(f"env-owner:v1:{env_username}:{env_pass_str}".encode("utf-8")).hexdigest()
            if env_pass_str
            else ""
        )

        if db_obj.count_users() == 0:
            effective_pass = env_pass_str or "adminpassword"
            created = db_obj.create_user(
                username=env_username,
                password_hash=hash_password(effective_pass, validate_length=False),
                role_id="owner",
                display_name="Owner",
                is_owner=True,
                is_active=True,
            )
            db_obj.upsert_instance_member(user_id=created["id"], instance_id="*", role_id="owner", permissions_override=None)
            if env_sig:
                db_obj.set_meta("rbac_last_env_owner_sig", env_sig)
            owner_created = True
            owner_user = self._attach_user_details(db_obj, created)
        elif env_sig:
            last_sig = db_obj.get_meta("rbac_last_env_owner_sig", "")
            if last_sig != env_sig:
                all_users = db_obj.list_users()
                target_owner = db_obj.get_user_by_username(env_username)
                if target_owner is None or not target_owner.get("is_owner"):
                    owners = [u for u in all_users if u.get("is_owner")]
                    owners.sort(key=lambda u: (0 if u.get("is_active") else 1, int(u["id"])))
                    target_owner = owners[0] if owners else None

                if target_owner is not None:
                    new_username = None
                    if str(target_owner["username"]).lower() != env_username:
                        existing_other = db_obj.get_user_by_username(env_username)
                        if existing_other is None or int(existing_other["id"]) == int(target_owner["id"]):
                            new_username = env_username
                    needs_pw_update = not verify_password(env_pass_str, str(target_owner.get("password_hash") or ""))
                    if needs_pw_update or new_username is not None or not target_owner.get("is_active"):
                        updated = db_obj.update_user(
                            int(target_owner["id"]),
                            username=new_username,
                            is_active=True,
                            password_hash=hash_password(env_pass_str, validate_length=False) if needs_pw_update else None,
                            increment_token_version=bool(needs_pw_update or new_username is not None),
                        )
                        owner_synced = True
                        owner_user = self._attach_user_details(db_obj, updated) if updated else None
                db_obj.set_meta("rbac_last_env_owner_sig", env_sig)

        logger.info(
            "[RBAC] bootstrap_defaults: env_user=%r env_pass_len=%d users=%d owner_created=%s owner_synced=%s",
            env_username,
            len(env_pass_str),
            db_obj.count_users(),
            owner_created,
            owner_synced,
        )
        return {
            "roles_created": roles_created,
            "owner_created": owner_created,
            "owner_synced": owner_synced,
            "owner": owner_user,
        }

    def authenticate_user(self, username: str, password: str) -> Optional[Dict[str, Any]]:
        if not isinstance(username, str) or not isinstance(password, str):
            return None
        cleaned_user = username.strip().lower()
        if not cleaned_user or not password:
            return None
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return None
        user = db_obj.get_user_by_username(cleaned_user)
        if not user or not user.get("is_active"):
            return None
        if not verify_password(password, str(user.get("password_hash") or "")):
            return None
        updated = db_obj.update_user(user["id"], last_login_at=_now_iso())
        return self._attach_user_details(db_obj, updated or user)

    def list_roles(self) -> List[Dict[str, Any]]:
        db_obj = self._get_db(require_ready=True)
        return [] if db_obj is None else db_obj.list_roles()

    def get_role(self, role_id: str) -> Optional[Dict[str, Any]]:
        db_obj = self._get_db(require_ready=True)
        return None if db_obj is None else db_obj.get_role(role_id)

    def create_role(
        self,
        name: str,
        permissions: Iterable[str],
        description: str = "",
        role_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not isinstance(name, str) or not name.strip():
            raise RBACError("El nombre del rol es obligatorio.")
        clean_name = name.strip()
        rid = validate_role_id(role_id) if role_id is not None else validate_role_id(_slugify_role_id(clean_name))
        if rid in SYSTEM_ROLES:
            raise RBACError(f"El identificador de rol '{rid}' está reservado para un rol del sistema.")
        validated_perms = validate_permissions(permissions, allow_wildcard=False)

        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None
        if db_obj.get_role(rid) is not None:
            raise RBACError(f"Ya existe un rol con ID '{rid}'.")
        if db_obj.get_role_by_name(clean_name) is not None:
            raise RBACError(f"Ya existe un rol con el nombre '{clean_name}'.")

        return db_obj.create_role(
            role_id=rid,
            name=clean_name,
            permissions=validated_perms,
            description=str(description or "").strip(),
            is_system=False,
        )

    def update_role(
        self,
        role_id: str,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        permissions: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None
        existing = db_obj.get_role(role_id)
        if existing is None:
            raise RBACError(f"Rol no encontrado: '{role_id}'.")
        if existing.get("is_system"):
            raise RBACError(f"El rol del sistema '{existing['id']}' está protegido y no se puede modificar.")

        clean_name: Optional[str] = None
        if name is not None:
            clean_name = str(name).strip()
            if not clean_name:
                raise RBACError("El nombre del rol no puede estar vacío.")
            dup = db_obj.get_role_by_name(clean_name)
            if dup is not None and dup["id"] != existing["id"]:
                raise RBACError(f"Ya existe otro rol con el nombre '{clean_name}'.")

        validated_perms = validate_permissions(permissions, allow_wildcard=False) if permissions is not None else None
        updated = db_obj.update_role(
            existing["id"],
            name=clean_name,
            description=str(description).strip() if description is not None else None,
            permissions=validated_perms,
        )
        assert updated is not None
        return updated

    def delete_role(self, role_id: str) -> bool:
        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None
        existing = db_obj.get_role(role_id)
        if existing is None:
            raise RBACError(f"Rol no encontrado: '{role_id}'.")
        if existing.get("is_system"):
            raise RBACError(f"El rol del sistema '{existing['id']}' no se puede eliminar.")
        refs = db_obj.count_role_references(existing["id"])
        if refs > 0:
            raise RBACError(
                f"No se puede eliminar el rol '{existing['id']}' porque tiene {refs} usuario(s)/membresía(s) asignados."
            )
        return db_obj.delete_role(existing["id"])

    def list_users(self) -> List[Dict[str, Any]]:
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return []
        return [self._attach_user_details(db_obj, u) for u in db_obj.list_users() if u is not None]  # type: ignore[misc]

    def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        db_obj = self._get_db(require_ready=True)
        return None if db_obj is None else self._attach_user_details(db_obj, db_obj.get_user(user_id))

    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        db_obj = self._get_db(require_ready=True)
        return None if db_obj is None else self._attach_user_details(db_obj, db_obj.get_user_by_username(username))

    def create_user(
        self,
        username: str,
        password: str,
        role_id: str,
        *,
        display_name: str = "",
        is_owner: bool = False,
        is_active: bool = True,
        instances: Union[str, Iterable[str], None] = None,
        permissions_override: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        norm_username = validate_username(username)
        pw_hash = hash_password(password, validate_length=True)

        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None
        if db_obj.get_user_by_username(norm_username) is not None:
            raise RBACError(f"El usuario '{norm_username}' ya existe.")

        target_role_id = str(role_id).strip().lower()
        if db_obj.get_role(target_role_id) is None:
            raise RBACError(f"Rol no encontrado: '{role_id}'.")

        effective_is_owner = bool(is_owner or target_role_id == "owner")
        if effective_is_owner:
            target_role_id = "owner"
            validated_override: Optional[List[str]] = None
            scope_list = ["*"]
        else:
            validated_override = (
                validate_permissions(permissions_override, allow_wildcard=False)
                if permissions_override is not None
                else None
            )
            scope_list = _normalize_instances_input(instances, default_scope=["main"])

        created = db_obj.create_user(
            username=norm_username,
            password_hash=pw_hash,
            role_id=target_role_id,
            display_name=str(display_name or norm_username).strip(),
            is_owner=effective_is_owner,
            is_active=bool(is_active),
        )
        members_payload = [
            {"instance_id": iid, "role_id": target_role_id, "permissions_override": validated_override}
            for iid in scope_list
        ]
        db_obj.replace_user_instance_members(created["id"], members_payload)
        result = self._attach_user_details(db_obj, created)
        assert result is not None
        return result

    def update_user(
        self,
        user_id: int,
        *,
        display_name: Optional[str] = None,
        role_id: Optional[str] = None,
        is_owner: Optional[bool] = None,
        is_active: Optional[bool] = None,
        instances: Union[str, Iterable[str], None] = None,
        permissions_override: Any = _UNSET,
    ) -> Dict[str, Any]:
        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None
        existing = db_obj.get_user(user_id)
        if existing is None:
            raise RBACError(f"Usuario no encontrado: {user_id}.")

        new_is_owner = existing["is_owner"] if is_owner is None else bool(is_owner)
        new_is_active = existing["is_active"] if is_active is None else bool(is_active)
        new_role_id = existing["role_id"] if role_id is None else str(role_id).strip().lower()

        if role_id is not None:
            if db_obj.get_role(new_role_id) is None:
                raise RBACError(f"Rol no encontrado: '{role_id}'.")
            if new_role_id == "owner" and is_owner is None:
                new_is_owner = True
            elif existing["is_owner"] and new_role_id != "owner" and is_owner is None:
                new_is_owner = False

        if existing["is_owner"] and existing["is_active"]:
            if not new_is_active:
                self._check_not_last_active_owner(db_obj, existing, action_desc="desactivar")
            if not new_is_owner or new_role_id != "owner":
                self._check_not_last_active_owner(db_obj, existing, action_desc="quitar privilegios de owner")
            if permissions_override is not _UNSET and permissions_override is not None:
                override_set = set(validate_permissions(permissions_override, allow_wildcard=True))
                if WILDCARD_PERMISSION not in override_set and not all(
                    p in override_set for p in LOCKOUT_PROTECTED_PERMISSIONS
                ):
                    self._check_not_last_active_owner(
                        db_obj, existing, action_desc="quitar 'users.manage' o 'roles.manage'"
                    )

        if new_is_owner:
            new_role_id = "owner"

        updated = db_obj.update_user(
            user_id,
            display_name=str(display_name).strip() if display_name is not None else None,
            role_id=new_role_id,
            is_owner=new_is_owner,
            is_active=new_is_active,
            increment_token_version=bool(existing["is_active"] and not new_is_active),
        )
        assert updated is not None

        if instances is not None or permissions_override is not _UNSET or role_id is not None:
            current_members = db_obj.list_instance_members(user_id=user_id)
            if new_is_owner:
                scope_list = ["*"]
                validated_override = None
            else:
                scope_list = (
                    _normalize_instances_input(instances, default_scope=["main"])
                    if instances is not None
                    else ([m["instance_id"] for m in current_members] or ["main"])
                )
                if permissions_override is _UNSET:
                    validated_override = current_members[0]["permissions_override"] if current_members else None
                elif permissions_override is None:
                    validated_override = None
                else:
                    validated_override = validate_permissions(permissions_override, allow_wildcard=False)

            members_payload = [
                {"instance_id": iid, "role_id": new_role_id, "permissions_override": validated_override}
                for iid in scope_list
            ]
            db_obj.replace_user_instance_members(user_id, members_payload)

        result = self._attach_user_details(db_obj, updated)
        assert result is not None
        return result

    def set_user_active(self, user_id: int, is_active: bool) -> Dict[str, Any]:
        return self.update_user(user_id, is_active=bool(is_active))

    def change_user_password(self, user_id: int, new_password: str) -> Dict[str, Any]:
        pw_hash = hash_password(new_password, validate_length=True)
        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None
        if db_obj.get_user(user_id) is None:
            raise RBACError(f"Usuario no encontrado: {user_id}.")
        updated = db_obj.update_user(user_id, password_hash=pw_hash, increment_token_version=True)
        assert updated is not None
        result = self._attach_user_details(db_obj, updated)
        assert result is not None
        return result

    def delete_user(self, user_id: int) -> bool:
        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None
        existing = db_obj.get_user(user_id)
        if existing is None:
            raise RBACError(f"Usuario no encontrado: {user_id}.")
        self._check_not_last_active_owner(db_obj, existing, action_desc="eliminar")
        return db_obj.delete_user(user_id)

    def get_effective_permissions(self, user_id: int, instance_id: str = "main") -> Set[str]:
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return set()
        user = db_obj.get_user(user_id)
        if not user or not user.get("is_active"):
            return set()
        if user.get("is_owner"):
            return {WILDCARD_PERMISSION}
        try:
            clean_iid = validate_scope_instance_id(instance_id)
        except RBACError:
            return set()

        member = db_obj.get_instance_member(user_id, clean_iid)
        if member is None and clean_iid != "*":
            member = db_obj.get_instance_member(user_id, "*")
        if member is None:
            return set()

        override = member.get("permissions_override")
        if override is not None:
            return {p for p in override if p in VALID_PERMISSION_KEYS}

        eff_role_id = member.get("role_id") or user.get("role_id")
        role = db_obj.get_role(eff_role_id) if eff_role_id else None
        if not role:
            return set()
        return {p for p in role.get("permissions", []) if p in VALID_PERMISSION_KEYS or p == WILDCARD_PERMISSION}

    def has_permission(self, user_id: int, permission: str, instance_id: str = "main") -> bool:
        perms = self.get_effective_permissions(user_id, instance_id=instance_id)
        return WILDCARD_PERMISSION in perms or str(permission).strip() in perms

    def get_accessible_instances(self, user_id: int) -> List[str]:
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return []
        user = db_obj.get_user(user_id)
        if not user or not user.get("is_active"):
            return []
        if user.get("is_owner"):
            return ["*"]
        members = db_obj.list_instance_members(user_id=user_id)
        if not members:
            return []
        if any(m["instance_id"] == "*" for m in members):
            return ["*"]
        return sorted({m["instance_id"] for m in members})

    def has_users(self) -> bool:
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return False
        try:
            return db_obj.count_users() > 0
        except Exception:
            return False

    def verify_user_password(self, user_id: int, password: str) -> bool:
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return False
        user = db_obj.get_user(int(user_id))
        if not user or not user.get("is_active"):
            return False
        return verify_password(password, str(user.get("password_hash") or ""))

    def list_roles_with_counts(self) -> List[Dict[str, Any]]:
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return []
        roles = db_obj.list_roles()
        users = db_obj.list_users()
        members = db_obj.list_instance_members()

        users_by_role: Dict[str, Set[int]] = {}
        for u in users:
            rid = str(u.get("role_id") or "")
            if rid:
                users_by_role.setdefault(rid, set()).add(int(u["id"]))
        for m in members:
            rid = str(m.get("role_id") or "")
            if rid:
                users_by_role.setdefault(rid, set()).add(int(m["user_id"]))

        return [{**role, "user_count": len(users_by_role.get(str(role["id"]), set()))} for role in roles]

    def resolve_session_actor(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        if not token or not str(token).strip():
            return None
        from app.core.security import get_session_payload

        payload = get_session_payload(str(token).strip())
        if payload is None:
            return None

        uid = payload.get("uid")
        if uid is not None:
            user = self.get_user(int(uid))
            if not user or not user.get("is_active"):
                return None
            return {"authenticated": True, "legacy_full_access": False, "user": user, "payload": payload}

        if not self.has_users():
            username = str(payload.get("username") or "admin")
            return {
                "authenticated": True,
                "legacy_full_access": True,
                "user": {
                    "id": 0,
                    "username": username,
                    "display_name": username,
                    "role_id": "owner",
                    "role_name": "Owner",
                    "is_owner": True,
                    "is_active": True,
                    "token_version": 1,
                    "instances": ["*"],
                    "memberships": [],
                },
                "payload": payload,
            }
        return None

    def extract_token_from_request(self, request: Any) -> Optional[str]:
        from app.core.security import SESSION_COOKIE_NAME

        token = request.cookies.get(SESSION_COOKIE_NAME)
        if not token:
            auth_header = request.headers.get("Authorization") or ""
            if auth_header.startswith("Bearer "):
                token = auth_header.split(" ", 1)[1].strip()
        return token or None

    def resolve_request_actor(self, request: Any) -> Optional[Dict[str, Any]]:
        state = getattr(request, "state", None)
        if state is not None:
            cached_actor = getattr(state, "rbac_actor", None)
            if isinstance(cached_actor, dict) and cached_actor.get("authenticated"):
                return cached_actor

        token = self.extract_token_from_request(request)
        actor = self.resolve_session_actor(token)
        if actor is not None:
            if state is not None:
                try:
                    state.rbac_actor = actor
                except Exception:
                    pass
            return actor

        from app.core.security import is_auth_bypassed

        if is_auth_bypassed() and not self.has_users():
            from app.config import settings as settings_obj

            legacy_actor = {
                "authenticated": True,
                "legacy_full_access": True,
                "user": {
                    "id": 0,
                    "username": str(getattr(settings_obj, "admin_user", "admin") or "admin"),
                    "display_name": "Admin",
                    "role_id": "owner",
                    "role_name": "Owner",
                    "is_owner": True,
                    "is_active": True,
                    "token_version": 1,
                    "instances": ["*"],
                    "memberships": [],
                },
                "payload": {"username": "admin", "legacy": True},
            }
            if state is not None:
                try:
                    state.rbac_actor = legacy_actor
                except Exception:
                    pass
            return legacy_actor
        return None

    def has_instance_access(self, user_id: int, instance_id: str) -> bool:
        accessible = self.get_accessible_instances(user_id)
        if not accessible:
            return False
        return WILDCARD_PERMISSION in accessible or str(instance_id).strip() in accessible

    def check_grant_permissions_allowed(
        self,
        actor: Dict[str, Any],
        permissions: Iterable[str],
        instance_id: str = "main",
    ) -> Tuple[bool, str]:
        if actor.get("legacy_full_access") or actor.get("user", {}).get("is_owner"):
            return True, ""
        actor_perms = self.get_effective_permissions(int(actor["user"]["id"]), instance_id=instance_id)
        if WILDCARD_PERMISSION in actor_perms:
            return True, ""
        for raw in permissions:
            key = str(raw).strip()
            if key == WILDCARD_PERMISSION:
                return False, "Solo un usuario owner puede otorgar el permiso comodín '*'."
            if key not in actor_perms:
                return False, f"Escalada denegada: no posees el permiso '{key}' para otorgarlo."
        return True, ""

    def check_grant_instances_allowed(
        self,
        actor: Dict[str, Any],
        instances: Union[str, Iterable[str]],
    ) -> Tuple[bool, str]:
        if actor.get("legacy_full_access") or actor.get("user", {}).get("is_owner"):
            return True, ""
        actor_instances = self.get_accessible_instances(int(actor["user"]["id"]))
        if WILDCARD_PERMISSION in actor_instances:
            return True, ""
        target_list = [instances] if isinstance(instances, str) else list(instances)
        actor_set = set(actor_instances)
        for iid in target_list:
            clean = str(iid).strip()
            if clean == WILDCARD_PERMISSION or clean not in actor_set:
                return False, f"Escalada denegada: no tienes acceso a la instancia '{clean}'."
        return True, ""


rbac_manager = RBACManager()


def bootstrap_defaults(settings_obj: Any = None) -> Dict[str, Any]:
    return rbac_manager.bootstrap_defaults(settings_obj=settings_obj)


def authenticate_user(username: str, password: str) -> Optional[Dict[str, Any]]:
    return rbac_manager.authenticate_user(username, password)


def get_effective_permissions(user_id: int, instance_id: str = "main") -> Set[str]:
    return rbac_manager.get_effective_permissions(user_id, instance_id=instance_id)


def has_permission(user_id: int, permission: str, instance_id: str = "main") -> bool:
    return rbac_manager.has_permission(user_id, permission, instance_id=instance_id)


def get_accessible_instances(user_id: int) -> List[str]:
    return rbac_manager.get_accessible_instances(user_id)
