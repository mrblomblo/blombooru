from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from ..auth import require_admin_mode
from ..config import settings
from ..models import User
from ..services.wd_tagger import (
    ExternalTaggerConfigError,
    PROVIDER_BLOMBOORU_TAGGER,
    WDTagger,
    ai_tagger_job_manager,
    validate_external_url,
)
from .ai_tagger import DEFAULT_MODEL_NAME

router = APIRouter(prefix="/api/ai-tagger/jobs", tags=["ai-tagger"])

class CreateBackgroundJobRequest(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    media_ids: List[int]
    general_threshold: float = 0.35
    character_threshold: float = 0.85
    hide_rating_tags: bool = True
    character_tags_first: bool = True
    model_name: str = DEFAULT_MODEL_NAME
    completed_results: Optional[List[Dict[str, Any]]] = None

@router.get("")
async def list_background_jobs(
    current_user: User = Depends(require_admin_mode),
):
    """List all persisted AI tagger background jobs and banner notifications."""
    return ai_tagger_job_manager.list_jobs()

@router.post("", status_code=201)
async def create_background_job(
    req: CreateBackgroundJobRequest,
    current_user: User = Depends(require_admin_mode),
):
    """Create and enqueue a new AI tagger background job."""
    ext = (settings.WD_TAGGER_SETTINGS or {}).get("external") or {}
    if ext.get("enabled"):
        try:
            validate_external_url(ext.get("url") or "")
        except ExternalTaggerConfigError as e:
            raise HTTPException(status_code=400, detail=e.message_key)
        provider = ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER
        effective_model = (req.model_name or "").strip() if provider == PROVIDER_BLOMBOORU_TAGGER else provider
        if provider == PROVIDER_BLOMBOORU_TAGGER and not effective_model:
            effective_model = (ext.get("model_name") or "").strip()
        if provider == PROVIDER_BLOMBOORU_TAGGER and not effective_model:
            raise HTTPException(status_code=400, detail="admin.ai_tagger.error_external_model_required")
    else:
        effective_model = req.model_name
        if not WDTagger.is_valid_model(effective_model):
            raise HTTPException(status_code=400, detail="admin.ai_tagger.error_unknown_model")
        if not WDTagger.is_model_downloaded(effective_model):
            raise HTTPException(status_code=400, detail="admin.ai_tagger.error_model_not_downloaded")
    if not req.media_ids:
        raise HTTPException(status_code=400, detail="bulk_modal.manual.empty_message")

    snapshot = ai_tagger_job_manager.build_settings_snapshot(
        model_name=effective_model,
        general_threshold=req.general_threshold,
        character_threshold=req.character_threshold,
        hide_rating_tags=req.hide_rating_tags,
        character_tags_first=req.character_tags_first,
    )
    try:
        job = ai_tagger_job_manager.create_job(
            media_ids=req.media_ids,
            settings_snapshot=snapshot,
            initial_results=req.completed_results,
        )
        return {"success": True, "job": job}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/promote/{stream_id}", status_code=201)
async def promote_stream_to_background(
    stream_id: str,
    current_user: User = Depends(require_admin_mode),
):
    """Promote an active foreground SSE tagging stream into a persisted background job."""
    try:
        job = ai_tagger_job_manager.promote_stream(stream_id)
        return {"success": True, "job": job}
    except KeyError:
        raise HTTPException(status_code=404, detail="admin.ai_tagger.error_session_not_found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.get("/{job_id}")
async def get_background_job(
    job_id: str,
    current_user: User = Depends(require_admin_mode),
):
    """Get summary status for a single background job."""
    job = ai_tagger_job_manager.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="admin.ai_tagger.error_job_not_found")
    return job

@router.get("/{job_id}/results")
async def get_background_job_results(
    job_id: str,
    current_user: User = Depends(require_admin_mode),
):
    """Get predicted tag results for reviewing a background job."""
    data = ai_tagger_job_manager.get_job_results(job_id)
    if data is None:
        raise HTTPException(status_code=404, detail="admin.ai_tagger.error_job_not_found")
    return data

@router.post("/{job_id}/cancel")
async def cancel_background_job(
    job_id: str,
    current_user: User = Depends(require_admin_mode),
):
    """Cancel a queued or running background job while preserving partial results."""
    try:
        job = ai_tagger_job_manager.cancel_job(job_id)
        return {"success": True, "job": job}
    except KeyError:
        raise HTTPException(status_code=404, detail="admin.ai_tagger.error_job_not_found")

@router.post("/{job_id}/resume")
async def resume_background_job(
    job_id: str,
    current_user: User = Depends(require_admin_mode),
):
    """Resume an interrupted, cancelled, or failed background job."""
    try:
        job = ai_tagger_job_manager.resume_job(job_id)
        return {"success": True, "job": job}
    except KeyError:
        raise HTTPException(status_code=404, detail="admin.ai_tagger.error_job_not_found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/{job_id}/dismiss-banner")
async def dismiss_background_job_banner(
    job_id: str,
    current_user: User = Depends(require_admin_mode),
):
    """Dismiss the persistent completion banner for a job without deleting it."""
    try:
        job = ai_tagger_job_manager.dismiss_banner(job_id)
        return {"success": True, "job": job}
    except KeyError:
        raise HTTPException(status_code=404, detail="admin.ai_tagger.error_job_not_found")

@router.delete("/{job_id}")
async def delete_background_job(
    job_id: str,
    current_user: User = Depends(require_admin_mode),
):
    """Delete a non-active background job and all its stored files."""
    try:
        ai_tagger_job_manager.delete_job(job_id)
        return {"success": True, "job_id": job_id}
    except KeyError:
        raise HTTPException(status_code=404, detail="admin.ai_tagger.error_job_not_found")
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
