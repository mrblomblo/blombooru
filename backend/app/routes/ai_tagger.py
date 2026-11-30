import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
import numpy as np
from PIL import Image
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session, selectinload

from ..auth import require_admin_mode
from ..config import settings
from ..database import get_db
from ..models import Media, User
from ..services.wd_tagger import (
    DownloadCancelledException,
    EXTERNAL_RECOVERY_PROBE_INTERVAL,
    ExternalTaggerConfigError,
    ExternalTaggerError,
    ExternalTaggerRemoteAPIError,
    ExternalTaggerResponseError,
    ExternalTaggerTimeoutError,
    ExternalTaggerUnreachableError,
    ModelInferenceConfig,
    PROVIDER_BLOMBOORU_TAGGER,
    WDTagger,
    aggregate_external_frame_tags,
    ai_tagger_job_manager,
    clamp_model_config,
    clamp_multi_frame_consistency,
    clamp_multi_frame_max_frames,
    clamp_threshold,
    classify_uploaded_filename,
    create_external_client,
    custom_model_manager,
    encode_pil_frame_png,
    filter_frame_tags,
    get_multi_frame_settings,
    get_wd_tagger,
    infer_external_frame_batch,
    is_custom_model_id,
    mask_external_settings,
    merge_external_settings,
    parse_external_response,
    prepare_external_frames_with_timestamps,
    probe_external_server,
    resolve_external_batch_size,
    resolve_external_frame_max_side,
    resolve_external_inference_config,
    resolve_missing_categories,
    test_external_connection,
    validate_external_url,
)
from ..utils.request_helpers import safe_error_detail

router = APIRouter(prefix="/api/ai-tagger", tags=["ai-tagger"])

# Dedicated thread pools for local inference and external HTTP I/O
_inference_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="wd_inference")
_external_io_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="wd_ext_io")

SSE_HEARTBEAT_INTERVAL = 10.0  # seconds
SSE_HEARTBEAT = ": heartbeat\n\n"
DEFAULT_MODEL_NAME = "wd-eva02-large-tagger-v3"
_REPO_ROOT = Path(__file__).resolve().parents[3]

async def run_with_heartbeat(awaitable, interval: float = SSE_HEARTBEAT_INTERVAL):
    """Await `awaitable` while periodically yielding heartbeats."""
    task = asyncio.ensure_future(awaitable)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=interval)
            if done:
                yield True, task.result()
                return
            yield False, SSE_HEARTBEAT
    finally:
        if not task.done():
            task.cancel()

def shutdown_tagger_resources():
    """Cleanup tagger resources on application shutdown."""
    try:
        ai_tagger_job_manager.shutdown()
    except Exception:
        pass
    _inference_executor.shutdown(wait=False)
    _external_io_executor.shutdown(wait=False)
    try:
        from ..services.wd_tagger import cleanup_orphaned_model_temp_files, get_wd_tagger
        get_wd_tagger().shutdown()
        cleanup_orphaned_model_temp_files()
    except Exception as e:
        pass

def _get_external_config() -> Dict[str, Any]:
    return dict((settings.WD_TAGGER_SETTINGS or {}).get("external") or {})

def _can_fallback_locally(ext: Dict[str, Any]):
    if not ext.get("fallback_to_local"):
        return False, None
    local_model = _resolve_valid_active_model((settings.WD_TAGGER_SETTINGS or {}).get("model_name"))
    if WDTagger.is_valid_model(local_model) and WDTagger.is_model_downloaded(local_model):
        return True, local_model
    return False, None

_I18N_KEY_PREFIXES = ("admin.", "common.", "notifications.", "errors.", "bulk_modal.", "modal.", "media.", "upload.")

def _is_i18n_key(val: Any) -> bool:
    return isinstance(val, str) and " " not in val and val.startswith(_I18N_KEY_PREFIXES)

def _raise_external_http_error(exc: ExternalTaggerError, model_endpoint: bool = False) -> None:
    if isinstance(exc, ExternalTaggerRemoteAPIError):
        if _is_i18n_key(exc.detail):
            raise HTTPException(status_code=exc.http_status, detail=exc.detail)
        if model_endpoint and exc.http_status == 404:
            raise HTTPException(status_code=404, detail="admin.ai_tagger.error_model_not_downloaded")
        raise HTTPException(status_code=exc.http_status, detail=exc.message_key)
    raise HTTPException(status_code=exc.http_status, detail=exc.message_key)

def _merge_remote_model_descriptor(desc: Dict[str, Any], ext_model_settings: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(desc)
    model_id = out.get("id") or out.get("name") or out.get("model_name") or ""
    raw_override = ext_model_settings.get(model_id) if isinstance(ext_model_settings, dict) else None
    default_dict = out.get("default_config") if isinstance(out.get("default_config"), dict) else None
    if isinstance(raw_override, dict) and raw_override:
        base_cfg = clamp_model_config(default_dict) if default_dict else ModelInferenceConfig()
        merged_cfg = clamp_model_config({**base_cfg.to_dict(), **raw_override}, base=base_cfg)
        out["effective_config"] = merged_cfg.to_dict()
    return out

def _resolve_external_target_model(ext: Dict[str, Any], requested_model: Optional[str] = None) -> str:
    provider = ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER
    if provider != PROVIDER_BLOMBOORU_TAGGER:
        return provider
    model = (requested_model or "").strip() or (ext.get("model_name") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="admin.ai_tagger.error_external_model_required")
    return model

def _load_no_thumbnail_png(max_side: int = 768) -> bytes:
    no_thumb_path = _resolve_no_thumbnail_path()
    with Image.open(no_thumb_path) as img:
        return encode_pil_frame_png(img, max_side=max_side)

def _predict_single_file_external(
    file_path: str,
    duration: Optional[float],
    ext: Dict[str, Any],
    model_name: str,
    general_threshold: float,
    character_threshold: float,
    hide_rating_tags: bool,
    character_tags_first: bool,
    db: Session,
) -> List[Dict[str, Any]]:
    provider = ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER
    inf_cfg = resolve_external_inference_config(ext, model_name) if provider == PROVIDER_BLOMBOORU_TAGGER else None
    max_side = resolve_external_frame_max_side(inf_cfg)
    batch_size = resolve_external_batch_size(provider, inf_cfg)
    multi_frame = get_multi_frame_settings()

    encoded_frames, _ = prepare_external_frames_with_timestamps(
        file_path, multi_frame, max_side=max_side, duration=duration
    )
    if not encoded_frames:
        return []

    client = create_external_client(ext)
    all_frame_tags: List[List[Dict[str, Any]]] = []
    for offset in range(0, len(encoded_frames), batch_size):
        chunk = encoded_frames[offset:offset + batch_size]
        chunk_tags = infer_external_frame_batch(
            client=client,
            provider=provider,
            png_frames=chunk,
            model_name=model_name,
            general_threshold=general_threshold,
            character_threshold=character_threshold,
            character_tags_first=character_tags_first,
            db=db if provider != PROVIDER_BLOMBOORU_TAGGER else None,
            inference_config=inf_cfg,
        )
        all_frame_tags.extend(chunk_tags)

    return aggregate_external_frame_tags(
        all_frame_tags,
        general_threshold=general_threshold,
        character_threshold=character_threshold,
        consistency=multi_frame.consistency,
        hide_rating_tags=hide_rating_tags,
        character_tags_first=character_tags_first,
    )

def _resolve_no_thumbnail_path() -> Path:
    primary = settings.BASE_DIR / "frontend" / "static" / "images" / "no-thumbnail.png"
    if primary.is_file():
        return primary
    fallback = _REPO_ROOT / "frontend" / "static" / "images" / "no-thumbnail.png"
    if fallback.is_file():
        return fallback
    raise FileNotFoundError("no-thumbnail.png could not be found")

def _resolve_valid_active_model(raw_model_name: Optional[str]) -> str:
    if raw_model_name and WDTagger.is_valid_model(raw_model_name):
        return raw_model_name
    return DEFAULT_MODEL_NAME

def _build_model_descriptor(model_id: str, current_loaded_model: Optional[str]) -> Dict[str, Any]:
    is_custom = is_custom_model_id(model_id)
    if is_custom:
        entry = custom_model_manager.get_model(model_id)
        if not entry:
            raise KeyError(f"Custom model '{model_id}' not found")
        display_name = entry.get("display_name") or model_id
        model_info = entry.get("model_info") or {}
        fixed_batch_one = bool(model_info.get("fixed_batch_one", False))
        repo_id = None
        speed_rank = 99
        accuracy_rank = 99
    else:
        display_name = model_id
        model_info = None
        fixed_batch_one = model_id == "pixai-tagger-v1.0"
        repo_id = WDTagger.get_active_repo_id(model_id)
        speed_rank = WDTagger.MODEL_SPEED_RANKING.get(model_id, 99)
        accuracy_rank = WDTagger.MODEL_ACCURACY_RANKING.get(model_id, 99)

    return {
        "id": model_id,
        "name": model_id,
        "display_name": display_name,
        "is_custom": is_custom,
        "repo_id": repo_id,
        "is_downloaded": WDTagger.is_model_downloaded(model_id),
        "is_loaded": current_loaded_model == model_id,
        "is_downloading": WDTagger.is_downloading(model_id),
        "download_size_mb": WDTagger.get_download_size_mb(model_id),
        "fixed_batch_one": fixed_batch_one,
        "speed_rank": speed_rank,
        "accuracy_rank": accuracy_rank,
        "default_config": WDTagger.get_default_config(model_id).to_dict(),
        "effective_config": WDTagger.get_effective_config(model_id).to_dict(),
        "model_info": model_info,
    }

def _build_all_models_list(current_loaded_model: Optional[str]) -> List[Dict[str, Any]]:
    builtin = [
        _build_model_descriptor(mid, current_loaded_model)
        for mid in WDTagger.AVAILABLE_MODELS.keys()
    ]
    builtin.sort(key=lambda x: x["accuracy_rank"])

    custom = [
        _build_model_descriptor(entry["id"], current_loaded_model)
        for entry in custom_model_manager.list_models()
    ]
    return builtin + custom

def find_media_file(filename: str) -> Optional[Path]:
    """Find a media file in ORIGINAL_DIR or its subdirectories."""
    direct_path = settings.ORIGINAL_DIR / filename
    if direct_path.exists():
        return direct_path
    
    if '/' in filename or '\\' in filename:
        return direct_path if direct_path.exists() else None
    
    for path in settings.ORIGINAL_DIR.rglob(filename):
        if path.is_file():
            return path
    
    return None

def compile_blacklist(blacklisted_tags: List[str]) -> List[re.Pattern]:
    compiled = []
    special_chars = ['.', '^', '$', '+', '(', ')', '[', ']', '{', '}', '|', '\\']
    for pattern in blacklisted_tags:
        escaped_pattern = pattern
        for char in special_chars:
            escaped_pattern = escaped_pattern.replace(char, '\\' + char)
        escaped_pattern = escaped_pattern.replace('*', '.*')
        escaped_pattern = escaped_pattern.replace('?', '.?')
        regex_str = '^' + escaped_pattern + '$'
        compiled.append(re.compile(regex_str, re.IGNORECASE))
    return compiled

def filter_tags(tags: List[dict], blacklisted_tags: List[str], blacklisted_categories: Optional[List[str]] = None) -> List[dict]:
    if not blacklisted_tags and not blacklisted_categories:
        return tags
    compiled_patterns = compile_blacklist(blacklisted_tags) if blacklisted_tags else []
    cat_set = {c.lower().strip() for c in blacklisted_categories} if blacklisted_categories else set()
    filtered = []
    for tag in tags:
        tag_cat = (tag.get("category") or "").lower().strip()
        if cat_set and tag_cat in cat_set:
            continue
        if compiled_patterns and any(pattern.match(tag["name"]) for pattern in compiled_patterns):
            continue
        filtered.append(tag)
    return filtered

def enrich_predicted_tags(tags: List[dict], db: Session) -> List[dict]:
    """Resolve aliases, apply implications, enforce categories, and deduplicate tag predictions."""
    if not tags:
        return []

    from ..utils.tag_utils import enrich_and_resolve_tags, resolve_aliases

    conf_map = {t["name"].strip().lower(): t.get("confidence", 1.0) for t in tags if "name" in t}
    alias_map = resolve_aliases(db, list(conf_map.keys()))

    resolved_conf_map = dict(conf_map)
    for raw_name, conf in conf_map.items():
        if raw_name in alias_map:
            target_name = alias_map[raw_name][0].lower()
            resolved_conf_map[target_name] = max(resolved_conf_map.get(target_name, 0.0), conf)

    enriched_booru_tags = enrich_and_resolve_tags(db, tags, dry_run=True)

    result = []
    for bt in enriched_booru_tags:
        conf = resolved_conf_map.get(bt.name.lower(), 1.0)
        result.append({
            "name": bt.name,
            "category": bt.category,
            "rating": getattr(bt, "rating", "none") or "none",
            "confidence": conf
        })

    return result

def postprocess_predicted_tags(
    tags: List[dict],
    db: Session,
    blacklisted_tags: List[str],
    blacklisted_categories: Optional[List[str]] = None,
) -> List[dict]:
    """Filter blacklisted tags/categories, enrich aliases/implications, and re-filter."""
    filtered = filter_tags(tags, blacklisted_tags, blacklisted_categories)
    enriched = enrich_predicted_tags(filtered, db)
    return filter_tags(enriched, blacklisted_tags, blacklisted_categories)

class PredictTagsRequest(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    general_threshold: float = 0.35
    character_threshold: float = 0.85
    hide_rating_tags: bool = True
    character_tags_first: bool = True
    model_name: str = DEFAULT_MODEL_NAME

class BatchPredictRequest(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    media_ids: List[int]
    general_threshold: float = 0.35
    character_threshold: float = 0.85
    hide_rating_tags: bool = True
    character_tags_first: bool = True
    model_name: str = DEFAULT_MODEL_NAME

class PredictedTag(BaseModel):
    name: str
    category: str
    confidence: float
    rating: str = "none"

class PredictTagsResponse(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    media_id: int
    tags: List[PredictedTag]
    model_used: str

class BatchPredictResponse(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    results: List[PredictTagsResponse]
    failed_ids: List[int]
    model_used: str
    processing_time_ms: float

class ModelStatusResponse(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    model_name: str
    display_name: str = ""
    is_custom: bool = False
    is_downloaded: bool
    is_loaded: bool
    is_downloading: bool = False
    download_size_mb: Optional[float] = None
    optimal_batch_size: Optional[int] = None
    fixed_batch_one: bool = False
    default_config: Optional[Dict[str, Any]] = None
    effective_config: Optional[Dict[str, Any]] = None

@router.get("/status")
async def get_tagger_status():
    """Check if the AI tagger is available and loaded."""
    ext = _get_external_config()
    ext_enabled = bool(ext.get("enabled"))
    ext_provider = ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER
    try:
        tagger = get_wd_tagger()
        return {
            "available": True,
            "loaded": tagger.is_loaded,
            "current_model": tagger.current_model,
            "available_models": WDTagger.get_all_model_ids(),
            "external_enabled": ext_enabled,
            "external_provider": ext_provider,
        }
    except ImportError as e:
        return {
            "available": ext_enabled,
            "error": str(e),
            "available_models": WDTagger.get_all_model_ids(),
            "external_enabled": ext_enabled,
            "external_provider": ext_provider,
        }

class ExternalSettingsPayload(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    enabled: Optional[bool] = None
    provider: Optional[str] = None
    url: Optional[str] = None
    api_key: Optional[str] = None
    auth_header: Optional[str] = None
    auth_prefix: Optional[str] = None
    request_format: Optional[str] = None
    image_field: Optional[str] = None
    base64_data_uri: Optional[bool] = None
    model_name: Optional[str] = None
    timeout_seconds: Optional[int] = None
    fallback_to_local: Optional[bool] = None

class WDTaggerSettingsRequest(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    general_threshold: Optional[float] = None
    character_threshold: Optional[float] = None
    model_name: Optional[str] = None
    blacklisted_tags: Optional[List[str]] = None
    blacklisted_categories: Optional[List[str]] = None
    inference_config: Optional[Dict[str, Any]] = None
    multi_frame_enabled: Optional[bool] = None
    multi_frame_max_frames: Optional[int] = None
    multi_frame_consistency: Optional[int] = None
    external: Optional[ExternalSettingsPayload] = None

class TestModelRequest(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    model_name: str = DEFAULT_MODEL_NAME
    general_threshold: Optional[float] = 0.35
    character_threshold: Optional[float] = 0.85
    hide_rating_tags: bool = True
    character_tags_first: bool = True
    blacklisted_tags: List[str] = []
    blacklisted_categories: List[str] = []
    inference_config: Optional[Dict[str, Any]] = None
    external: Optional[ExternalSettingsPayload] = None

async def _fetch_external_models_safe(ext: Dict[str, Any]):
    if not ext.get("enabled") or (ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER) != PROVIDER_BLOMBOORU_TAGGER:
        return [], False, None
    if not (ext.get("url") or "").strip():
        return [], False, None
    loop = asyncio.get_event_loop()
    try:
        def fetch():
            client = create_external_client(ext)
            return client.list_models()
        raw_models = await loop.run_in_executor(_external_io_executor, fetch)
        ext_ms = ext.get("model_settings") or {}
        merged = [_merge_remote_model_descriptor(m, ext_ms) for m in raw_models if isinstance(m, dict)]
        return merged, False, None
    except ExternalTaggerError as e:
        return [], True, e.message_key

@router.post("/external/test-connection")
async def test_external_tagger_connection(
    req: ExternalSettingsPayload,
    current_user: User = Depends(require_admin_mode),
):
    """Test connectivity to a live (unsaved) or saved external AI tagger server."""
    saved_ext = _get_external_config()
    incoming = req.model_dump(exclude_unset=True)
    try:
        merged_ext = merge_external_settings(saved_ext, incoming)
        validate_external_url(merged_ext.get("url") or "")
    except ExternalTaggerConfigError as e:
        return {
            "success": False,
            "provider": (incoming.get("provider") or saved_ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER),
            "message_key": e.message_key,
            "error": e.detail,
        }

    try:
        png_bytes = _load_no_thumbnail_png(max_side=768)
    except Exception:
        png_bytes = None

    loop = asyncio.get_event_loop()
    try:
        res = await loop.run_in_executor(
            _external_io_executor,
            test_external_connection,
            merged_ext,
            png_bytes,
        )
        if res.get("remote_models"):
            ext_ms = merged_ext.get("model_settings") or {}
            res["remote_models"] = [
                _merge_remote_model_descriptor(m, ext_ms)
                for m in res["remote_models"]
                if isinstance(m, dict)
            ]
        return res
    except ExternalTaggerError as e:
        return {
            "success": False,
            "provider": merged_ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER,
            "message_key": e.message_key,
            "error": e.detail,
        }

@router.get("/settings")
async def get_settings(
    current_user: User = Depends(require_admin_mode)
):
    """Get AI tagger settings and full built-in + custom model descriptors."""
    current_settings = settings.WD_TAGGER_SETTINGS.copy()
    current_settings["model_name"] = _resolve_valid_active_model(current_settings.get("model_name"))
    ext = dict(current_settings.get("external") or {})

    tagger = get_wd_tagger()
    current_loaded = tagger.current_model if tagger.is_loaded else None
    models_list = _build_all_models_list(current_loaded)
    external_models, external_offline, external_error = await _fetch_external_models_safe(ext)

    return {
        **current_settings,
        "external": mask_external_settings(ext),
        "external_models": external_models,
        "external_offline": external_offline,
        "external_error": external_error,
        "available_models": [m["id"] for m in models_list],
        "models": models_list,
    }

@router.put("/settings")
@router.post("/settings")
async def update_settings(
    req: WDTaggerSettingsRequest,
    current_user: User = Depends(require_admin_mode)
):
    """Update AI tagger settings in settings.json and custom_models.json."""
    current_settings = settings.WD_TAGGER_SETTINGS.copy()
    current_settings["model_name"] = _resolve_valid_active_model(current_settings.get("model_name"))
    current_ext = dict(current_settings.get("external") or {})

    if req.external is not None:
        try:
            current_ext = merge_external_settings(current_ext, req.external.model_dump(exclude_unset=True))
        except ExternalTaggerConfigError as e:
            raise HTTPException(status_code=400, detail=e.message_key)
        current_settings["external"] = current_ext
    
    if req.general_threshold is not None:
        current_settings["general_threshold"] = clamp_threshold(
            req.general_threshold,
            current_settings.get("general_threshold", 0.35),
        )
        
    if req.character_threshold is not None:
        current_settings["character_threshold"] = clamp_threshold(
            req.character_threshold,
            current_settings.get("character_threshold", 0.85),
        )

    ext_enabled = bool(current_ext.get("enabled"))
    ext_provider = current_ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER

    if req.model_name is not None and not ext_enabled:
        if not WDTagger.is_valid_model(req.model_name):
            raise HTTPException(
                status_code=400,
                detail="admin.ai_tagger.error_unknown_model"
            )
        current_settings["model_name"] = req.model_name

    if req.blacklisted_tags is not None:
        current_settings["blacklisted_tags"] = req.blacklisted_tags

    if req.blacklisted_categories is not None:
        current_settings["blacklisted_categories"] = req.blacklisted_categories

    if req.multi_frame_enabled is not None:
        current_settings["multi_frame_enabled"] = bool(req.multi_frame_enabled)

    if req.multi_frame_max_frames is not None:
        current_settings["multi_frame_max_frames"] = clamp_multi_frame_max_frames(
            req.multi_frame_max_frames,
            current_settings.get("multi_frame_max_frames", 12),
        )

    if req.multi_frame_consistency is not None:
        current_settings["multi_frame_consistency"] = clamp_multi_frame_consistency(
            req.multi_frame_consistency,
            current_settings.get("multi_frame_consistency", 30),
        )

    if ext_enabled:
        if ext_provider == PROVIDER_BLOMBOORU_TAGGER and req.inference_config is not None:
            target_ext_model = (current_ext.get("model_name") or "").strip()
            if target_ext_model:
                default_cfg = (
                    WDTagger.get_default_config(target_ext_model)
                    if target_ext_model in WDTagger.AVAILABLE_MODELS
                    else ModelInferenceConfig()
                )
                ext_model_settings = dict(current_ext.get("model_settings") or {})
                existing_raw = ext_model_settings.get(target_ext_model) or default_cfg.to_dict()
                clamped_cfg = clamp_model_config({**existing_raw, **req.inference_config}, base=default_cfg)
                if clamped_cfg.to_dict() == default_cfg.to_dict() and target_ext_model in WDTagger.AVAILABLE_MODELS:
                    ext_model_settings.pop(target_ext_model, None)
                else:
                    ext_model_settings[target_ext_model] = clamped_cfg.to_dict()
                current_ext["model_settings"] = ext_model_settings
                current_settings["external"] = current_ext
    else:
        target_model = current_settings["model_name"]
        if req.inference_config is not None and WDTagger.is_valid_model(target_model):
            if is_custom_model_id(target_model):
                custom_model_manager.update_config(target_model, req.inference_config)
            else:
                default_cfg = WDTagger.get_default_config(target_model)
                existing_cfg = WDTagger.get_effective_config(target_model)
                merged_raw = {**existing_cfg.to_dict(), **req.inference_config}
                clamped_cfg = clamp_model_config(merged_raw, base=default_cfg)
                model_settings = dict(current_settings.get("model_settings") or {})
                if clamped_cfg.to_dict() == default_cfg.to_dict():
                    model_settings.pop(target_model, None)
                else:
                    model_settings[target_model] = clamped_cfg.to_dict()
                current_settings["model_settings"] = model_settings
        
    settings.save_settings({"wd_tagger": current_settings})

    tagger = get_wd_tagger()
    current_loaded = tagger.current_model if tagger.is_loaded else None
    models_list = _build_all_models_list(current_loaded)
    external_models, external_offline, external_error = await _fetch_external_models_safe(current_ext)
    
    return {
        "success": True,
        **current_settings,
        "external": mask_external_settings(current_ext),
        "external_models": external_models,
        "external_offline": external_offline,
        "external_error": external_error,
        "available_models": [m["id"] for m in models_list],
        "models": models_list,
    }

@router.get("/models")
async def get_models(
    current_user: User = Depends(require_admin_mode)
):
    """Get list of available built-in and custom models and their status."""
    ext = _get_external_config()
    if ext.get("enabled"):
        if (ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER) != PROVIDER_BLOMBOORU_TAGGER:
            return []
        loop = asyncio.get_event_loop()
        try:
            raw_models = await loop.run_in_executor(
                _external_io_executor,
                lambda: create_external_client(ext).list_models(),
            )
            ext_ms = ext.get("model_settings") or {}
            return [_merge_remote_model_descriptor(m, ext_ms) for m in raw_models if isinstance(m, dict)]
        except ExternalTaggerError as e:
            _raise_external_http_error(e)

    try:
        tagger = get_wd_tagger()
        current_model = tagger.current_model if tagger.is_loaded else None
        return _build_all_models_list(current_model)
    except ImportError as e:
        raise HTTPException(
            status_code=503,
            detail=f"AI Tagger dependencies not installed: {str(e)}"
        )

@router.get("/model-status/{model_name}", response_model=ModelStatusResponse)
async def get_model_status(
    model_name: str,
    current_user: User = Depends(require_admin_mode)
):
    """Check if a specific built-in or custom model is downloaded, loaded, or downloading."""
    ext = _get_external_config()
    if ext.get("enabled"):
        provider = ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER
        if provider != PROVIDER_BLOMBOORU_TAGGER:
            return ModelStatusResponse(
                model_name=model_name,
                display_name=model_name,
                is_custom=False,
                is_downloaded=True,
                is_loaded=True,
                is_downloading=False,
                optimal_batch_size=1,
            )
        loop = asyncio.get_event_loop()
        try:
            remote_status = await loop.run_in_executor(
                _external_io_executor,
                lambda: create_external_client(ext).get_model_status(model_name),
            )
            merged = _merge_remote_model_descriptor(remote_status, ext.get("model_settings") or {})
            return ModelStatusResponse(
                model_name=merged.get("model_name") or model_name,
                display_name=merged.get("display_name") or model_name,
                is_custom=bool(merged.get("is_custom", False)),
                is_downloaded=bool(merged.get("is_downloaded", False)),
                is_loaded=bool(merged.get("is_loaded", False)),
                is_downloading=bool(merged.get("is_downloading", False)),
                download_size_mb=merged.get("download_size_mb"),
                optimal_batch_size=merged.get("optimal_batch_size"),
                fixed_batch_one=bool(merged.get("fixed_batch_one", False)),
                default_config=merged.get("default_config"),
                effective_config=merged.get("effective_config"),
            )
        except (ExternalTaggerUnreachableError, ExternalTaggerTimeoutError) as e:
            can_fb, _ = _can_fallback_locally(ext)
            if can_fb:
                return ModelStatusResponse(
                    model_name=model_name,
                    display_name=model_name,
                    is_custom=False,
                    is_downloaded=True,
                    is_loaded=False,
                    is_downloading=False,
                )
            _raise_external_http_error(e, model_endpoint=True)
        except ExternalTaggerError as e:
            _raise_external_http_error(e, model_endpoint=True)

    if not WDTagger.is_valid_model(model_name):
        raise HTTPException(status_code=400, detail="admin.ai_tagger.error_unknown_model")
    
    try:
        tagger = get_wd_tagger()
        current_loaded = tagger.current_model if tagger.is_loaded else None
        desc = _build_model_descriptor(model_name, current_loaded)
        
        return ModelStatusResponse(
            model_name=model_name,
            display_name=desc["display_name"],
            is_custom=desc["is_custom"],
            is_downloaded=desc["is_downloaded"],
            is_loaded=desc["is_loaded"],
            is_downloading=desc["is_downloading"],
            download_size_mb=desc["download_size_mb"],
            optimal_batch_size=tagger.get_optimal_batch_size(model_name),
            fixed_batch_one=desc["fixed_batch_one"],
            default_config=desc["default_config"],
            effective_config=desc["effective_config"],
        )
    except ImportError as e:
        raise HTTPException(
            status_code=503,
            detail=f"AI Tagger dependencies not installed: {str(e)}"
        )

@router.post("/custom-models", status_code=201)
async def upload_custom_model(
    files: List[UploadFile] = File(...),
    name: str = Form(""),
    current_user: User = Depends(require_admin_mode),
):
    """Upload and validate a custom ONNX tagger model, label file, and optional external weights."""
    if not files:
        raise HTTPException(status_code=400, detail="admin.ai_tagger.select_onnx_and_labels_error")

    ext = _get_external_config()
    if ext.get("enabled"):
        if (ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER) != PROVIDER_BLOMBOORU_TAGGER:
            raise HTTPException(status_code=400, detail="admin.ai_tagger.error_external_unsupported_action")
        try:
            files_payload = []
            seen_names = set()
            for upload in files:
                safe_name, _ = classify_uploaded_filename(upload.filename or "")
                lower_key = safe_name.lower()
                if lower_key in seen_names:
                    raise ValueError("notifications.upload_failed")
                seen_names.add(lower_key)
                content = await upload.read()
                if not content:
                    raise ValueError("notifications.upload_failed")
                files_payload.append(("files", (safe_name, content, upload.content_type or "application/octet-stream")))
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(
                _external_io_executor,
                lambda: create_external_client(ext).upload_custom_model(files_payload, name=name),
            )
        except ValueError as e:
            detail = str(e) if _is_i18n_key(str(e)) else "notifications.upload_failed"
            raise HTTPException(status_code=400, detail=detail)
        except ExternalTaggerError as e:
            _raise_external_http_error(e)

    staging_dir: Optional[Path] = None
    try:
        staging_dir = custom_model_manager.create_staging_dir()
        seen_names = set()

        for upload in files:
            safe_name, _ = classify_uploaded_filename(upload.filename or "")
            lower_key = safe_name.lower()
            if lower_key in seen_names:
                raise ValueError(f"Duplicate filename in upload: '{safe_name}'")
            seen_names.add(lower_key)

            dest_file = staging_dir / safe_name
            written = 0
            with dest_file.open("wb") as out_f:
                while chunk := await upload.read(1024 * 1024):
                    out_f.write(chunk)
                    written += len(chunk)

            if written == 0:
                raise ValueError(f"Uploaded file '{safe_name}' is empty.")

        loop = asyncio.get_event_loop()
        entry, warnings = await loop.run_in_executor(
            _inference_executor,
            custom_model_manager.install_from_staging,
            staging_dir,
            name,
        )

        tagger = get_wd_tagger()
        current_loaded = tagger.current_model if tagger.is_loaded else None
        descriptor = _build_model_descriptor(entry["id"], current_loaded)

        return {
            "success": True,
            "model": descriptor,
            "warnings": warnings,
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=safe_error_detail("Failed to install custom model", e),
        )
    finally:
        custom_model_manager.cleanup_staging_dir(staging_dir)

@router.post("/test")
async def test_model(
    req: TestModelRequest,
    current_user: User = Depends(require_admin_mode),
    db: Session = Depends(get_db),
):
    """Test a model against no-thumbnail.png using live, unsaved, clamped settings."""
    saved_ext = _get_external_config()
    if req.external is not None:
        try:
            effective_ext = merge_external_settings(saved_ext, req.external.model_dump(exclude_unset=True))
        except ExternalTaggerConfigError as e:
            raise HTTPException(status_code=400, detail=e.message_key)
    else:
        effective_ext = saved_ext

    gen_thresh = clamp_threshold(req.general_threshold, 0.35)
    char_thresh = clamp_threshold(req.character_threshold, 0.85)

    if effective_ext.get("enabled"):
        try:
            validate_external_url(effective_ext.get("url") or "")
        except ExternalTaggerConfigError as e:
            raise HTTPException(status_code=400, detail=e.message_key)

        provider = effective_ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER
        try:
            png_bytes = _load_no_thumbnail_png(max_side=resolve_external_frame_max_side(req.inference_config))
        except FileNotFoundError as e:
            raise HTTPException(status_code=500, detail=str(e))

        loop = asyncio.get_event_loop()
        try:
            if provider == PROVIDER_BLOMBOORU_TAGGER:
                target_model = _resolve_external_target_model(effective_ext, req.model_name)
                default_cfg = (
                    WDTagger.get_default_config(target_model)
                    if target_model in WDTagger.AVAILABLE_MODELS
                    else ModelInferenceConfig()
                )
                saved_override = resolve_external_inference_config(effective_ext, target_model) or {}
                merged_raw = {**default_cfg.to_dict(), **saved_override, **(req.inference_config or {})}
                clamped_cfg = clamp_model_config(merged_raw, base=default_cfg)

                test_out = await loop.run_in_executor(
                    _external_io_executor,
                    lambda: create_external_client(effective_ext).test_model(
                        png_bytes=png_bytes,
                        model_name=target_model,
                        general_threshold=gen_thresh,
                        character_threshold=char_thresh,
                        hide_rating_tags=req.hide_rating_tags,
                        character_tags_first=req.character_tags_first,
                        inference_config=clamped_cfg.to_dict(),
                    ),
                )
                raw_tags = test_out.get("tags") or []
                final_tags = postprocess_predicted_tags(
                    raw_tags, db, req.blacklisted_tags, req.blacklisted_categories
                )
                return {
                    "success": True,
                    "is_external": True,
                    "external_provider": provider,
                    "model_used": test_out.get("model_used") or target_model,
                    "display_name": test_out.get("display_name") or target_model,
                    "is_custom": bool(test_out.get("is_custom", is_custom_model_id(target_model))),
                    "inference_time_ms": test_out.get("inference_time_ms", 0.0),
                    "provider": test_out.get("provider") or provider,
                    "resolved_activation": test_out.get("resolved_activation"),
                    "model_info": test_out.get("model_info"),
                    "effective_settings": {
                        "general_threshold": gen_thresh,
                        "character_threshold": char_thresh,
                        "hide_rating_tags": req.hide_rating_tags,
                        "character_tags_first": req.character_tags_first,
                        "blacklisted_tags": req.blacklisted_tags,
                        "blacklisted_categories": req.blacklisted_categories,
                        "inference_config": (test_out.get("effective_settings") or {}).get("inference_config") or clamped_cfg.to_dict(),
                    },
                    "raw_matched_count": len(raw_tags),
                    "tags": [PredictedTag(**tag) for tag in final_tags],
                    "top_raw_tags": test_out.get("top_raw_tags") or [],
                    "warnings": test_out.get("warnings") or [],
                }

            start = time.perf_counter()
            raw_payload = await loop.run_in_executor(
                _external_io_executor,
                lambda: create_external_client(effective_ext).predict_frame(png_bytes),
            )
            elapsed_ms = round((time.perf_counter() - start) * 1000.0, 1)
            try:
                parsed_items, has_scores, detected_format = parse_external_response(raw_payload)
            except ValueError as e:
                raise ExternalTaggerResponseError(str(e)) from e

            resolved = resolve_missing_categories(parsed_items, db)
            frame_filtered = filter_frame_tags(resolved, has_scores, gen_thresh, char_thresh)
            aggregated = aggregate_external_frame_tags(
                [frame_filtered],
                general_threshold=gen_thresh,
                character_threshold=char_thresh,
                consistency=1.0,
                hide_rating_tags=req.hide_rating_tags,
                character_tags_first=req.character_tags_first,
            )
            final_tags = postprocess_predicted_tags(
                aggregated, db, req.blacklisted_tags, req.blacklisted_categories
            )
            return {
                "success": True,
                "is_external": True,
                "external_provider": provider,
                "detected_format": detected_format,
                "model_used": provider,
                "display_name": provider,
                "is_custom": False,
                "inference_time_ms": elapsed_ms,
                "provider": provider,
                "resolved_activation": None,
                "model_info": None,
                "effective_settings": {
                    "general_threshold": gen_thresh,
                    "character_threshold": char_thresh,
                    "hide_rating_tags": req.hide_rating_tags,
                    "character_tags_first": req.character_tags_first,
                    "blacklisted_tags": req.blacklisted_tags,
                    "blacklisted_categories": req.blacklisted_categories,
                },
                "raw_matched_count": len(aggregated),
                "tags": [PredictedTag(**tag) for tag in final_tags],
                "top_raw_tags": [],
                "warnings": [],
            }
        except ExternalTaggerError as e:
            _raise_external_http_error(e)

    if not WDTagger.is_valid_model(req.model_name):
        raise HTTPException(status_code=400, detail="admin.ai_tagger.error_unknown_model")

    if not WDTagger.is_model_downloaded(req.model_name):
        raise HTTPException(
            status_code=400,
            detail="admin.ai_tagger.error_model_not_downloaded",
        )

    base_cfg = WDTagger.get_effective_config(req.model_name)
    clamped_cfg = clamp_model_config(req.inference_config, base=base_cfg)

    try:
        no_thumb_path = _resolve_no_thumbnail_path()
    except FileNotFoundError as e:
        raise HTTPException(status_code=500, detail=str(e))

    try:
        loop = asyncio.get_event_loop()

        def do_test():
            tagger = get_wd_tagger()
            with Image.open(no_thumb_path) as img:
                return tagger.predict_image_test(
                    image=img.copy(),
                    model_name=req.model_name,
                    config_override=clamped_cfg,
                    general_threshold=gen_thresh,
                    character_threshold=char_thresh,
                    hide_rating_tags=req.hide_rating_tags,
                    character_tags_first=req.character_tags_first,
                )

        test_out = await loop.run_in_executor(_inference_executor, do_test)
        final_tags = postprocess_predicted_tags(
            test_out["tags"], db, req.blacklisted_tags, req.blacklisted_categories
        )

        return {
            "success": True,
            "model_used": req.model_name,
            "display_name": WDTagger.get_display_name(req.model_name),
            "is_custom": is_custom_model_id(req.model_name),
            "inference_time_ms": test_out["inference_time_ms"],
            "provider": test_out["provider"],
            "resolved_activation": test_out["resolved_activation"],
            "model_info": test_out["model_info"],
            "effective_settings": {
                "general_threshold": gen_thresh,
                "character_threshold": char_thresh,
                "hide_rating_tags": req.hide_rating_tags,
                "character_tags_first": req.character_tags_first,
                "blacklisted_tags": req.blacklisted_tags,
                "blacklisted_categories": req.blacklisted_categories,
                "inference_config": clamped_cfg.to_dict(),
            },
            "raw_matched_count": len(test_out["tags"]),
            "tags": [PredictedTag(**tag) for tag in final_tags],
            "top_raw_tags": test_out["top_raw_tags"],
            "warnings": test_out["warnings"],
        }
    except ImportError as e:
        raise HTTPException(
            status_code=503,
            detail=f"AI Tagger dependencies not installed: {str(e)}",
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=safe_error_detail("Model test failed", e),
        )

@router.delete("/model/{model_name}")
async def delete_model(
    model_name: str,
    current_user: User = Depends(require_admin_mode)
):
    """Delete a downloaded built-in model from cache or uninstall a custom model and its files."""
    if ai_tagger_job_manager.is_model_in_use(model_name):
        raise HTTPException(
            status_code=409,
            detail="admin.ai_tagger.error_model_in_use_by_job",
        )

    ext = _get_external_config()
    if ext.get("enabled"):
        if (ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER) != PROVIDER_BLOMBOORU_TAGGER:
            raise HTTPException(status_code=400, detail="admin.ai_tagger.error_external_unsupported_action")
        loop = asyncio.get_event_loop()
        try:
            remote_res = await loop.run_in_executor(
                _external_io_executor,
                lambda: create_external_client(ext).delete_model(model_name),
            )
        except ExternalTaggerError as e:
            _raise_external_http_error(e, model_endpoint=True)

        current_settings = settings.WD_TAGGER_SETTINGS.copy()
        current_ext = dict(current_settings.get("external") or {})
        ext_ms = dict(current_ext.get("model_settings") or {})
        changed = False
        if model_name in ext_ms:
            ext_ms.pop(model_name, None)
            current_ext["model_settings"] = ext_ms
            changed = True
        if current_ext.get("model_name") == model_name:
            current_ext["model_name"] = ""
            changed = True
        if changed:
            current_settings["external"] = current_ext
            settings.save_settings({"wd_tagger": current_settings})
        return {
            "success": True,
            "model_name": model_name,
            "is_custom": bool(remote_res.get("is_custom", is_custom_model_id(model_name))),
            "active_model": current_ext.get("model_name") or "",
        }

    if not WDTagger.is_valid_model(model_name):
        raise HTTPException(status_code=400, detail="admin.ai_tagger.error_unknown_model")

    if is_custom_model_id(model_name):
        try:
            tagger = get_wd_tagger()
            tagger.unload_model(model_name)
            custom_model_manager.delete_model(model_name)

            current_settings = settings.WD_TAGGER_SETTINGS.copy()
            settings_changed = False
            model_settings = dict(current_settings.get("model_settings") or {})
            if model_name in model_settings:
                model_settings.pop(model_name, None)
                current_settings["model_settings"] = model_settings
                settings_changed = True
            if current_settings.get("model_name") == model_name:
                current_settings["model_name"] = DEFAULT_MODEL_NAME
                settings_changed = True
            if settings_changed:
                settings.save_settings({"wd_tagger": current_settings})

            return {
                "success": True,
                "model_name": model_name,
                "is_custom": True,
                "active_model": _resolve_valid_active_model(current_settings.get("model_name")),
            }
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Custom model '{model_name}' not found.")
        except Exception as e:
            raise HTTPException(status_code=500, detail=safe_error_detail("AI tagger error", e))

    if WDTagger.is_downloading(model_name):
        raise HTTPException(status_code=409, detail="Cannot delete a model that is currently downloading.")

    try:
        import huggingface_hub
        import shutil

        repos_to_delete = [WDTagger.AVAILABLE_MODELS[model_name]] + WDTagger.LEGACY_MODEL_VARIANTS.get(model_name, [])
        cache_info = huggingface_hub.scan_cache_dir(cache_dir=settings.MODELS_DIR)

        deleted = False
        for repo_id in repos_to_delete:
            for repo in cache_info.repos:
                if repo.repo_id == repo_id:
                    revisions = [r.commit_hash for r in repo.revisions]
                    if revisions:
                        delete_strategy = cache_info.delete_revisions(*revisions)
                        delete_strategy.execute()
                    if hasattr(repo, "repo_path") and Path(repo.repo_path).exists():
                        shutil.rmtree(repo.repo_path, ignore_errors=True)
                    deleted = True
                    break

            repo_folder_name = "models--" + repo_id.replace("/", "--")
            repo_dir = settings.MODELS_DIR / repo_folder_name
            if repo_dir.exists():
                shutil.rmtree(repo_dir, ignore_errors=True)
                deleted = True

        if not deleted:
            raise HTTPException(status_code=404, detail=f"Model '{model_name}' is not downloaded.")

        # Unload from memory if it was the active model without killing worker pools
        tagger = get_wd_tagger()
        tagger.unload_model(model_name)

        return {
            "success": True,
            "model_name": model_name,
            "is_custom": False,
            "active_model": _resolve_valid_active_model(settings.WD_TAGGER_SETTINGS.get("model_name")),
        }

    except HTTPException:
        raise
    except ImportError as e:
        raise HTTPException(status_code=503, detail=f"AI Tagger dependencies not installed: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_error_detail("AI tagger error", e))

@router.post("/download/{model_name}")
async def download_model(
    model_name: str,
    request: Request,
    current_user: User = Depends(require_admin_mode)
):
    """Download a specific built-in model with real-time streaming progress."""
    ext = _get_external_config()
    if ext.get("enabled"):
        if (ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER) != PROVIDER_BLOMBOORU_TAGGER:
            raise HTTPException(status_code=400, detail="admin.ai_tagger.error_external_unsupported_action")

        async def proxy_generate():
            queue: asyncio.Queue = asyncio.Queue()
            loop = asyncio.get_event_loop()
            done_sentinel = object()

            def run_proxy():
                try:
                    client = create_external_client(ext)
                    for raw_line in client.stream_download_model(model_name):
                        loop.call_soon_threadsafe(queue.put_nowait, raw_line)
                except ExternalTaggerError as e:
                    err_evt = f"data: {json.dumps({'type': 'error', 'error': e.message_key})}\n\n".encode("utf-8")
                    loop.call_soon_threadsafe(queue.put_nowait, err_evt)
                except Exception:
                    err_evt = f"data: {json.dumps({'type': 'error', 'error': 'notifications.error_occurred'})}\n\n".encode("utf-8")
                    loop.call_soon_threadsafe(queue.put_nowait, err_evt)
                finally:
                    loop.call_soon_threadsafe(queue.put_nowait, done_sentinel)

            loop.run_in_executor(_external_io_executor, run_proxy)
            yield SSE_HEARTBEAT
            last_sent = time.monotonic()
            while True:
                if await request.is_disconnected():
                    break
                try:
                    chunk = await asyncio.wait_for(queue.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    if time.monotonic() - last_sent >= SSE_HEARTBEAT_INTERVAL:
                        yield SSE_HEARTBEAT
                        last_sent = time.monotonic()
                    continue
                if chunk is done_sentinel:
                    break
                yield chunk
                last_sent = time.monotonic()

        return StreamingResponse(
            proxy_generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    if is_custom_model_id(model_name):
        raise HTTPException(status_code=400, detail="Custom models are stored locally and cannot be downloaded.")
    if model_name not in WDTagger.AVAILABLE_MODELS:
        raise HTTPException(status_code=400, detail="admin.ai_tagger.error_unknown_model")
    
    async def generate():
        disconnect_event = asyncio.Event()

        async def watch_disconnect():
            try:
                while not disconnect_event.is_set():
                    msg = await request.receive()
                    if msg.get("type") == "http.disconnect":
                        disconnect_event.set()
                        break
            except Exception:
                disconnect_event.set()

        disconnect_task = asyncio.create_task(watch_disconnect())
        queue = asyncio.Queue()
        loop = asyncio.get_event_loop()

        def listener(data: dict):
            loop.call_soon_threadsafe(queue.put_nowait, data)

        task, is_new = WDTagger.register_download(model_name)
        task.add_listener(listener)

        if is_new:
            def run_download():
                tagger = None
                try:
                    tagger = get_wd_tagger()
                    tagger.ensure_loaded(
                        model_name,
                        is_cancelled=task.is_cancelled,
                        progress_callback=task.notify
                    )
                    batch_size = tagger.get_optimal_batch_size(model_name)
                    task.notify({
                        "type": "complete",
                        "model": model_name,
                        "optimal_batch_size": batch_size,
                        "message": f"Model {model_name} downloaded and loaded successfully"
                    })
                except DownloadCancelledException:
                    task.cancelled = True
                    task.notify({"type": "cancelled"})
                except Exception as e:
                    task.notify({"type": "error", "error": str(e)})
                finally:
                    WDTagger.unregister_download(model_name)
                    if tagger is not None:
                        tagger._reset_idle_timer()

            loop.run_in_executor(_inference_executor, run_download)

        try:
            # Flush headers immediately
            yield SSE_HEARTBEAT
            last_sent = time.monotonic()

            while True:
                if disconnect_event.is_set():
                    break
                
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.2)
                except asyncio.TimeoutError:
                    if not WDTagger.is_downloading(model_name) and queue.empty():
                        break
                    if time.monotonic() - last_sent >= SSE_HEARTBEAT_INTERVAL:
                        yield SSE_HEARTBEAT
                        last_sent = time.monotonic()
                    continue

                yield f"data: {json.dumps(item)}\n\n"
                last_sent = time.monotonic()
                
                if item.get("type") in ("complete", "error", "cancelled"):
                    break

        except (asyncio.CancelledError, GeneratorExit):
            disconnect_event.set()
        finally:
            disconnect_event.set()
            task.remove_listener(listener)
            if disconnect_task and not disconnect_task.done():
                disconnect_task.cancel()

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )

@router.post("/cancel-download")
async def cancel_active_downloads(current_user: User = Depends(require_admin_mode)):
    """Cancel all active model downloads."""
    ext = _get_external_config()
    if ext.get("enabled"):
        if (ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER) != PROVIDER_BLOMBOORU_TAGGER:
            raise HTTPException(status_code=400, detail="admin.ai_tagger.error_external_unsupported_action")
        loop = asyncio.get_event_loop()
        try:
            await loop.run_in_executor(_external_io_executor, lambda: create_external_client(ext).cancel_all_downloads())
            return {"success": True}
        except ExternalTaggerError as e:
            _raise_external_http_error(e)
    WDTagger.cancel_all_downloads()
    return {"success": True}

@router.post("/download/{model_name}/cancel")
async def cancel_model_download(
    model_name: str,
    current_user: User = Depends(require_admin_mode)
):
    """Cancel an active model download."""
    ext = _get_external_config()
    if ext.get("enabled"):
        if (ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER) != PROVIDER_BLOMBOORU_TAGGER:
            raise HTTPException(status_code=400, detail="admin.ai_tagger.error_external_unsupported_action")
        loop = asyncio.get_event_loop()
        try:
            await loop.run_in_executor(_external_io_executor, lambda: create_external_client(ext).cancel_download(model_name))
            return {"success": True}
        except ExternalTaggerError as e:
            _raise_external_http_error(e)
    WDTagger.cancel_download(model_name)
    return {"success": True}

@router.post("/predict/{media_id}", response_model=PredictTagsResponse)
async def predict_tags(
    media_id: int,
    request: PredictTagsRequest = PredictTagsRequest(),
    current_user: User = Depends(require_admin_mode),
    db: Session = Depends(get_db)
):
    """Predict tags for a single media item."""
    ext = _get_external_config()
    ext_enabled = bool(ext.get("enabled"))
    effective_model = request.model_name

    if ext_enabled:
        try:
            validate_external_url(ext.get("url") or "")
        except ExternalTaggerConfigError as e:
            raise HTTPException(status_code=400, detail=e.message_key)
        effective_model = _resolve_external_target_model(ext, request.model_name)
    elif not WDTagger.is_valid_model(request.model_name):
        raise HTTPException(status_code=400, detail="admin.ai_tagger.error_unknown_model")

    media = db.query(Media).filter(Media.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="common.media_not_found")
    
    file_path = find_media_file(media.filename)
    
    if not file_path:
        raise HTTPException(
            status_code=404, 
            detail="common.media_not_found"
        )
    
    try:
        loop = asyncio.get_event_loop()
        predictions = None
        model_used = effective_model

        if ext_enabled:
            try:
                predictions = await loop.run_in_executor(
                    _external_io_executor,
                    lambda: _predict_single_file_external(
                        str(file_path),
                        media.duration,
                        ext,
                        effective_model,
                        request.general_threshold,
                        request.character_threshold,
                        request.hide_rating_tags,
                        request.character_tags_first,
                        db,
                    ),
                )
            except (ExternalTaggerUnreachableError, ExternalTaggerTimeoutError) as e:
                can_fb, fallback_model = _can_fallback_locally(ext)
                if can_fb and fallback_model:
                    model_used = fallback_model
                else:
                    _raise_external_http_error(e)
            except ExternalTaggerError as e:
                _raise_external_http_error(e)

        if predictions is None:
            def do_predict():
                tagger = get_wd_tagger()
                tagger.ensure_loaded(model_used)
                return tagger.predict_from_file(
                    str(file_path),
                    general_threshold=request.general_threshold,
                    character_threshold=request.character_threshold,
                    hide_rating_tags=request.hide_rating_tags,
                    character_tags_first=request.character_tags_first,
                    model_name=model_used,
                    duration=media.duration,
                )
            predictions = await loop.run_in_executor(_inference_executor, do_predict)
        
        blacklisted_tags = settings.WD_TAGGER_SETTINGS.get("blacklisted_tags", [])
        blacklisted_categories = settings.WD_TAGGER_SETTINGS.get("blacklisted_categories", [])
        final_predictions = postprocess_predicted_tags(
            predictions, db, blacklisted_tags, blacklisted_categories
        )
        
        return PredictTagsResponse(
            media_id=media_id,
            tags=[PredictedTag(**tag) for tag in final_predictions],
            model_used=model_used
        )
    
    except HTTPException:
        raise
    except ImportError as e:
        raise HTTPException(
            status_code=503,
            detail=f"AI Tagger dependencies not installed: {str(e)}"
        )
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=safe_error_detail("Error predicting tags", e)
        )

@router.post("/predict-batch", response_model=BatchPredictResponse)
async def predict_tags_batch(
    request: BatchPredictRequest,
    current_user: User = Depends(require_admin_mode),
    db: Session = Depends(get_db)
):
    """
    Predict tags for multiple media items using efficient batch processing.
    """
    ext = _get_external_config()
    ext_enabled = bool(ext.get("enabled"))
    effective_model = request.model_name

    if ext_enabled:
        try:
            validate_external_url(ext.get("url") or "")
        except ExternalTaggerConfigError as e:
            raise HTTPException(status_code=400, detail=e.message_key)
        effective_model = _resolve_external_target_model(ext, request.model_name)
    elif not WDTagger.is_valid_model(request.model_name):
        raise HTTPException(status_code=400, detail="admin.ai_tagger.error_unknown_model")

    start_time = time.time()
    
    if not request.media_ids:
        return BatchPredictResponse(
            results=[],
            failed_ids=[],
            model_used=effective_model,
            processing_time_ms=0
        )
    
    max_batch = 200
    if len(request.media_ids) > max_batch:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum batch size is {max_batch}. Got {len(request.media_ids)}."
        )
    
    # Fetch all media records at once
    media_records = db.query(Media).filter(Media.id.in_(request.media_ids)).all()
    media_map = {m.id: m for m in media_records}
    
    # Build file path list
    file_info = []
    not_found = []
    
    for media_id in request.media_ids:
        if media_id not in media_map:
            not_found.append(media_id)
            continue
        
        media = media_map[media_id]
        file_path = find_media_file(media.filename)
        
        if not file_path:
            not_found.append(media_id)
            continue
        
        file_info.append((media_id, str(file_path), media.duration))
    
    if not file_info:
        return BatchPredictResponse(
            results=[],
            failed_ids=not_found,
            model_used=effective_model,
            processing_time_ms=(time.time() - start_time) * 1000
        )
    
    try:
        loop = asyncio.get_event_loop()
        blacklisted_tags = settings.WD_TAGGER_SETTINGS.get("blacklisted_tags", [])
        blacklisted_categories = settings.WD_TAGGER_SETTINGS.get("blacklisted_categories", [])
        results: List[PredictTagsResponse] = []
        pending = list(file_info)
        use_external = ext_enabled
        local_model_name = effective_model
        model_used = effective_model

        while pending:
            if use_external:
                fell_back = False
                for idx, (media_id, fp, duration) in enumerate(pending):
                    try:
                        raw_tags = await loop.run_in_executor(
                            _external_io_executor,
                            lambda f=fp, d=duration: _predict_single_file_external(
                                f,
                                d,
                                ext,
                                effective_model,
                                request.general_threshold,
                                request.character_threshold,
                                request.hide_rating_tags,
                                request.character_tags_first,
                                db,
                            ),
                        )
                        final_tags = postprocess_predicted_tags(
                            raw_tags, db, blacklisted_tags, blacklisted_categories
                        )
                        model_used = effective_model
                        results.append(PredictTagsResponse(
                            media_id=media_id,
                            tags=[PredictedTag(**tag) for tag in final_tags],
                            model_used=effective_model
                        ))
                    except (ExternalTaggerUnreachableError, ExternalTaggerTimeoutError) as e:
                        can_fb, fallback_model = _can_fallback_locally(ext)
                        if can_fb and fallback_model:
                            local_model_name = fallback_model
                            model_used = fallback_model
                            pending = pending[idx:]
                            use_external = False
                            fell_back = True
                            break
                        _raise_external_http_error(e)
                    except ExternalTaggerError as e:
                        _raise_external_http_error(e)
                if not fell_back:
                    pending = []
                continue

            next_probe_at = time.monotonic() + EXTERNAL_RECOVERY_PROBE_INTERVAL if ext_enabled else None

            def load_local_and_batch_size():
                tagger = get_wd_tagger()
                tagger.ensure_loaded(local_model_name)
                return max(1, int(tagger.get_optimal_batch_size(local_model_name)))

            local_chunk_size = await loop.run_in_executor(_inference_executor, load_local_and_batch_size)
            chunk_step = local_chunk_size if ext_enabled else len(pending)
            offset = 0
            recovered = False

            while offset < len(pending):
                if ext_enabled and offset > 0 and next_probe_at is not None and time.monotonic() >= next_probe_at:
                    next_probe_at = time.monotonic() + EXTERNAL_RECOVERY_PROBE_INTERVAL
                    is_online = await loop.run_in_executor(_external_io_executor, probe_external_server, ext)
                    if is_online:
                        pending = pending[offset:]
                        use_external = True
                        recovered = True
                        break

                chunk = pending[offset:offset + chunk_step]
                offset += len(chunk)

                def do_batch_predict(chunk_items=chunk):
                    tagger = get_wd_tagger()
                    tagger.ensure_loaded(local_model_name)
                    file_paths = [fp for _, fp, _ in chunk_items]
                    return tagger.predict_from_files_batch(
                        file_paths,
                        general_threshold=request.general_threshold,
                        character_threshold=request.character_threshold,
                        hide_rating_tags=request.hide_rating_tags,
                        character_tags_first=request.character_tags_first,
                        model_name=local_model_name
                    )

                predictions = await loop.run_in_executor(_inference_executor, do_batch_predict)
                path_to_media_id = {fp: mid for mid, fp, _ in chunk}
                for file_path, tags in predictions:
                    media_id = path_to_media_id.get(file_path)
                    if media_id is not None:
                        final_tags = postprocess_predicted_tags(
                            tags, db, blacklisted_tags, blacklisted_categories
                        )
                        model_used = local_model_name
                        results.append(PredictTagsResponse(
                            media_id=media_id,
                            tags=[PredictedTag(**tag) for tag in final_tags],
                            model_used=local_model_name
                        ))

            if not recovered:
                pending = []
        
        processing_time = (time.time() - start_time) * 1000
        
        return BatchPredictResponse(
            results=results,
            failed_ids=not_found,
            model_used=model_used,
            processing_time_ms=processing_time
        )
    
    except HTTPException:
        raise
    except ImportError as e:
        raise HTTPException(
            status_code=503,
            detail=f"AI Tagger dependencies not installed: {str(e)}"
        )
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=safe_error_detail("Error predicting tags", e)
        )

@router.post("/predict-stream")
async def predict_tags_stream(
    request: Request,
    batch_request: BatchPredictRequest,
    current_user: User = Depends(require_admin_mode),
    db: Session = Depends(get_db)
):
    """Stream prediction results using Server-Sent Events."""
    ext = _get_external_config()
    ext_enabled = bool(ext.get("enabled"))
    effective_model = batch_request.model_name

    if ext_enabled:
        try:
            validate_external_url(ext.get("url") or "")
        except ExternalTaggerConfigError as e:
            raise HTTPException(status_code=400, detail=e.message_key)
        effective_model = _resolve_external_target_model(ext, batch_request.model_name)
    elif not WDTagger.is_valid_model(batch_request.model_name):
        raise HTTPException(status_code=400, detail="admin.ai_tagger.error_unknown_model")

    if not batch_request.media_ids:
        async def empty_stream():
            yield f"data: {json.dumps({'complete': True, 'total': 0})}\n\n"
        return StreamingResponse(empty_stream(), media_type="text/event-stream")
    
    # Fetch media records in chunks to handle very large selections
    media_map = {}
    existing_tags_map = {}
    for i in range(0, len(batch_request.media_ids), 500):
        chunk = batch_request.media_ids[i:i + 500]
        records = db.query(Media).options(selectinload(Media.tags)).filter(Media.id.in_(chunk)).all()
        for m in records:
            media_map[m.id] = m
            existing_tags_map[m.id] = {t.name.lower() for t in (m.tags or []) if t.name}
    
    # Build file info
    file_info = []
    failed_ids = []
    
    for media_id in batch_request.media_ids:
        if media_id not in media_map:
            failed_ids.append(media_id)
            continue
        
        media = media_map[media_id]
        file_path = find_media_file(media.filename)
        
        if file_path:
            path_str = str(file_path)
            file_info.append((media_id, path_str, media.duration))
        else:
            failed_ids.append(media_id)

    settings_snapshot = ai_tagger_job_manager.build_settings_snapshot(
        model_name=effective_model,
        general_threshold=batch_request.general_threshold,
        character_threshold=batch_request.character_threshold,
        hide_rating_tags=batch_request.hide_rating_tags,
        character_tags_first=batch_request.character_tags_first,
    )
    stream_session = ai_tagger_job_manager.register_foreground_stream(
        batch_request.media_ids,
        settings_snapshot,
    )
    
    async def generate():
        # Flush headers immediately and announce stream session for background handoff
        yield SSE_HEARTBEAT
        yield f"data: {json.dumps({'type': 'session', 'stream_id': stream_session.stream_id})}\n\n"

        # Send failed items first
        for media_id in failed_ids:
            stream_session.record_error(media_id, "File not found")
            event = {
                "type": "error",
                "media_id": media_id,
                "error": "File not found"
            }
            yield f"data: {json.dumps(event)}\n\n"
            await asyncio.sleep(0)
        
        if not file_info:
            ai_tagger_job_manager.unregister_foreground_stream(stream_session.stream_id)
            yield f"data: {json.dumps({'type': 'complete', 'total': 0})}\n\n"
            return
        
        disconnect_event = asyncio.Event()

        async def watch_disconnect():
            try:
                while not disconnect_event.is_set():
                    msg = await request.receive()
                    if msg.get("type") == "http.disconnect":
                        disconnect_event.set()
                        break
            except Exception:
                disconnect_event.set()

        disconnect_task = asyncio.create_task(watch_disconnect())

        tagger = None
        cancel_pending = None
        try:
            loop = asyncio.get_event_loop()
            is_stopped = lambda: disconnect_event.is_set() or stream_session.promoted_event.is_set()
            total = len(file_info)
            processed = 0
            blacklisted_tags = settings.WD_TAGGER_SETTINGS.get("blacklisted_tags", [])
            blacklisted_categories = settings.WD_TAGGER_SETTINGS.get("blacklisted_categories", [])
            multi_frame = get_multi_frame_settings()

            pending_file_info = list(file_info)
            use_external = ext_enabled
            local_model_name = effective_model

            while pending_file_info:
                if use_external:
                    provider = ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER
                    inf_cfg = resolve_external_inference_config(ext, effective_model) if provider == PROVIDER_BLOMBOORU_TAGGER else None
                    max_side = resolve_external_frame_max_side(inf_cfg)
                    batch_size = resolve_external_batch_size(provider, inf_cfg)
                    client = create_external_client(ext)
                    fell_back = False

                    for idx, (media_id, fp, duration) in enumerate(pending_file_info):
                        if is_stopped() or await request.is_disconnected():
                            disconnect_event.set()
                            return

                        encoded_frames = None
                        timestamps = None
                        async for finished, value in run_with_heartbeat(
                            loop.run_in_executor(
                                _external_io_executor,
                                lambda f=fp, d=duration: prepare_external_frames_with_timestamps(
                                    f, multi_frame, max_side=max_side, is_cancelled=is_stopped, duration=d
                                ),
                            )
                        ):
                            if finished:
                                encoded_frames, timestamps = value
                            else:
                                yield value

                        if is_stopped():
                            return

                        if not encoded_frames:
                            processed += 1
                            stream_session.record_result(media_id, [], has_new_tags=False)
                            yield f"data: {json.dumps({'type': 'result', 'media_id': media_id, 'tags': [], 'progress': processed, 'total': total})}\n\n"
                            await asyncio.sleep(0)
                            continue

                        frames_total = len(encoded_frames)
                        collected_frame_tags: List[List[Dict[str, Any]]] = []
                        if frames_total > 1:
                            if timestamps and len(timestamps) > 1:
                                stream_session.update_external_frame_checkpoint(media_id, timestamps, collected_frame_tags)
                            yield f"data: {json.dumps({'type': 'frame_progress', 'media_id': media_id, 'frames_done': 0, 'frames_total': frames_total})}\n\n"

                        try:
                            for offset in range(0, frames_total, batch_size):
                                if is_stopped() or await request.is_disconnected():
                                    disconnect_event.set()
                                    return
                                png_chunk = encoded_frames[offset:offset + batch_size]
                                chunk_tags = None
                                async for finished, value in run_with_heartbeat(
                                    loop.run_in_executor(
                                        _external_io_executor,
                                        lambda c=png_chunk: infer_external_frame_batch(
                                            client=client,
                                            provider=provider,
                                            png_frames=c,
                                            model_name=effective_model,
                                            general_threshold=batch_request.general_threshold,
                                            character_threshold=batch_request.character_threshold,
                                            character_tags_first=batch_request.character_tags_first,
                                            db=db if provider != PROVIDER_BLOMBOORU_TAGGER else None,
                                            inference_config=inf_cfg,
                                        ),
                                    )
                                ):
                                    if finished:
                                        chunk_tags = value
                                    else:
                                        yield value

                                if is_stopped():
                                    return
                                collected_frame_tags.extend(chunk_tags or [])
                                if frames_total > 1:
                                    if timestamps and len(timestamps) > 1:
                                        stream_session.update_external_frame_checkpoint(media_id, timestamps, collected_frame_tags)
                                    yield f"data: {json.dumps({'type': 'frame_progress', 'media_id': media_id, 'frames_done': len(collected_frame_tags), 'frames_total': frames_total})}\n\n"
                        except (ExternalTaggerUnreachableError, ExternalTaggerTimeoutError) as e:
                            can_fb, fallback_model = _can_fallback_locally(ext)
                            if can_fb and fallback_model:
                                stream_session.clear_frame_checkpoint(media_id)
                                local_model_name = fallback_model
                                pending_file_info = pending_file_info[idx:]
                                use_external = False
                                fell_back = True
                                break
                            if not is_stopped():
                                yield f"data: {json.dumps({'type': 'error', 'error': e.message_key})}\n\n"
                            return
                        except ExternalTaggerError as e:
                            if not is_stopped():
                                yield f"data: {json.dumps({'type': 'error', 'error': e.message_key})}\n\n"
                            return

                        if fell_back:
                            break

                        tags = aggregate_external_frame_tags(
                            collected_frame_tags,
                            batch_request.general_threshold,
                            batch_request.character_threshold,
                            multi_frame.consistency,
                            batch_request.hide_rating_tags,
                            batch_request.character_tags_first,
                        )
                        processed += 1
                        final_tags = postprocess_predicted_tags(
                            tags, db, blacklisted_tags, blacklisted_categories
                        )
                        cur_tags = existing_tags_map.get(media_id, set())
                        has_new = any((t.get("name") or "").replace(" ", "_").lower() not in cur_tags for t in final_tags)
                        stream_session.record_result(media_id, final_tags, has_new_tags=has_new)
                        yield f"data: {json.dumps({'type': 'result', 'media_id': media_id, 'tags': final_tags, 'progress': processed, 'total': total})}\n\n"
                        await asyncio.sleep(0)

                    if not fell_back:
                        pending_file_info = []
                    continue

                tagger = get_wd_tagger()

                def load_model():
                    tagger.ensure_loaded(local_model_name, is_cancelled=is_stopped)

                async for finished, value in run_with_heartbeat(
                    loop.run_in_executor(_inference_executor, load_model)
                ):
                    if not finished:
                        yield value

                cfg = tagger._resolve_loaded_config()

                max_stream_batch = tagger.get_optimal_batch_size(local_model_name)
                target_size = 1

                units = [
                    {"media_id": media_id, "path": fp, "duration": duration, "future": None,
                     "timestamps": None, "frames_total": 0, "scores": []}
                    for media_id, fp, duration in pending_file_info
                ]
                local_total = len(units)
                prefetch = max(1, getattr(tagger, "_num_preprocess_workers", 2))
                next_submit = 0
                next_collect = 0
                frame_queue: deque = deque()
                recovering_to_external = False
                ran_local_batch = False
                next_external_probe_at = time.monotonic() + EXTERNAL_RECOVERY_PROBE_INTERVAL if ext_enabled else None

                def submit_next():
                    nonlocal next_submit
                    while next_submit < local_total and next_submit < next_collect + prefetch:
                        unit = units[next_submit]
                        unit["future"] = tagger.submit_prepare_frames_with_timestamps(
                            unit["path"], cfg, multi_frame, is_stopped, unit["duration"],
                        )
                        next_submit += 1

                def cancel_pending():
                    for unit in units:
                        fut = unit.get("future")
                        if fut is not None and not fut.done():
                            fut.cancel()

                def result_event(unit, tags):
                    nonlocal processed
                    processed += 1
                    final_tags = postprocess_predicted_tags(
                        tags, db, blacklisted_tags, blacklisted_categories
                    )
                    unit["scores"] = []
                    cur_tags = existing_tags_map.get(unit["media_id"], set())
                    has_new = any((t.get("name") or "").replace(" ", "_").lower() not in cur_tags for t in final_tags)
                    stream_session.record_result(unit["media_id"], final_tags, has_new_tags=has_new)
                    return f"data: {json.dumps({'type': 'result', 'media_id': unit['media_id'], 'tags': final_tags, 'progress': processed, 'total': total})}\n\n"

                def frame_progress_event(unit):
                    return f"data: {json.dumps({'type': 'frame_progress', 'media_id': unit['media_id'], 'frames_done': len(unit['scores']), 'frames_total': unit['frames_total']})}\n\n"

                submit_next()

                while True:
                    if is_stopped() or await request.is_disconnected():
                        disconnect_event.set()
                        cancel_pending()
                        return

                    if (
                        ext_enabled
                        and ran_local_batch
                        and not recovering_to_external
                        and next_collect < local_total
                        and next_external_probe_at is not None
                        and time.monotonic() >= next_external_probe_at
                    ):
                        next_external_probe_at = time.monotonic() + EXTERNAL_RECOVERY_PROBE_INTERVAL
                        is_online = False
                        async for finished, value in run_with_heartbeat(
                            loop.run_in_executor(_external_io_executor, probe_external_server, ext)
                        ):
                            if finished:
                                is_online = bool(value)
                            else:
                                yield value
                        if is_stopped() or await request.is_disconnected():
                            disconnect_event.set()
                            cancel_pending()
                            return
                        if is_online:
                            recovering_to_external = True
                            cancel_pending()

                    # Fill the frame queue up to the current batch size
                    while not recovering_to_external and len(frame_queue) < target_size and next_collect < local_total:
                        unit_index = next_collect
                        unit = units[unit_index]
                        prepared = None
                        timestamps = None
                        async for finished, value in run_with_heartbeat(asyncio.wrap_future(unit["future"])):
                            if finished:
                                _, prepared, timestamps = value
                            else:
                                yield value
                        unit["future"] = None
                        unit["timestamps"] = timestamps
                        next_collect += 1
                        submit_next()

                        if is_stopped():
                            cancel_pending()
                            return

                        if not prepared:
                            yield result_event(unit, [])
                            await asyncio.sleep(0)
                            continue

                        unit["frames_total"] = len(prepared)
                        if timestamps and len(timestamps) > 1:
                            stream_session.update_frame_checkpoint(unit["media_id"], timestamps, unit["scores"])
                        for frame in prepared:
                            frame_queue.append((unit_index, frame))
                        if len(prepared) > 1:
                            yield frame_progress_event(unit)

                    if not frame_queue:
                        break

                    batch_count = min(target_size, len(frame_queue))
                    batch_items = [frame_queue.popleft() for _ in range(batch_count)]
                    batch_frames = [frame for _, frame in batch_items]

                    def do_infer():
                        return tagger.infer_frame_batch(batch_frames, config=cfg, model_name=local_model_name)

                    probs = None
                    async for finished, value in run_with_heartbeat(
                        loop.run_in_executor(_inference_executor, do_infer)
                    ):
                        if finished:
                            probs = value
                        else:
                            yield value
                    ran_local_batch = True

                    if is_stopped() or await request.is_disconnected():
                        disconnect_event.set()
                        cancel_pending()
                        return

                    touched: List[int] = []
                    for (unit_index, _), row in zip(batch_items, probs):
                        units[unit_index]["scores"].append(row)
                        if unit_index not in touched:
                            touched.append(unit_index)

                    for unit_index in touched:
                        unit = units[unit_index]
                        if unit["frames_total"] > 1:
                            stream_session.update_frame_checkpoint(unit["media_id"], unit["timestamps"], unit["scores"])
                            yield frame_progress_event(unit)
                        if len(unit["scores"]) >= unit["frames_total"]:
                            tags = tagger.aggregate_scores(
                                np.stack(unit["scores"], axis=0),
                                batch_request.general_threshold,
                                batch_request.character_threshold,
                                batch_request.hide_rating_tags,
                                batch_request.character_tags_first,
                                multi_frame=multi_frame,
                            )
                            yield result_event(unit, tags)
                        await asyncio.sleep(0)

                    target_size = tagger.next_batch_size(target_size, max_stream_batch)

                cancel_pending()
                if recovering_to_external:
                    pending_file_info = [
                        (u["media_id"], u["path"], u["duration"])
                        for u in units[next_collect:]
                    ]
                    use_external = True
                else:
                    pending_file_info = []
            
            # Completion event
            if not is_stopped():
                yield f"data: {json.dumps({'type': 'complete', 'total': processed})}\n\n"
            
        except (asyncio.CancelledError, GeneratorExit):
            disconnect_event.set()
            return
        except Exception as e:
            if not disconnect_event.is_set() and not stream_session.promoted_event.is_set():
                yield f"data: {json.dumps({'type': 'error', 'error': str(e)})}\n\n"
        finally:
            disconnect_event.set()
            ai_tagger_job_manager.unregister_foreground_stream(stream_session.stream_id)
            if cancel_pending is not None:
                cancel_pending()
            if disconnect_task and not disconnect_task.done():
                disconnect_task.cancel()
            if tagger is not None:
                tagger._reset_idle_timer()
    
    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        }
    )

@router.post("/load")
async def load_model(
    request: Request,
    model_name: str = Query(default=DEFAULT_MODEL_NAME),
    current_user: User = Depends(require_admin_mode)
):
    """Pre-load a specific model."""
    ext = _get_external_config()
    if ext.get("enabled"):
        provider = ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER
        if provider != PROVIDER_BLOMBOORU_TAGGER:
            return {
                "success": True,
                "model": model_name,
                "optimal_batch_size": 1,
                "message": "External provider ready",
            }
        loop = asyncio.get_event_loop()
        try:
            return await loop.run_in_executor(
                _external_io_executor,
                lambda: create_external_client(ext).load_model(model_name),
            )
        except ExternalTaggerError as e:
            _raise_external_http_error(e)

    if not WDTagger.is_valid_model(model_name):
        raise HTTPException(status_code=400, detail="admin.ai_tagger.error_unknown_model")

    disconnect_event = asyncio.Event()

    async def watch_disconnect():
        try:
            while not disconnect_event.is_set():
                msg = await request.receive()
                if msg.get("type") == "http.disconnect":
                    disconnect_event.set()
                    break
        except Exception:
            disconnect_event.set()

    disconnect_task = asyncio.create_task(watch_disconnect())
    tagger = None

    try:
        tagger = get_wd_tagger()
        loop = asyncio.get_event_loop()
        
        def load():
            tagger.ensure_loaded(model_name, is_cancelled=lambda: disconnect_event.is_set())
            return tagger.get_optimal_batch_size(model_name)
        
        batch_size = await loop.run_in_executor(_inference_executor, load)
        
        if disconnect_event.is_set():
            raise HTTPException(status_code=499, detail="Load cancelled")
            
        return {
            "success": True,
            "model": model_name,
            "optimal_batch_size": batch_size,
            "message": f"Model {model_name} loaded successfully"
        }
        
    except (asyncio.CancelledError, GeneratorExit, DownloadCancelledException):
        disconnect_event.set()
        raise HTTPException(status_code=499, detail="Load cancelled")
    except ImportError as e:
        raise HTTPException(
            status_code=503,
            detail=f"AI Tagger dependencies not installed: {str(e)}"
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=safe_error_detail("Invalid model", e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_error_detail("Failed to load model", e))
    finally:
        disconnect_event.set()
        if disconnect_task and not disconnect_task.done():
            disconnect_task.cancel()
        if tagger is not None:
            tagger._reset_idle_timer()
