"""Contexto aislado por instancia de servidor Palworld usando ContextVar."""

import contextvars
import re
import threading
from contextvars import ContextVar, Token
from typing import Any, Callable, Optional

DEFAULT_INSTANCE_ID = "main"
INSTANCE_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

current_instance_id: ContextVar[str] = ContextVar(
    "pw_instance_id",
    default=DEFAULT_INSTANCE_ID,
)


def is_valid_instance_id(instance_id: Any) -> bool:
    if not isinstance(instance_id, str):
        return False
    cleaned = instance_id.strip()
    return bool(cleaned and INSTANCE_ID_PATTERN.fullmatch(cleaned))


def validate_instance_id(instance_id: Any) -> str:
    if not isinstance(instance_id, str):
        raise ValueError(f"instance_id inválido (se esperaba str): {instance_id!r}")
    cleaned = instance_id.strip()
    if not cleaned or not INSTANCE_ID_PATTERN.fullmatch(cleaned):
        raise ValueError(
            f"instance_id inválido: {instance_id!r}. "
            "Debe coincidir con ^[a-zA-Z0-9_-]{1,64}$."
        )
    return cleaned


def sanitize_instance_id(
    instance_id: Optional[str],
    default: str = DEFAULT_INSTANCE_ID,
) -> str:
    safe_default = validate_instance_id(default)
    if not isinstance(instance_id, str):
        return safe_default
    cleaned = instance_id.strip()
    if cleaned and INSTANCE_ID_PATTERN.fullmatch(cleaned):
        return cleaned
    return safe_default


def get_current_instance_id() -> str:
    return current_instance_id.get()


def set_current_instance_id(instance_id: str) -> Token[str]:
    cleaned = validate_instance_id(instance_id)
    return current_instance_id.set(cleaned)


def reset_current_instance_id(token: Token[str]) -> None:
    current_instance_id.reset(token)


class _InstanceScope:
    """Context manager síncrono y asíncrono que garantiza reset(token) al salir."""

    __slots__ = ("_instance_id", "_token")

    def __init__(self, instance_id: str) -> None:
        self._instance_id = validate_instance_id(instance_id)
        self._token: Optional[Token[str]] = None

    def __enter__(self) -> str:
        self._token = current_instance_id.set(self._instance_id)
        return self._instance_id

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._token is not None:
            token = self._token
            self._token = None
            reset_current_instance_id(token)

    async def __aenter__(self) -> str:
        return self.__enter__()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.__exit__(exc_type, exc, tb)


def instance_scope(instance_id: str) -> _InstanceScope:
    return _InstanceScope(instance_id)


def run_in_thread_with_context(
    target: Callable[..., Any],
    *args: Any,
    daemon: bool = True,
    name: Optional[str] = None,
    **kwargs: Any,
) -> threading.Thread:
    ctx = contextvars.copy_context()
    thread = threading.Thread(
        target=ctx.run,
        args=(target, *args),
        kwargs=kwargs,
        daemon=daemon,
        name=name,
    )
    thread.start()
    return thread
