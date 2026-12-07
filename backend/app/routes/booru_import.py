import tempfile
from pathlib import Path
from typing import Optional

import requests
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..auth import require_admin_mode
from ..config import settings
from ..utils.request_helpers import safe_error_detail
from ..database import get_db
from ..enums import RatingEnum
from ..models import Media, User
from ..services import near_duplicates
from ..services.booru import (BooruAuthenticationError, BooruNotFoundError,
                              BooruPost, BooruRateLimitError, get_client_for_url,
                              get_user_agent_for_url)
from ..utils.album_utils import set_media_albums
from ..utils.cache import (invalidate_media_cache, invalidate_tag_cache)
from ..utils.logger import logger
from ..utils.media_helpers import get_unique_filename
from ..utils.media_processor import calculate_file_hash, process_media_file
from ..utils.perceptual_hash import phash_to_hex
from ..utils.thumbnail_generator import generate_thumbnail, THUMBNAIL_EXT
from ..utils.url_fetch import UrlFetchError, safe_request
from ..utils.url_security import UrlValidationError, validate_url_not_ssrf
from ..utils.tag_utils import get_escalated_rating
from .media import (
    apply_media_tag_implications,
    get_or_create_tags_with_implications,
    update_tag_counts,
)

router = APIRouter(prefix="/api/booru-import", tags=["booru-import"])

class FetchRequest(BaseModel):
    url: str

class ImportRequest(BaseModel):
    url: str
    rating: Optional[str] = None
    tags: Optional[list[str]] = None
    source: Optional[str] = None
    description: Optional[str] = None
    album_ids: Optional[list[int]] = None
    auto_create_tags: bool = False
    category_hints: Optional[dict[str, str]] = None

def _enrich_post_tags_with_db_categories(post: BooruPost, db: Session):
    """
    Enrich, deduplicate, resolve aliases, and apply implications on a fetched post's tag list.
    This mutates post.tags so that what the caller sees is already normalised.
    """
    if not post.tags:
        return

    from ..utils.tag_utils import enrich_and_resolve_tags
    post.tags = enrich_and_resolve_tags(db, post.tags, dry_run=True)

@router.post("/fetch")
async def fetch_booru_post(
    req: FetchRequest,
    current_user: User = Depends(require_admin_mode),
    db: Session = Depends(get_db),
):
    """
    Fetch metadata from a booru post URL.
    
    Returns post data (tags with categories, rating, source, file URLs)
    without downloading the media file.
    """
    client = get_client_for_url(req.url, db=db)
    if not client:
        raise HTTPException(
            status_code=400,
            detail="admin.media_management.booru_import.error_unsupported_url"
        )

    try:
        post = client.fetch_post_by_url(req.url)
        _enrich_post_tags_with_db_categories(post, db)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=safe_error_detail("Invalid request", e))
    except BooruAuthenticationError:
        raise HTTPException(status_code=403, detail="admin.media_management.booru_import.error_access_denied_403")
    except BooruNotFoundError:
        raise HTTPException(status_code=404, detail="admin.media_management.booru_import.error_post_not_found")
    except BooruRateLimitError as e:
        raise HTTPException(status_code=429, detail=f"admin.media_management.booru_import.error_booru_api:::{safe_error_detail('Rate limited', e)}")
    except requests.HTTPError as e:
        if e.response.status_code in (401, 403):
            raise HTTPException(status_code=403, detail="admin.media_management.booru_import.error_access_denied_403")
        if e.response.status_code == 404:
            raise HTTPException(status_code=404, detail="admin.media_management.booru_import.error_post_not_found")
        raise HTTPException(status_code=502, detail=f"admin.media_management.booru_import.error_booru_api:::{safe_error_detail('API error', e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"admin.media_management.booru_import.error_fetch_failed:::{safe_error_detail('Fetch failed', e)}")

    return {
        "id": post.id,
        "tags": [
            {
                "id": getattr(t, "id", None),
                "name": t.name,
                "category": t.category,
                "is_new": getattr(t, "is_new", True),
                "rating": getattr(t, "rating", "none") or "none"
            }
            for t in post.tags
        ],
        "rating": post.rating,
        "source": post.source,
        "file_url": post.file_url,
        "preview_url": post.preview_url,
        "filename": post.filename,
        "width": post.width,
        "height": post.height,
        "file_size": post.file_size,
        "score": post.score,
        "booru_url": post.booru_url,
        "description": post.description,
        "uploaded_at": post.uploaded_at,
    }

@router.post("/download")
async def download_and_import(
    req: ImportRequest,
    current_user: User = Depends(require_admin_mode),
    db: Session = Depends(get_db),
):
    """
    Download media from a booru and import it into the library.
    
    Fetches the post metadata, downloads the media file, and processes
    it through the standard upload pipeline (hash check, thumbnails, etc.).
    """
    # Fetch post metadata
    client = get_client_for_url(req.url, db=db)
    if not client:
        raise HTTPException(
            status_code=400,
            detail="admin.media_management.booru_import.error_unsupported_url"
        )

    try:
        post = client.fetch_post_by_url(req.url)
        _enrich_post_tags_with_db_categories(post, db)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=safe_error_detail("Invalid request", e))
    except BooruAuthenticationError:
        raise HTTPException(status_code=403, detail="admin.media_management.booru_import.error_access_denied_403")
    except BooruNotFoundError:
        raise HTTPException(status_code=404, detail="admin.media_management.booru_import.error_post_not_found")
    except BooruRateLimitError as e:
        raise HTTPException(status_code=429, detail=f"admin.media_management.booru_import.error_booru_api:::{safe_error_detail('Rate limited', e)}")
    except requests.HTTPError as e:
        if e.response.status_code in (401, 403):
            raise HTTPException(status_code=403, detail="admin.media_management.booru_import.error_access_denied_403")
        if e.response.status_code == 404:
            raise HTTPException(status_code=404, detail="admin.media_management.booru_import.error_post_not_found")
        raise HTTPException(status_code=502, detail=f"admin.media_management.booru_import.error_booru_api:::{safe_error_detail('API error', e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"admin.media_management.booru_import.error_fetch_failed:::{safe_error_detail('Fetch failed', e)}")

    if not post.file_url:
        raise HTTPException(status_code=400, detail="admin.media_management.booru_import.error_no_file")

    # Download media file to temp location
    try:
        user_agent = get_user_agent_for_url(post.file_url, db=db)
        proxies = settings.get_booru_proxies()
        session = None
        if client and hasattr(client, "session"):
            from urllib.parse import urlparse
            booru_host = (urlparse(client.base_url).hostname or "").lower()
            file_host = (urlparse(post.file_url).hostname or "").lower()
            if booru_host and file_host == booru_host:
                session = client.session

        response = safe_request(
            "GET",
            post.file_url,
            timeout=60,
            stream=True,
            user_agent=user_agent,
            proxies=proxies,
            session=session,
        )
        response.raise_for_status()
    except UrlFetchError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except requests.HTTPError as e:
        if e.response.status_code == 403:
            raise HTTPException(status_code=403, detail="admin.media_management.booru_import.error_download_403")
        if e.response.status_code == 404:
            raise HTTPException(status_code=404, detail="admin.media_management.booru_import.error_file_not_found")
        raise HTTPException(status_code=502, detail=f"admin.media_management.booru_import.error_download_api:::{safe_error_detail('Download error', e)}")
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"admin.media_management.booru_import.error_download_failed:::{safe_error_detail('Download failed', e)}")

    try:
        suffix = Path(post.filename).suffix or ".png"
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                tmp.write(chunk)
            tmp_path = Path(tmp.name)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"admin.media_management.booru_import.error_save_failed:::{safe_error_detail('Save failed', e)}")

    try:
        # Check for duplicates
        file_hash = calculate_file_hash(tmp_path)
        existing = db.query(Media).filter(Media.hash == file_hash).first()
        if existing:
            tmp_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=409,
                detail=f"admin.media_management.booru_import.error_duplicate:::{safe_error_detail('Duplicate file', existing.filename)}"
            )

        unique_filename = get_unique_filename(settings.ORIGINAL_DIR, post.filename)
        file_path = settings.ORIGINAL_DIR / unique_filename
        
        import shutil
        shutil.move(str(tmp_path), str(file_path))

        metadata = process_media_file(file_path, precalculated_hash=file_hash)

        new_phash = near_duplicates.compute_phash_for_new_file(
            file_path, metadata["file_type"], metadata.get("transcoded_path")
        )
        near_duplicate_matches = near_duplicates.find_existing_matches(db, new_phash)

        thumbnail_name = Path(unique_filename).stem
        thumbnail_filename = f"{thumbnail_name}{THUMBNAIL_EXT}"
        thumbnail_path = settings.THUMBNAIL_DIR / thumbnail_filename

        thumb_source = (settings.BASE_DIR / metadata["transcoded_path"]) if metadata.get("transcoded_path") else file_path
        thumbnail_generated = generate_thumbnail(
            thumb_source,
            thumbnail_path,
            metadata['file_type']
        )

        relative_path = file_path.relative_to(settings.BASE_DIR)
        relative_thumb = thumbnail_path.relative_to(settings.BASE_DIR) if thumbnail_generated else None

        final_rating = RatingEnum.normalize(req.rating) or (RatingEnum.normalize(post.rating) if post and post.rating else None) or RatingEnum.safe
        final_source = req.source if req.source is not None else (post.source or post.booru_url)
        final_tags = req.tags if req.tags is not None else [t.name for t in post.tags]
        final_description = req.description if req.description is not None else post.description

        from ..utils.date_extractor import resolve_custom_date
        custom_dt, _ = resolve_custom_date(file_path=file_path, booru_date=post.uploaded_at)

        media = Media(
            filename=unique_filename,
            path=str(relative_path),
            transcoded_path=metadata.get("transcoded_path"),
            thumbnail_path=str(relative_thumb) if relative_thumb else None,
            hash=file_hash,
            file_type=metadata['file_type'],
            mime_type=metadata['mime_type'],
            file_size=metadata['file_size'],
            width=metadata['width'],
            height=metadata['height'],
            duration=metadata['duration'],
            phash=phash_to_hex(new_phash) if new_phash is not None else None,
            rating=final_rating,
            source=final_source if final_source else None,
            description=final_description if final_description else None,
            custom_date=custom_dt,
        )

        # Handle tags
        tag_ids_to_update = []
        implied_by_tag_id = {}
        if final_tags:
            category_hints = None
            if req.auto_create_tags:
                category_hints = req.category_hints or {}
                for t in post.tags:
                    if t.name.lower() not in category_hints:
                        category_hints[t.name.lower()] = t.category

            tag_list = [t.strip() for t in final_tags if t.strip()]
            media.tags, implied_by_tag_id = get_or_create_tags_with_implications(
                db, tag_list, category_hints=category_hints, expand=True
            )
            tag_ids_to_update = [tag.id for tag in media.tags]
            escalated = get_escalated_rating(media.rating, media.tags)
            if escalated and escalated != media.rating:
                media.rating = escalated

        db.add(media)
        db.flush()
        if implied_by_tag_id:
            apply_media_tag_implications(db, media, implied_by_tag_id)
        db.commit()
        db.refresh(media)

        if tag_ids_to_update:
            update_tag_counts(db, tag_ids_to_update)
            db.commit()

        if req.album_ids:
            set_media_albums(db, media.id, req.album_ids)

        db.refresh(media)

        invalidate_media_cache()
        invalidate_tag_cache()

        near_duplicates.near_duplicate_index.invalidate()

        from ..schemas import MediaCreatedResponse
        response = MediaCreatedResponse.model_validate(media)
        response.near_duplicates = near_duplicate_matches
        return response

    except HTTPException:
        raise
    except Exception as e:
        # Clean up on error
        if 'tmp_path' in locals() and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        if 'file_path' in locals() and file_path.exists():
            file_path.unlink(missing_ok=True)
        if 'thumbnail_path' in locals() and thumbnail_path.exists():
            thumbnail_path.unlink(missing_ok=True)

        logger.exception("Import error occurred", exc_info=True)
        raise HTTPException(status_code=500, detail=f"admin.media_management.booru_import.import_error:::{safe_error_detail('Import error', e)}")

def _validate_url_not_ssrf(url: str) -> None:
    try:
        validate_url_not_ssrf(url)
    except UrlValidationError as e:
        if e.reason == "ssrf_blocked":
            raise HTTPException(
                status_code=403,
                detail="admin.media_management.booru_import.error_ssrf_blocked",
            )
        raise HTTPException(
            status_code=400,
            detail="admin.media_management.booru_import.error_invalid_url",
        )

@router.get("/proxy-image")
async def proxy_image(
    url: str, 
    current_user: User = Depends(require_admin_mode),
    db: Session = Depends(get_db)
):
    """
    Proxy an image request through the backend to bypass CORS.
    """
    if not url.startswith("http"):
        raise HTTPException(status_code=400, detail="admin.media_management.booru_import.error_invalid_url")

    try:
        user_agent = get_user_agent_for_url(url, db=db)
        proxies = settings.get_booru_proxies()

        external_resp = safe_request(
            "GET",
            url,
            timeout=60,
            stream=True,
            user_agent=user_agent,
            proxies=proxies,
        )

        if external_resp.status_code == 403:
            raise HTTPException(status_code=403, detail="admin.media_management.booru_import.error_image_403")
        if external_resp.status_code == 404:
            raise HTTPException(status_code=404, detail="admin.media_management.booru_import.error_image_404")
             
        external_resp.raise_for_status()

        content_type = external_resp.headers.get("content-type", "")
        # Strip parameters (e.g. "image/jpeg; charset=...") before checking
        mime_type = content_type.split(";")[0].strip().lower()
        if not (mime_type.startswith("image/") or mime_type.startswith("video/")):
            raise HTTPException(
                status_code=422,
                detail="admin.media_management.booru_import.error_not_an_image"
            )

        return StreamingResponse(
            external_resp.iter_content(chunk_size=8192),
            media_type=content_type,
            headers={"Cache-Control": "public, max-age=3600"}
        )
    except UrlFetchError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except HTTPException:
        raise
    except requests.HTTPError as e:
        if e.response.status_code == 403:
            raise HTTPException(status_code=403, detail="admin.media_management.booru_import.error_image_403")
        if e.response.status_code == 404:
            raise HTTPException(status_code=404, detail="admin.media_management.booru_import.error_image_404")
        raise HTTPException(status_code=502, detail=f"admin.media_management.booru_import.error_proxy_failed:::{safe_error_detail('Proxy failed', e)}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"admin.media_management.booru_import.error_proxy_failed:::{safe_error_detail('Proxy failed', e)}")
