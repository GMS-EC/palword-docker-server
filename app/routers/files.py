"""Router del administrador de archivos (subida fragmentada 4 MB y trabajos asíncronos)."""

import asyncio
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.core.activity_manager import activity_manager
from app.core.file_manager import file_manager
from app.core.security import require_auth

router = APIRouter(prefix="/api/files", tags=["files"], dependencies=[Depends(require_auth)])


class FileSaveRequest(BaseModel):
    path: str
    content: str


class PathRequest(BaseModel):
    path: str


class FileRenameRequest(BaseModel):
    path: str
    new_name: str


class FileBulkDeleteRequest(BaseModel):
    paths: List[str]


class FileBulkCompressRequest(BaseModel):
    paths: List[str]
    target_dir: Optional[str] = ""
    archive_name: Optional[str] = ""


class UnzipRequest(BaseModel):
    path: str
    target_dir: Optional[str] = ""


class UploadInitRequest(BaseModel):
    path: str = ""
    filename: str
    total_size: int


class UploadCompleteRequest(BaseModel):
    upload_id: str


@router.get("/list")
async def file_list(path: str = Query("")):
    return await asyncio.to_thread(file_manager.list_directory, path)


@router.get("/content")
async def file_content(path: str = Query(...)):
    return await asyncio.to_thread(file_manager.read_file, path)


@router.post("/save")
async def file_save(req: FileSaveRequest):
    res = await asyncio.to_thread(file_manager.write_file, req.path, req.content)
    activity_manager.log("Archivos", f"Archivo guardado: {req.path}")
    return res


@router.post("/folder")
async def file_folder(req: PathRequest):
    res = await asyncio.to_thread(file_manager.create_folder, req.path)
    activity_manager.log("Archivos", f"Carpeta creada: {req.path}")
    return res


@router.post("/create")
async def file_create(req: PathRequest):
    res = await asyncio.to_thread(file_manager.create_file, req.path)
    activity_manager.log("Archivos", f"Archivo creado: {req.path}")
    return res


@router.delete("/delete")
async def file_delete(path: str = Query(...)):
    res = await asyncio.to_thread(file_manager.delete_item, path)
    activity_manager.log("Archivos", f"Elemento eliminado: {path}")
    return res


@router.post("/rename")
async def file_rename(req: FileRenameRequest):
    res = await asyncio.to_thread(file_manager.rename_item, req.path, req.new_name)
    activity_manager.log("Archivos", f"Elemento renombrado a {req.new_name}")
    return res


@router.post("/duplicate")
async def file_duplicate(req: PathRequest):
    res = await asyncio.to_thread(file_manager.duplicate_item, req.path)
    activity_manager.log("Archivos", f"Elemento duplicado: {req.path}")
    return res


@router.post("/upload")
async def file_upload(path: str = Form(""), file: UploadFile = File(...)):
    res = await file_manager.save_upload(path, file)
    activity_manager.log("Archivos", f"Archivo subido: {file.filename}")
    return res


@router.post("/upload/init")
async def file_upload_init(req: UploadInitRequest):
    return await asyncio.to_thread(file_manager.init_chunked_upload, req.path, req.filename, req.total_size)


@router.post("/upload/chunk")
async def file_upload_chunk(request: Request, upload_id: str = Query(...), offset: int = Query(...)):
    chunks = bytearray()
    max_bytes = file_manager._max_chunk_bytes
    async for part in request.stream():
        if not part:
            continue
        if len(chunks) + len(part) > max_bytes:
            raise HTTPException(status_code=413, detail="Fragmento excede el tamaño máximo permitido (8 MB).")
        chunks.extend(part)
    return await asyncio.to_thread(file_manager.write_upload_chunk, upload_id, offset, bytes(chunks))


@router.post("/upload/complete")
async def file_upload_complete(req: UploadCompleteRequest):
    res = await asyncio.to_thread(file_manager.complete_chunked_upload, req.upload_id)
    activity_manager.log("Archivos", f"Archivo fragmentado completado: {res.get('filename')}")
    return res


@router.delete("/upload/{upload_id}")
async def file_upload_cancel(upload_id: str):
    return await asyncio.to_thread(file_manager.cancel_chunked_upload, upload_id)


@router.post("/compress")
async def file_compress(req: PathRequest):
    res = await asyncio.to_thread(file_manager.compress_item, req.path)
    activity_manager.log("Archivos", f"Elemento comprimido: {req.path}")
    return res


@router.post("/unzip")
async def file_unzip(req: UnzipRequest):
    res = await asyncio.to_thread(file_manager.extract_zip, req.path, req.target_dir or "")
    activity_manager.log("Archivos", f"Archivo extraído: {req.path}")
    return res


@router.post("/jobs/compress")
async def file_job_compress(req: PathRequest):
    return file_manager.start_async_job("compress", file_manager.compress_item, req.path)


@router.post("/jobs/unzip")
async def file_job_unzip(req: UnzipRequest):
    return file_manager.start_async_job("unzip", file_manager.extract_zip, req.path, req.target_dir or "")


@router.get("/jobs/status")
async def file_job_status():
    return file_manager.get_job_status()


@router.post("/bulk-delete")
async def file_bulk_delete(req: FileBulkDeleteRequest):
    res = await asyncio.to_thread(file_manager.bulk_delete, req.paths)
    activity_manager.log("Archivos", f"Eliminación múltiple de {len(req.paths)} elementos")
    return res


@router.post("/bulk-compress")
async def file_bulk_compress(req: FileBulkCompressRequest):
    res = await asyncio.to_thread(
        file_manager.bulk_compress, req.paths, req.target_dir or "", req.archive_name or ""
    )
    activity_manager.log("Archivos", f"Compresión múltiple de {len(req.paths)} elementos")
    return res


@router.get("/download")
async def file_download(path: str = Query(...)):
    safe_path = file_manager.resolve_download(path)
    return FileResponse(str(safe_path), filename=safe_path.name, media_type="application/octet-stream")
