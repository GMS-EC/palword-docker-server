"""Diagnóstico automático de caídas y errores en Pal.log por instancia."""

import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.config import settings
from app.core.instance_context import (
    DEFAULT_INSTANCE_ID,
    get_current_instance_id,
    validate_instance_id,
)
from app.core.instance_registry import instance_registry

MAX_TAIL_BYTES = 128 * 1024
MAX_TAIL_LINES = 200
MAX_EXCERPT_LINES = 18

_SENSITIVE_KV_RE = re.compile(
    r"(?i)(\b(?:AdminPassword|ServerPassword|RCONPassword|Password|Token|Secret|ApiKey|API_KEY|AuthToken|WebhookUrl|Webhook)"
    r"\s*[=:]\s*)([^\s?&\"'`<>]+)"
)
_DISCORD_WEBHOOK_RE = re.compile(
    r"https?://(?:(?:ptb|canary)\.)?(?:discord\.com|discordapp\.com)/api/webhooks/[^\s\"'<>]+",
    re.IGNORECASE,
)
_BEARER_TOKEN_RE = re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._\-]{8,}")

_OOM_PATTERN = re.compile(
    r"(?i)(?:out\s+of\s+memory|ran\s+out\s+of\s+memory\s+allocating|"
    r"fmallocbinned|oom[\s_-]*killer|killed\s+process.*palserver|"
    r"cannot\s+allocate\s+memory|std::bad_alloc|virtualalloc.*failed|"
    r"memory\s+allocation\s+failed|exit\s+code\s+(?:137|-9)|sigkill)"
)
_PORT_IN_USE_PATTERN = re.compile(
    r"(?i)(?:address\s+already\s+in\s+use|eaddrinuse|failed\s+to\s+bind|"
    r"bind\s*\(\s*\)\s*failed|could\s+not\s+bind\s+socket|"
    r"unable\s+to\s+bind.*port|socket\s+bind\s+failed|"
    r"port\s+\d+.*already\s+in\s+use|rcon.*bind.*failed)"
)
_MOD_ERROR_PATTERN = re.compile(
    r"(?i)(?:ue4ss.*(?:error|failed|crash)|palschema.*(?:error|failed)|"
    r"~mods/.*(?:error|corrupt|failed)|\.pak.*(?:corrupt|invalid|failed\s+to\s+mount))"
)
_SAVE_CORRUPTION_PATTERN = re.compile(
    r"(?i)(?:level\.sav.*(?:corrupt|failed|invalid)|\.sav\b.*(?:corrupt|failed\s+to\s+load|invalid|truncated)|"
    r"corrupt(?:ed)?\s+(?:save|world)|failed\s+to\s+load\s+(?:world|save)|"
    r"farchive.*(?:corrupt|bad\s+name\s+index|eof|serialize))"
)
_UNREAL_CRASH_PATTERN = re.compile(
    r"(?i)(?:assertion\s+failed:|fatal\s+error!|lowlevelfatalerror|"
    r"signal\s+11\s+caught|sigsegv|segmentation\s+fault|"
    r"unhandled\s+exception|ensure\s+condition\s+failed|"
    r"palserver.*(?:crash|aborted|terminated\s+abnormally)|callstack:)"
)


class DiagnosticManager:
    def __init__(self, max_tail_bytes: int = MAX_TAIL_BYTES, max_tail_lines: int = MAX_TAIL_LINES) -> None:
        self.max_tail_bytes = max(4096, int(max_tail_bytes))
        self.max_tail_lines = max(20, int(max_tail_lines))

    def _resolve_safe_log_path(
        self, instance_id: Optional[str] = None
    ) -> Tuple[str, Optional[Path], str, bool]:
        raw_id = get_current_instance_id() if instance_id is None else instance_id
        iid = validate_instance_id(raw_id)
        paths = instance_registry.resolve_paths(iid)

        log_path = Path(paths["log_file"])
        saved_root = Path(paths["saved_root"]).resolve()
        allowed_dir = saved_root if iid == DEFAULT_INSTANCE_ID else Path(paths["save_dir"]).resolve()

        if log_path.is_symlink():
            return iid, None, "Pal.log", False
        try:
            parent_dir = log_path.parent
            while True:
                if parent_dir.is_symlink():
                    return iid, None, "Pal.log", False
                if parent_dir.resolve() == allowed_dir or parent_dir == parent_dir.parent:
                    break
                parent_dir = parent_dir.parent
        except Exception:
            return iid, None, "Pal.log", False

        try:
            resolved_log = log_path.resolve(strict=False)
            resolved_log.relative_to(allowed_dir)
        except (ValueError, OSError):
            return iid, None, "Pal.log", False

        try:
            rel_display = resolved_log.relative_to(saved_root).as_posix()
        except ValueError:
            rel_display = resolved_log.name or "Pal.log"
        return iid, resolved_log, rel_display, True

    def _read_bounded_tail(self, path: Path) -> Tuple[str, int]:
        if not path.exists() or not path.is_file() or path.is_symlink():
            return "", 0
        try:
            file_size = path.stat().st_size
            if file_size <= 0:
                return "", 0
            start = max(0, file_size - self.max_tail_bytes)
            with open(path, "rb") as fh:
                fh.seek(start)
                raw = fh.read(self.max_tail_bytes)
            lines = raw.decode("utf-8", errors="replace").splitlines()
            if start > 0 and len(lines) > 1:
                lines = lines[1:]
            tail_lines = lines[-self.max_tail_lines:]
            return "\n".join(tail_lines), len(tail_lines)
        except OSError:
            return "", 0

    def _redact_sensitive(self, text: str) -> str:
        if not text:
            return ""
        sanitized = _DISCORD_WEBHOOK_RE.sub("https://discord.com/api/webhooks/[REDACTED]", text)
        sanitized = _SENSITIVE_KV_RE.sub(r"\1********", sanitized)
        sanitized = _BEARER_TOKEN_RE.sub(r"\1********", sanitized)
        for attr in ("admin_password", "admin_server_password", "server_password", "secret_key"):
            val = getattr(settings, attr, None)
            if isinstance(val, str) and len(val) >= 4:
                sanitized = sanitized.replace(val, "********")
        return sanitized

    def _extract_excerpt(self, text: str, pattern: re.Pattern, max_lines: int = MAX_EXCERPT_LINES) -> str:
        lines = text.splitlines()
        if not lines:
            return ""
        matched_idx: Optional[int] = None
        for idx in range(len(lines) - 1, -1, -1):
            if pattern.search(lines[idx]):
                matched_idx = idx
                break
        if matched_idx is None:
            excerpt = "\n".join(lines[-max_lines:])
        else:
            start = max(0, matched_idx - 3)
            end = min(len(lines), matched_idx + max_lines - 3)
            excerpt = "\n".join(lines[start:end])
        return self._redact_sensitive(excerpt)

    def _build_response(
        self,
        *,
        status: str,
        instance_id: str,
        has_issue: bool,
        category: str,
        severity: str,
        title: str,
        cause: str,
        suggestion: str,
        log_exists: bool,
        log_name: str,
        log_relative_path: str,
        lines_analyzed: int,
        excerpt: str,
        path_safe: bool = True,
    ) -> Dict[str, Any]:
        return {
            "status": status,
            "instance_id": instance_id,
            "has_issue": has_issue,
            "category": category,
            "severity": severity,
            "title": title,
            "cause": cause,
            "suggestion": suggestion,
            "recommendation": suggestion,
            "log_exists": log_exists,
            "log_name": log_name,
            "log_relative_path": log_relative_path,
            "lines_analyzed": lines_analyzed,
            "excerpt": excerpt,
            "path_safe": path_safe,
            "analyzed_at": time.time(),
        }

    def analyze_latest(self, instance_id: Optional[str] = None, *, exit_code: Optional[int] = None) -> Dict[str, Any]:
        iid, resolved_log, rel_path, path_safe = self._resolve_safe_log_path(instance_id)
        if not path_safe or resolved_log is None:
            return self._build_response(
                status="error",
                instance_id=iid,
                has_issue=True,
                category="security",
                severity="critical",
                title="Ruta de log no segura",
                cause="El archivo Pal.log no pasó la validación de seguridad (symlink o traversal).",
                suggestion="Verifique la ubicación del log dentro de Pal/Saved/Logs.",
                log_exists=False,
                log_name="Pal.log",
                log_relative_path="Pal.log",
                lines_analyzed=0,
                excerpt="",
                path_safe=False,
            )

        if not resolved_log.exists():
            return self._build_response(
                status="ok",
                instance_id=iid,
                has_issue=False,
                category="none",
                severity="info",
                title="Sin errores detectados",
                cause="El archivo Pal.log aún no ha sido creado.",
                suggestion="Inicie el servidor para comenzar a generar registros.",
                log_exists=False,
                log_name=resolved_log.name,
                log_relative_path=rel_path,
                lines_analyzed=0,
                excerpt="",
            )

        text, line_count = self._read_bounded_tail(resolved_log)
        checks = (
            (_OOM_PATTERN, "oom", "critical", "Falta de memoria (OOM)", "El servidor se quedó sin memoria RAM.", "Aumente MEM_LIMIT en Docker Compose (recomendado 8G-16G)."),
            (_PORT_IN_USE_PATTERN, "port", "critical", "Puerto en uso", "No se pudo enlazar el puerto de juego, query, RCON o REST API.", "Revise si otro proceso usa los puertos 8211/27015/25575/8212."),
            (_SAVE_CORRUPTION_PATTERN, "save_corrupt", "critical", "Posible corrupción de partida", "Se detectó un error al leer un archivo .sav.", "Restaure un respaldo reciente desde la pestaña Respaldos."),
            (_MOD_ERROR_PATTERN, "mods", "warning", "Error de mod (.pak / UE4SS)", "Se detectó un fallo cargando un mod o extensión UE4SS.", "Desactive temporalmente el último mod añadido y reinicie."),
            (_UNREAL_CRASH_PATTERN, "crash", "critical", "Crash del motor Unreal", "El proceso PalServer registró un fallo crítico o SIGSEGV.", "Revise el extracto del log y verifique archivos con SteamCMD."),
        )

        if exit_code in (137, -9):
            return self._build_response(
                status="warning",
                instance_id=iid,
                has_issue=True,
                category="oom",
                severity="critical",
                title="Proceso terminado forzadamente (SIGKILL / OOM)",
                cause=f"El servidor terminó con código de salida {exit_code}.",
                suggestion="Aumente la memoria asignada al contenedor o revise si fue detenido manualmente.",
                log_exists=True,
                log_name=resolved_log.name,
                log_relative_path=rel_path,
                lines_analyzed=line_count,
                excerpt=self._redact_sensitive("\n".join(text.splitlines()[-MAX_EXCERPT_LINES:])),
            )

        for pattern, cat, sev, title, cause, suggestion in checks:
            if pattern.search(text):
                return self._build_response(
                    status="warning" if sev == "warning" else "error",
                    instance_id=iid,
                    has_issue=True,
                    category=cat,
                    severity=sev,
                    title=title,
                    cause=cause,
                    suggestion=suggestion,
                    log_exists=True,
                    log_name=resolved_log.name,
                    log_relative_path=rel_path,
                    lines_analyzed=line_count,
                    excerpt=self._extract_excerpt(text, pattern),
                )

        return self._build_response(
            status="ok",
            instance_id=iid,
            has_issue=False,
            category="none",
            severity="info",
            title="Sin errores detectados",
            cause="No se encontraron patrones de crash recientes en Pal.log.",
            suggestion="El servidor no reporta incidentes en el último fragmento analizado.",
            log_exists=True,
            log_name=resolved_log.name,
            log_relative_path=rel_path,
            lines_analyzed=line_count,
            excerpt="",
        )


diagnostic_manager = DiagnosticManager()
