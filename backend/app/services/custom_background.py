import hashlib
import io
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Optional, Set

from fastapi.responses import FileResponse
from PIL import Image, ImageOps

from ..config import settings
from ..utils import image_plugins
from ..utils.logger import logger

MAX_WALLPAPER_BYTES = 25 * 1024 * 1024  # 25 MB
MAX_WALLPAPER_DIMENSION = 16384
MAX_WALLPAPER_PIXELS = 64_000_000
MAX_ANIMATED_FRAMES = 1000

FILENAME_PATTERN = re.compile(r"^bg_[0-9a-f]{16,64}\.(jpg|png|webp|gif|avif)$")
EXT_TO_MIME = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif", ".avif": "image/avif"}
FORMAT_TO_EXT = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif", "AVIF": ".avif"}
EXT_TO_FORMATS = {".jpg": {"JPEG", "MPO"}, ".png": {"PNG"}, ".webp": {"WEBP"}, ".gif": {"GIF"}, ".avif": {"AVIF"}}
CONVERT_TO_WEBP = {"BMP", "TIFF", "HEIF", "JXL"}
ALLOWED_UPLOAD_FORMATS = set(FORMAT_TO_EXT) | CONVERT_TO_WEBP | {"MPO"}
ALLOWED_BG_SIZES = frozenset({"cover", "contain", "tile", "auto"})
_BLOCKED_PREFIXES = (b"<svg", b"<?xml", b"<!doctype", b"<html", b"<script")
_UNSET = object()

def get_custom_backgrounds_dir() -> Path:
    base = Path(getattr(settings, "CUSTOM_BACKGROUNDS_DIR", None) or (settings.DATA_DIR / "custom_backgrounds"))
    base.mkdir(parents=True, exist_ok=True)
    return base

def is_valid_background_filename(filename: Optional[str]) -> bool:
    return isinstance(filename, str) and bool(FILENAME_PATTERN.fullmatch(filename))

def get_background_file_path(filename: Optional[str]) -> Optional[Path]:
    """Resolve a validated wallpaper filename inside CUSTOM_BACKGROUNDS_DIR, rejecting symlinks/traversal."""
    if not is_valid_background_filename(filename):
        return None
    base_dir = get_custom_backgrounds_dir().resolve()
    candidate = base_dir / filename
    try:
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve(strict=True)
        return resolved if resolved.parent == base_dir and resolved.is_file() else None
    except OSError:
        return None

def get_active_background_filename() -> Optional[str]:
    fname = settings.CUSTOM_BACKGROUND.get("uploaded_filename")
    return fname if is_valid_background_filename(fname) else None

def get_active_background_path() -> Optional[Path]:
    return get_background_file_path(get_active_background_filename())

def get_background_version_token(filename: str) -> str:
    return Path(filename).stem[3:15] if is_valid_background_filename(filename) else ""

def get_custom_background_render_url(bg: Optional[dict]) -> Optional[str]:
    """Return a safe CSS background URL for base.html, or None if disabled/missing."""
    if not isinstance(bg, dict) or not bg.get("enabled"):
        return None
    uploaded = bg.get("uploaded_filename")
    if uploaded and get_background_file_path(uploaded) is not None:
        return f"/api/custom-background/file?v={get_background_version_token(uploaded)}"
    media_id = bg.get("media_id")
    if isinstance(media_id, int) and not isinstance(media_id, bool) and media_id > 0:
        return f"/api/media/{media_id}/file"
    return None

def sanitize_custom_background_dict(raw: Any, defaults: Optional[dict] = None) -> dict:
    """Normalize and clamp custom_background settings to prevent invalid or unsafe values."""
    base = dict(defaults or {
        "enabled": False, "media_id": None, "uploaded_filename": None,
        "blur": 10, "brightness": 100, "saturation": 65, "contrast": 100,
        "zoom": 100, "size": "cover", "position_x": 50, "position_y": 50, "opacity": 25,
    })
    if not isinstance(raw, dict):
        return base
    m = {**base, **raw}

    def clamp(val: Any, lo: int, hi: int, fb: int) -> int:
        if isinstance(val, bool):
            return fb
        try:
            return max(lo, min(hi, int(val)))
        except (TypeError, ValueError):
            return fb

    uploaded = m.get("uploaded_filename") if is_valid_background_filename(m.get("uploaded_filename")) else None
    raw_mid = m.get("media_id")
    try:
        media_id = None if (raw_mid is None or isinstance(raw_mid, bool) or int(raw_mid) <= 0) else int(raw_mid)
    except (TypeError, ValueError):
        media_id = None
    if uploaded is not None:
        media_id = None

    size = m.get("size") if isinstance(m.get("size"), str) and m.get("size") in ALLOWED_BG_SIZES else "cover"
    return {
        "enabled": bool(m.get("enabled", False)),
        "media_id": media_id,
        "uploaded_filename": uploaded,
        "blur": clamp(m.get("blur"), 0, 50, 10),
        "brightness": clamp(m.get("brightness"), 0, 200, 100),
        "saturation": clamp(m.get("saturation"), 0, 200, 65),
        "contrast": clamp(m.get("contrast"), 0, 200, 100),
        "zoom": clamp(m.get("zoom"), 10, 500, 100),
        "size": size,
        "position_x": clamp(m.get("position_x"), 0, 100, 50),
        "position_y": clamp(m.get("position_y"), 0, 100, 50),
        "opacity": clamp(m.get("opacity"), 0, 100, 25),
    }

def _validate_image(raw_bytes: bytes, allowed_formats: Set[str]) -> tuple[str, bool]:
    if not raw_bytes:
        raise ValueError("Uploaded file is empty")
    if len(raw_bytes) > MAX_WALLPAPER_BYTES:
        raise ValueError(f"Image exceeds {MAX_WALLPAPER_BYTES // (1024 * 1024)} MB limit")
    head = raw_bytes[:512].lstrip().lower()
    if any(head.startswith(p) for p in _BLOCKED_PREFIXES):
        raise ValueError("Unsupported or unsafe image format")

    old_limit = Image.MAX_IMAGE_PIXELS
    try:
        Image.MAX_IMAGE_PIXELS = MAX_WALLPAPER_PIXELS
        with Image.open(io.BytesIO(raw_bytes)) as img:
            fmt = (img.format or "").upper()
            if fmt not in allowed_formats:
                raise ValueError("Unsupported image format")
            w, h = img.size
            if w <= 0 or h <= 0 or w > MAX_WALLPAPER_DIMENSION or h > MAX_WALLPAPER_DIMENSION or w * h > MAX_WALLPAPER_PIXELS:
                raise ValueError("Image dimensions exceed allowed limits")
            n_frames = getattr(img, "n_frames", 1) or 1
            if n_frames > MAX_ANIMATED_FRAMES:
                raise ValueError("Animated image exceeds frame limit")
            is_animated = bool(getattr(img, "is_animated", False)) and n_frames > 1
            img.verify()

        with Image.open(io.BytesIO(raw_bytes)) as img:
            if is_animated:
                n_frames = getattr(img, "n_frames", 1) or 1
                for idx in sorted({0, n_frames // 2, n_frames - 1}):
                    img.seek(idx)
                    img.load()
            else:
                img.load()
        return fmt, is_animated
    except Image.DecompressionBombError as exc:
        raise ValueError("Image rejected due to excessive pixel dimensions") from exc
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("File is not a valid image") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = old_limit

def _strip_and_encode_static(raw_bytes: bytes, target_format: str) -> bytes:
    """Apply EXIF orientation and re-encode a static image without metadata or trailing polyglot bytes."""
    old_limit = Image.MAX_IMAGE_PIXELS
    try:
        Image.MAX_IMAGE_PIXELS = MAX_WALLPAPER_PIXELS
        with Image.open(io.BytesIO(raw_bytes)) as img:
            try:
                img = ImageOps.exif_transpose(img)
            except Exception:
                img.load()
            w, h = img.size
            if w > MAX_WALLPAPER_DIMENSION or h > MAX_WALLPAPER_DIMENSION or w * h > MAX_WALLPAPER_PIXELS:
                raise ValueError("Image dimensions exceed allowed limits")

            if target_format == "JPEG" and img.mode != "RGB":
                if img.mode in ("RGBA", "LA", "PA"):
                    bg = Image.new("RGB", img.size, (0, 0, 0))
                    rgba = img.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[-1])
                    img = bg
                else:
                    img = img.convert("RGB")
            elif target_format in ("WEBP", "AVIF") and img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA" if ("A" in img.getbands() or img.mode == "P") else "RGB")
            elif target_format == "PNG" and img.mode not in ("RGB", "RGBA", "L", "LA", "P"):
                img = img.convert("RGBA")

            opts = {
                "JPEG": {"quality": 95, "optimize": True, "exif": b""},
                "PNG": {"optimize": True, "compress_level": 6, "pnginfo": None},
                "WEBP": {"quality": 95, "exif": b""},
                "AVIF": {"quality": 90},
                "GIF": {"optimize": True},
            }[target_format]
            buf = io.BytesIO()
            img.save(buf, format=target_format, **opts)
            return buf.getvalue()
    finally:
        Image.MAX_IMAGE_PIXELS = old_limit

def _atomic_write(filename: str, data: bytes) -> Path:
    if not is_valid_background_filename(filename):
        raise ValueError("Invalid background filename")
    base_dir = get_custom_backgrounds_dir().resolve()
    target = (base_dir / filename).resolve()
    if target.parent != base_dir:
        raise ValueError("Illegal background target path")
    tmp = base_dir / f".tmp_{uuid.uuid4().hex}"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return target

def validate_and_store_uploaded_background(raw_bytes: bytes) -> dict:
    """Validate, sanitize, and atomically store an uploaded wallpaper."""
    fmt, is_animated = _validate_image(raw_bytes, ALLOWED_UPLOAD_FORMATS)
    if is_animated and fmt in ("GIF", "WEBP", "AVIF"):
        final_bytes, target_fmt = raw_bytes, fmt
    else:
        target_fmt = "WEBP" if fmt in CONVERT_TO_WEBP else ("JPEG" if fmt == "MPO" else fmt)
        final_bytes = _strip_and_encode_static(raw_bytes, target_fmt)

    if len(final_bytes) > MAX_WALLPAPER_BYTES:
        raise ValueError(f"Processed image exceeds {MAX_WALLPAPER_BYTES // (1024 * 1024)} MB limit")

    digest = hashlib.sha256(final_bytes).hexdigest()
    filename = f"bg_{digest[:32]}{FORMAT_TO_EXT[target_fmt]}"
    if get_background_file_path(filename) is None:
        _atomic_write(filename, final_bytes)

    # Keep only the active saved file (if any) and this newly uploaded file
    cleanup_orphaned_custom_backgrounds(max_age_seconds=0, keep_filenames={filename})
    return {"filename": filename, "size_bytes": len(final_bytes)}

def validate_and_import_background_bytes(
    raw_bytes: bytes,
    target_filename: str,
    *,
    expected_sha256: Optional[str] = None,
) -> str:
    """Validate and atomically import a wallpaper from a backup archive without re-encoding."""
    if not is_valid_background_filename(target_filename):
        raise ValueError(f"Illegal custom background filename: {target_filename!r}")
    if expected_sha256 and hashlib.sha256(raw_bytes).hexdigest().lower() != str(expected_sha256).strip().lower():
        raise ValueError("Backup custom background checksum mismatch")
    expected_formats = EXT_TO_FORMATS.get(Path(target_filename).suffix.lower())
    if not expected_formats:
        raise ValueError("Unsupported custom background extension")
    _validate_image(raw_bytes, expected_formats)
    _atomic_write(target_filename, raw_bytes)
    return target_filename

def cleanup_orphaned_custom_backgrounds(
    active_filename: Any = _UNSET,
    max_age_seconds: int = 0,
    keep_filenames: Optional[Set[str]] = None,
    include_all_tmp: bool = False,
) -> int:
    """Delete unreferenced regular files in CUSTOM_BACKGROUNDS_DIR (skipping symlinks)."""
    base_dir = get_custom_backgrounds_dir()
    if not base_dir.exists():
        return 0

    resolved_active = get_active_background_filename() if active_filename is _UNSET else (
        active_filename if is_valid_background_filename(active_filename) else None
    )
    keep = {n for n in (keep_filenames or ()) if is_valid_background_filename(n)}
    if resolved_active:
        keep.add(resolved_active)

    now = time.time()
    tmp_threshold = 0 if include_all_tmp else max(max_age_seconds, 60)
    deleted = 0
    for entry in base_dir.iterdir():
        if entry.is_symlink() or not entry.is_file() or entry.name in keep:
            continue
        try:
            age = max(0.0, now - entry.stat().st_mtime)
        except OSError:
            continue
        is_tmp = entry.name.startswith(".tmp_") or entry.name.endswith(".tmp")
        if age < (tmp_threshold if is_tmp else max_age_seconds):
            continue
        try:
            entry.unlink()
            deleted += 1
        except OSError as exc:
            logger.error(f"Failed to remove orphaned custom background {entry.name}: {exc}")

    if deleted:
        logger.info(f"Custom background cleanup removed {deleted} orphaned file(s)")
    return deleted

def build_background_file_response(file_path: Path, filename: str, *, cache_control: str) -> FileResponse:
    """Build a hardened FileResponse for serving an uploaded wallpaper image."""
    mime_type = EXT_TO_MIME.get(Path(filename).suffix.lower(), "application/octet-stream")
    return FileResponse(
        path=str(file_path),
        media_type=mime_type,
        headers={
            "Cache-Control": cache_control,
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cross-Origin-Resource-Policy": "same-origin",
            "Content-Disposition": "inline",
        },
    )
