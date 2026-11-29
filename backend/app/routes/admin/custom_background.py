from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool

from ...auth import require_admin_mode
from ...models import User
from ...services.custom_background import (
    MAX_WALLPAPER_BYTES,
    build_background_file_response,
    get_active_background_filename,
    get_active_background_path,
    validate_and_store_uploaded_background,
)

router = APIRouter()

_CHUNK_SIZE = 64 * 1024

async def _read_bounded(file: UploadFile, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := await file.read(_CHUNK_SIZE):
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Image exceeds {max_bytes // (1024 * 1024)} MB limit",
            )
        chunks.append(chunk)
    return b"".join(chunks)

@router.post("/custom-background/upload")
async def upload_custom_background(
    file: UploadFile = File(...),
    current_user: User = Depends(require_admin_mode),
):
    """Validate, sanitize, and store a standalone wallpaper image."""
    raw_bytes = await _read_bounded(file, MAX_WALLPAPER_BYTES)
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    try:
        return await run_in_threadpool(validate_and_store_uploaded_background, raw_bytes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.get("/custom-background/file")
async def get_admin_custom_background_file(
    current_user: User = Depends(require_admin_mode),
):
    """Serve the saved uploaded background to authenticated admins (even when disabled)."""
    filename = get_active_background_filename()
    file_path = get_active_background_path()
    if not filename or file_path is None:
        raise HTTPException(status_code=404, detail="Custom background file not found")
    return build_background_file_response(file_path, filename, cache_control="private, no-cache")
