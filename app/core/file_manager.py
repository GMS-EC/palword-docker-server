"""Gestor de archivos seguro para Palworld: subida fragmentada 4 MB, ZipSlip/ZipBomb y jobs asíncronos."""

import os
import re
import secrets
import shutil
import stat
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from fastapi import HTTPException, UploadFile

from app.config import settings
from app.core.fs_utils import atomic_write_text
from app.core.instance_context import (
    get_current_instance_id,
    instance_scope,
    run_in_thread_with_context,
    validate_instance_id,
)

PROTECTED_FILES: FrozenSet[str] = frozenset({
    "palworldmanager.db",
    "palworldmanager.db-wal",
    "palworldmanager.db-shm",
    "palworldmanager.db-journal",
    "pal_panel_config.json",
    "pal_players.json",
    "tasks.json",
    "webhooks.json",
    ".env",
    ".secret_key",
    ".pw_state",
})

PROTECTED_DIR_NAMES: FrozenSet[str] = frozenset({".pw_state"})
UPLOAD_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
UPLOAD_PART_PREFIX = ".pw_upload_"

DEFAULT_CHUNK_SIZE_BYTES = 4 * 1024 * 1024
MAX_CHUNK_SIZE_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_EXTRACT_FILES = 20_000
DEFAULT_MAX_EXTRACT_BYTES = 20 * 1024 * 1024 * 1024
DEFAULT_MAX_EXTRACT_RATIO = 100.0
ZIP_RATIO_MIN_UNCOMPRESSED_BYTES = 1024 * 1024


def _merge_ranges(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted(ranges, key=lambda r: (r[0], r[1]))
    merged: List[Tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        ps, pe = merged[-1]
        if start <= pe:
            merged[-1] = (ps, max(pe, end))
        else:
            merged.append((start, end))
    return merged


class FileManager:
    def __init__(self) -> None:
        self._custom_base_dir: Optional[Path] = None
        self._max_chunk_bytes = MAX_CHUNK_SIZE_BYTES
        self._max_extract_files = DEFAULT_MAX_EXTRACT_FILES
        self._max_extract_bytes = DEFAULT_MAX_EXTRACT_BYTES
        self._max_extract_ratio = DEFAULT_MAX_EXTRACT_RATIO
        self._uploads_lock = threading.RLock()
        self._upload_sessions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._jobs_lock = threading.RLock()
        self._jobs: Dict[str, Dict[str, Any]] = {}

    @property
    def base_dir(self) -> Path:
        return self._custom_base_dir if self._custom_base_dir is not None else settings.palworld_data_dir

    @base_dir.setter
    def base_dir(self, value: Optional[Path]) -> None:
        self._custom_base_dir = Path(value) if value is not None else None

    def _resolve_root(self) -> Path:
        if self._custom_base_dir is not None:
            return self._custom_base_dir
        from app.core.instance_registry import instance_registry
        iid = get_current_instance_id()
        registered = instance_registry.list_ids()
        if iid and iid != "main":
            rt = instance_registry.resolve_runtime(iid)
            if rt is None:
                raise HTTPException(status_code=404, detail=f"Instancia no encontrada: {iid}")
            return rt.get_paths()["save_dir"]
        if registered and "main" not in registered:
            raise HTTPException(status_code=404, detail="Instancia 'main' no encontrada.")
        return settings.palworld_data_dir

    def _is_subpath(self, path: Path, parent: Path) -> bool:
        try:
            path.resolve().relative_to(parent.resolve())
            return True
        except (ValueError, AttributeError, OSError):
            return False

    def _is_protected_path(self, path: Path) -> bool:
        parts_low = [p.lower() for p in path.parts]
        if any(p in PROTECTED_DIR_NAMES for p in parts_low):
            return True
        if path.name.lower() in PROTECTED_FILES:
            return True
        try:
            resolved = path.resolve()
            if any(p.lower() in PROTECTED_DIR_NAMES for p in resolved.parts):
                return True
            if resolved.name.lower() in PROTECTED_FILES:
                return True
            state_dir = settings.state_dir.resolve()
            if resolved == state_dir or resolved.is_relative_to(state_dir):
                return True
        except (OSError, ValueError):
            pass
        return False

    def _assert_not_protected(self, path_obj: Any) -> None:
        p = path_obj if isinstance(path_obj, Path) else Path(str(path_obj))
        if self._is_protected_path(p):
            raise HTTPException(status_code=403, detail="Archivo o directorio protegido del panel.")

    def _rel_to_root(self, path: Path) -> str:
        active_root = self._resolve_root()
        for root in (active_root, settings.backups_dir):
            try:
                return str(path.resolve().relative_to(root.resolve())).replace("\\", "/")
            except (ValueError, AttributeError, OSError):
                continue
        return path.name

    def _is_special_root(self, path: Path) -> bool:
        p = path.resolve()
        return p in (self._resolve_root().resolve(), self.base_dir.resolve(), settings.backups_dir.resolve())

    def _resolve_safe_path(self, relative_path: str = "") -> Path:
        clean_rel = (relative_path or "").replace("\\", "/").strip("/")
        if clean_rel in ("data", "palworld", "/data", "/palworld"):
            clean_rel = ""
        elif clean_rel.startswith("data/"):
            clean_rel = clean_rel[len("data/"):].lstrip("/")
        elif clean_rel.startswith("palworld/"):
            clean_rel = clean_rel[len("palworld/"):].lstrip("/")

        if clean_rel == "backups" or clean_rel.startswith("backups/"):
            sub_rel = clean_rel[len("backups"):].lstrip("/")
            from app.core.backup_manager import backup_manager
            from app.core.instance_registry import instance_registry
            iid = get_current_instance_id()
            inst_bdir = backup_manager._resolve_backup_dir(iid)
            if iid == "main" and sub_rel:
                first_seg = sub_rel.split("/", 1)[0]
                if first_seg != "main" and first_seg in set(instance_registry.list_ids()):
                    raise HTTPException(status_code=403, detail="Acceso denegado a respaldos de otra instancia.")
            candidate = inst_bdir / sub_rel
            target = candidate.resolve()
            if not self._is_subpath(target, inst_bdir):
                raise HTTPException(status_code=403, detail="Acceso denegado fuera de la carpeta de respaldos.")
            return target

        active_root = self._resolve_root()
        active_root.mkdir(parents=True, exist_ok=True)
        candidate = active_root / clean_rel
        target = candidate.resolve()
        if not self._is_subpath(target, active_root):
            raise HTTPException(status_code=403, detail="Acceso denegado: intento de salida de directorio.")
        return target

    def list_directory(self, relative_path: str = "") -> Dict[str, Any]:
        safe_path = self._resolve_safe_path(relative_path)
        if not safe_path.exists():
            return {"current_path": relative_path, "items": []}
        if not safe_path.is_dir():
            raise HTTPException(status_code=400, detail="La ruta especificada no es un directorio.")

        items: List[Dict[str, Any]] = []
        if safe_path.resolve() == self._resolve_root().resolve():
            items.append({
                "name": "backups",
                "type": "directory",
                "is_dir": True,
                "size": 0,
                "size_bytes": 0,
                "size_formatted": "-",
                "modified": 0,
                "modified_timestamp": 0,
                "modified_str": "-",
                "extension": "",
                "is_special": True,
                "path": "backups",
            })

        try:
            entries = list(safe_path.iterdir())
        except Exception:
            entries = []

        for entry in entries:
            if entry.name.startswith(UPLOAD_PART_PREFIX) or self._is_protected_path(entry):
                continue
            try:
                stat = entry.stat()
                is_dir = entry.is_dir()
                size_bytes = 0 if is_dir else stat.st_size
                size_str = "-"
                if not is_dir:
                    if size_bytes < 1024:
                        size_str = f"{size_bytes} B"
                    elif size_bytes < 1024 * 1024:
                        size_str = f"{size_bytes / 1024:.1f} KB"
                    elif size_bytes < 1024 * 1024 * 1024:
                        size_str = f"{size_bytes / (1024 * 1024):.1f} MB"
                    else:
                        size_str = f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"
                items.append({
                    "name": entry.name,
                    "type": "directory" if is_dir else "file",
                    "is_dir": is_dir,
                    "size": size_bytes,
                    "size_bytes": size_bytes,
                    "size_formatted": size_str,
                    "modified": int(stat.st_mtime),
                    "modified_timestamp": int(stat.st_mtime),
                    "modified_str": time.strftime("%d/%m/%Y %H:%M", time.localtime(stat.st_mtime)),
                    "extension": "" if is_dir else entry.suffix.lstrip(".").lower(),
                    "is_special": False,
                    "path": self._rel_to_root(entry),
                })
            except Exception:
                continue

        items.sort(key=lambda x: (0 if x.get("is_dir") else 1, x.get("name", "").lower()))
        return {"current_path": (relative_path or "").replace("\\", "/"), "items": items}

    def read_file(self, relative_path: str) -> Dict[str, Any]:
        safe_path = self._resolve_safe_path(relative_path)
        self._assert_not_protected(safe_path)
        if not safe_path.exists() or not safe_path.is_file():
            raise HTTPException(status_code=404, detail="Archivo no encontrado.")
        size = safe_path.stat().st_size
        if size > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="El archivo excede el máximo editable (5 MB).")
        with open(safe_path, "rb") as fh:
            sample = fh.read(8192)
        if b"\x00" in sample:
            raise HTTPException(status_code=400, detail="Archivo binario no editable como texto.")
        return {
            "success": True,
            "path": relative_path,
            "name": safe_path.name,
            "content": safe_path.read_text(encoding="utf-8", errors="replace"),
            "size": size,
        }

    def write_file(self, relative_path: str, content: str) -> Dict[str, Any]:
        safe_path = self._resolve_safe_path(relative_path)
        self._assert_not_protected(safe_path)
        if safe_path.is_dir():
            raise HTTPException(status_code=400, detail="La ruta es un directorio.")
        atomic_write_text(safe_path, content)
        return {"success": True, "message": "Archivo guardado exitosamente.", "path": relative_path}

    def create_folder(self, relative_path: str) -> Dict[str, Any]:
        safe_path = self._resolve_safe_path(relative_path)
        self._assert_not_protected(safe_path)
        if safe_path.exists():
            raise HTTPException(status_code=400, detail="La carpeta ya existe.")
        safe_path.mkdir(parents=True, exist_ok=True)
        return {"success": True, "message": "Carpeta creada exitosamente."}

    def create_file(self, relative_path: str) -> Dict[str, Any]:
        safe_path = self._resolve_safe_path(relative_path)
        self._assert_not_protected(safe_path)
        if safe_path.exists():
            raise HTTPException(status_code=400, detail="El archivo ya existe.")
        safe_path.parent.mkdir(parents=True, exist_ok=True)
        safe_path.touch()
        return {"success": True, "message": "Archivo creado exitosamente."}

    def delete_item(self, relative_path: str) -> Dict[str, Any]:
        safe_path = self._resolve_safe_path(relative_path)
        self._assert_not_protected(safe_path)
        if self._is_special_root(safe_path):
            raise HTTPException(status_code=400, detail="No se permite eliminar directorios raíz.")
        if not safe_path.exists():
            raise HTTPException(status_code=404, detail="El elemento no existe.")
        if safe_path.is_dir():
            shutil.rmtree(safe_path)
        else:
            safe_path.unlink()
        return {"success": True, "message": "Elemento eliminado correctamente."}

    def rename_item(self, relative_path: str, new_name: str) -> Dict[str, Any]:
        clean_new = new_name.replace("/", "").replace("\\", "").strip()
        if not clean_new or clean_new in (".", ".."):
            raise HTTPException(status_code=400, detail="Nombre inválido.")
        if clean_new.lower() in PROTECTED_FILES:
            raise HTTPException(status_code=403, detail="Nombre de archivo reservado.")
        safe_path = self._resolve_safe_path(relative_path)
        self._assert_not_protected(safe_path)
        if self._is_special_root(safe_path):
            raise HTTPException(status_code=400, detail="No se permite renombrar directorios raíz.")
        dest = safe_path.parent / clean_new
        self._assert_not_protected(dest)
        if dest.exists():
            raise HTTPException(status_code=400, detail="Ya existe un elemento con ese nombre.")
        safe_path.rename(dest)
        return {"success": True, "message": "Elemento renombrado exitosamente."}

    def duplicate_item(self, relative_path: str) -> Dict[str, Any]:
        safe_path = self._resolve_safe_path(relative_path)
        self._assert_not_protected(safe_path)
        if self._is_special_root(safe_path):
            raise HTTPException(status_code=400, detail="No se permite duplicar directorios raíz.")
        if not safe_path.exists():
            raise HTTPException(status_code=404, detail="Elemento no encontrado.")
        if safe_path.is_symlink():
            raise HTTPException(status_code=403, detail="No se permite duplicar enlaces simbólicos.")
        allowed, used, quota = settings.check_disk_quota(0)
        if not allowed:
            raise HTTPException(status_code=507, detail=f"Cuota de disco excedida ({used}/{quota} bytes).")
        dest = safe_path.parent / f"{safe_path.stem}_copia{safe_path.suffix}"
        count = 1
        while dest.exists():
            count += 1
            dest = safe_path.parent / f"{safe_path.stem}_copia_{count}{safe_path.suffix}"
        if safe_path.is_dir():
            shutil.copytree(safe_path, dest, symlinks=True, ignore=lambda d, names: [n for n in names if (Path(d) / n).is_symlink()])
        else:
            shutil.copy2(safe_path, dest, follow_symlinks=False)
        settings.invalidate_disk_usage_cache()
        return {"success": True, "message": f"Duplicado creado: {dest.name}"}

    def resolve_download(self, relative_path: str) -> Path:
        safe_path = self._resolve_safe_path(relative_path)
        self._assert_not_protected(safe_path)
        if not safe_path.exists() or not safe_path.is_file():
            raise HTTPException(status_code=404, detail="Archivo no encontrado.")
        return safe_path

    async def save_upload(self, relative_dir: str, file: UploadFile) -> Dict[str, Any]:
        dest_dir = self._resolve_safe_path(relative_dir)
        if not dest_dir.is_dir():
            raise HTTPException(status_code=400, detail="La ruta de destino no es un directorio.")
        filename = Path(file.filename or "uploaded_file").name
        dest = dest_dir / filename
        self._assert_not_protected(dest)
        allowed, used, quota = settings.check_disk_quota(0)
        if not allowed:
            raise HTTPException(status_code=507, detail=f"Cuota de disco excedida ({used}/{quota} bytes).")
        written = 0
        try:
            with open(dest, "wb") as buf:
                while chunk := await file.read(1024 * 1024):
                    written += len(chunk)
                    allowed, used, quota = settings.check_disk_quota(written)
                    if not allowed:
                        raise HTTPException(status_code=507, detail=f"Cuota de disco excedida ({used}/{quota} bytes).")
                    buf.write(chunk)
        except HTTPException:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        settings.invalidate_disk_usage_cache()
        return {"success": True, "message": f"Archivo '{filename}' subido exitosamente."}

    def _cleanup_stale_uploads(self, max_age_seconds: int = 7200) -> None:
        now = time.time()
        stale_keys = []
        with self._uploads_lock:
            for key, sess in self._upload_sessions.items():
                if (now - float(sess.get("created_at") or 0)) > max_age_seconds:
                    stale_keys.append(key)
            for key in stale_keys:
                sess = self._upload_sessions.pop(key, None)
                if sess and sess.get("part_path"):
                    try:
                        Path(sess["part_path"]).unlink(missing_ok=True)
                    except OSError:
                        pass

    # Subida fragmentada idempotente (4 MB nominal, máx. 8 MB por chunk)
    def init_chunked_upload(self, relative_dir: str, filename: str, total_size: int) -> Dict[str, Any]:
        self._cleanup_stale_uploads()
        dest_dir = self._resolve_safe_path(relative_dir)
        if not dest_dir.is_dir():
            raise HTTPException(status_code=400, detail="La ruta de destino no es un directorio.")
        clean_name = Path(filename or "").name.strip()
        if not clean_name or clean_name in (".", "..") or "/" in clean_name or "\\" in clean_name:
            raise HTTPException(status_code=400, detail="Nombre de archivo inválido.")
        dest_path = dest_dir / clean_name
        self._assert_not_protected(dest_path)
        size = int(total_size)
        if size < 0:
            raise HTTPException(status_code=400, detail="total_size inválido.")
        with self._uploads_lock:
            reserved = sum(int(s.get("total_size") or 0) for s in self._upload_sessions.values())
        allowed, used, quota = settings.check_disk_quota(reserved + size)
        if not allowed:
            raise HTTPException(status_code=507, detail=f"Cuota de disco excedida ({used}/{quota} bytes).")

        iid = validate_instance_id(get_current_instance_id())
        upload_id = secrets.token_hex(12)
        part_path = dest_dir / f"{UPLOAD_PART_PREFIX}{upload_id}.part"
        part_path.touch()

        with self._uploads_lock:
            self._upload_sessions[(iid, upload_id)] = {
                "instance_id": iid,
                "upload_id": upload_id,
                "dest_path": dest_path,
                "part_path": part_path,
                "filename": clean_name,
                "total_size": size,
                "ranges": [],
                "created_at": time.time(),
            }
        return {
            "upload_id": upload_id,
            "filename": clean_name,
            "total_size": size,
            "chunk_size": DEFAULT_CHUNK_SIZE_BYTES,
        }

    def write_upload_chunk(self, upload_id: str, offset: int, data: bytes) -> Dict[str, Any]:
        if not UPLOAD_ID_PATTERN.fullmatch(str(upload_id or "")):
            raise HTTPException(status_code=400, detail="upload_id inválido.")
        if len(data) > self._max_chunk_bytes:
            raise HTTPException(status_code=413, detail="Fragmento excede el tamaño máximo permitido (8 MB).")
        if offset < 0:
            raise HTTPException(status_code=400, detail="offset inválido.")

        iid = validate_instance_id(get_current_instance_id())
        with self._uploads_lock:
            session = self._upload_sessions.get((iid, upload_id))
            if not session:
                raise HTTPException(status_code=404, detail="Sesión de subida no encontrada.")
            end_pos = offset + len(data)
            if end_pos > session["total_size"]:
                raise HTTPException(status_code=400, detail="El fragmento excede total_size.")

            allowed, used, quota = settings.check_disk_quota(len(data))
            if not allowed:
                raise HTTPException(status_code=507, detail=f"Cuota de disco excedida ({used}/{quota} bytes).")
            with open(session["part_path"], "r+b") as fh:
                fh.seek(offset)
                fh.write(data)
            settings.invalidate_disk_usage_cache()
            session["ranges"] = _merge_ranges(session["ranges"] + [(offset, end_pos)])
            received = sum(e - s for s, e in session["ranges"])
            complete = (received == session["total_size"])
            return {
                "upload_id": upload_id,
                "received_bytes": received,
                "total_size": session["total_size"],
                "complete": complete,
            }

    def complete_chunked_upload(self, upload_id: str) -> Dict[str, Any]:
        iid = validate_instance_id(get_current_instance_id())
        with self._uploads_lock:
            session = self._upload_sessions.get((iid, upload_id))
            if not session:
                raise HTTPException(status_code=404, detail="Sesión de subida no encontrada.")
            received = sum(e - s for s, e in session["ranges"])
            if received != session["total_size"]:
                raise HTTPException(
                    status_code=400,
                    detail=f"Subida incompleta: {received}/{session['total_size']} bytes.",
                )
            os.replace(session["part_path"], session["dest_path"])
            self._upload_sessions.pop((iid, upload_id), None)
            return {
                "success": True,
                "filename": session["filename"],
                "path": self._rel_to_root(session["dest_path"]),
                "size": session["total_size"],
            }

    def cancel_chunked_upload(self, upload_id: str) -> Dict[str, Any]:
        iid = validate_instance_id(get_current_instance_id())
        with self._uploads_lock:
            session = self._upload_sessions.pop((iid, upload_id), None)
            if session and session["part_path"].exists():
                try:
                    session["part_path"].unlink()
                except OSError:
                    pass
        return {"success": True}

    # Compresión / extracción segura (ZipSlip + ZipBomb)
    def compress_item(self, relative_path: str) -> Dict[str, Any]:
        safe_path = self._resolve_safe_path(relative_path)
        self._assert_not_protected(safe_path)
        if not safe_path.exists():
            raise HTTPException(status_code=404, detail="Elemento no encontrado.")
        active_root = self._resolve_root()
        allowed, used, quota = settings.check_disk_quota(0)
        if not allowed:
            raise HTTPException(status_code=507, detail=f"Cuota de disco excedida ({used}/{quota} bytes).")
        zip_name = f"{safe_path.name}.zip"
        dest_zip = safe_path.parent / zip_name
        with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            if safe_path.is_file():
                if not safe_path.is_symlink() and self._is_subpath(safe_path.resolve(), active_root):
                    zf.write(safe_path, arcname=safe_path.name)
            else:
                for root, _, files in os.walk(safe_path, followlinks=False):
                    for fn in files:
                        full = Path(root) / fn
                        if not full.is_symlink() and self._is_subpath(full.resolve(), active_root) and not self._is_protected_path(full):
                            zf.write(full, arcname=str(full.relative_to(safe_path.parent)).replace("\\", "/"))
        settings.invalidate_disk_usage_cache()
        return {"success": True, "message": f"Comprimido creado: {zip_name}", "path": self._rel_to_root(dest_zip)}

    def extract_zip(self, relative_path: str, target_relative: str = "") -> Dict[str, Any]:
        zip_path = self._resolve_safe_path(relative_path)
        self._assert_not_protected(zip_path)
        if not zip_path.is_file() or not zipfile.is_zipfile(zip_path):
            raise HTTPException(status_code=400, detail="El archivo no es un ZIP válido.")
        target_dir = self._resolve_safe_path(target_relative or str(Path(relative_path).parent))
        target_dir.mkdir(parents=True, exist_ok=True)
        allowed, used, quota = settings.check_disk_quota(0)
        if not allowed:
            raise HTTPException(status_code=507, detail=f"Cuota de disco excedida ({used}/{quota} bytes).")

        total_extracted = 0
        created_files: List[Path] = []
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > self._max_extract_files:
                    raise HTTPException(status_code=400, detail="El archivo ZIP contiene demasiados archivos.")
                for info in infos:
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == stat.S_IFLNK:
                        raise HTTPException(status_code=400, detail="Enlaces simbólicos no permitidos en el archivo ZIP.")
                    extracted = (target_dir / info.filename).resolve()
                    if not self._is_subpath(extracted, target_dir):
                        raise HTTPException(status_code=400, detail="Zip Slip detectado en el archivo ZIP.")
                    self._assert_not_protected(extracted)
                    if info.is_dir():
                        extracted.mkdir(parents=True, exist_ok=True)
                        continue
                    extracted.parent.mkdir(parents=True, exist_ok=True)
                    entry_written = 0
                    with zf.open(info, "r") as src, open(extracted, "wb") as dst:
                        created_files.append(extracted)
                        while True:
                            chunk = src.read(65536)
                            if not chunk:
                                break
                            entry_written += len(chunk)
                            total_extracted += len(chunk)
                            if total_extracted > self._max_extract_bytes:
                                raise HTTPException(status_code=400, detail="El archivo ZIP excede el tamaño máximo permitido.")
                            if entry_written >= ZIP_RATIO_MIN_UNCOMPRESSED_BYTES and info.compress_size > 0:
                                if (entry_written / info.compress_size) > self._max_extract_ratio:
                                    raise HTTPException(status_code=400, detail="Posible Zip Bomb detectada.")
                            allowed, used, quota = settings.check_disk_quota(total_extracted)
                            if not allowed:
                                raise HTTPException(status_code=507, detail=f"Cuota de disco excedida ({used}/{quota} bytes).")
                            dst.write(chunk)
                    if entry_written >= ZIP_RATIO_MIN_UNCOMPRESSED_BYTES and info.compress_size == 0:
                        raise HTTPException(status_code=400, detail="Posible Zip Bomb detectada.")
        except HTTPException:
            for fp in created_files:
                try:
                    fp.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        settings.invalidate_disk_usage_cache()
        return {"success": True, "message": f"Archivo '{zip_path.name}' descomprimido exitosamente."}

    def bulk_delete(self, paths: List[str]) -> Dict[str, Any]:
        deleted, errors = [], []
        for p in paths:
            try:
                target = self._resolve_safe_path(p)
                if not target.exists() or self._is_special_root(target):
                    continue
                self._assert_not_protected(target)
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
                deleted.append(p)
            except Exception as exc:
                errors.append({"path": p, "error": str(exc)})
        return {"status": "ok", "deleted": deleted, "errors": errors, "count": len(deleted), "deleted_count": len(deleted)}

    def bulk_compress(self, paths: List[str], target_dir: str = "", archive_name: str = "") -> Dict[str, Any]:
        active_root = self._resolve_root()
        dest_dir = self._resolve_safe_path(target_dir)
        if not dest_dir.exists() or not dest_dir.is_dir():
            dest_dir = active_root
        allowed, used, quota = settings.check_disk_quota(0)
        if not allowed:
            raise HTTPException(status_code=507, detail=f"Cuota de disco excedida ({used}/{quota} bytes).")
        raw_name = (archive_name or "").strip()
        if not raw_name or "/" in raw_name or "\\" in raw_name:
            raw_name = f"archive_{int(time.time())}.zip"
        if not raw_name.lower().endswith(".zip"):
            raw_name += ".zip"
        dest_zip = dest_dir / raw_name
        if dest_zip.exists():
            dest_zip = dest_dir / f"{dest_zip.stem}_{int(time.time())}.zip"

        with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in paths:
                target = self._resolve_safe_path(p)
                if not target.exists() or target.is_symlink() or self._is_special_root(target) or self._is_protected_path(target):
                    continue
                if target.is_file():
                    if self._is_subpath(target.resolve(), active_root):
                        zf.write(target, arcname=target.name)
                else:
                    for root, _, files in os.walk(target, followlinks=False):
                        for fn in files:
                            fp = Path(root) / fn
                            if not fp.is_symlink() and self._is_subpath(fp.resolve(), active_root) and not self._is_protected_path(fp):
                                zf.write(fp, arcname=str(Path(target.name) / fp.relative_to(target)).replace("\\", "/"))
        return {"status": "compressed", "archive_name": dest_zip.name, "path": self._rel_to_root(dest_zip)}

    # Trabajos asíncronos (jobs/status) con reconexión tras recarga
    def get_job_status(self, instance_id: Optional[str] = None) -> Dict[str, Any]:
        iid = validate_instance_id(instance_id or get_current_instance_id())
        with self._jobs_lock:
            job = self._jobs.get(iid)
            return dict(job) if job else {"status": "idle", "instance_id": iid}

    def start_async_job(self, kind: str, fn, *args, **kwargs) -> Dict[str, Any]:
        iid = validate_instance_id(get_current_instance_id())
        job_id = secrets.token_hex(8)
        job_rec: Dict[str, Any] = {
            "job_id": job_id,
            "instance_id": iid,
            "kind": kind,
            "status": "running",
            "started_at": time.time(),
            "finished_at": None,
            "result": None,
            "error": None,
        }
        with self._jobs_lock:
            self._jobs[iid] = job_rec

        def _runner() -> None:
            try:
                with instance_scope(iid):
                    res = fn(*args, **kwargs)
                with self._jobs_lock:
                    self._jobs[iid].update({"status": "completed", "finished_at": time.time(), "result": res})
            except Exception as exc:
                detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
                with self._jobs_lock:
                    self._jobs[iid].update({"status": "failed", "finished_at": time.time(), "error": detail})

        run_in_thread_with_context(_runner, daemon=True, name=f"pw-file-job-{job_id}")
        return dict(job_rec)


file_manager = FileManager()
