from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ...auth import require_admin_mode
from ...config import settings
from ...database import get_db
from ...models import User
from ...schemas import SettingsUpdate
from ...services.custom_background import (
    cleanup_orphaned_custom_backgrounds,
    get_background_file_path,
    sanitize_custom_background_dict,
)
from ...themes import theme_registry
from ...utils.cache import invalidate_media_cache

router = APIRouter()

@router.get("/settings")
async def get_settings(current_user: User = Depends(require_admin_mode)):
    """Get current settings"""
    safe_settings = settings.settings.copy()
    if "database" in safe_settings:
        safe_settings["database"] = {**safe_settings["database"], "password": "***"}
    if "redis" in safe_settings:
        safe_settings["redis"] = {**safe_settings["redis"], "password": "***"}
    if "shared_tags" in safe_settings:
        safe_settings["shared_tags"] = {**safe_settings["shared_tags"], "password": "***"}
    if "wd_tagger" in safe_settings and isinstance(safe_settings["wd_tagger"], dict):
        wd_copy = dict(safe_settings["wd_tagger"])
        if isinstance(wd_copy.get("external"), dict):
            ext_copy = dict(wd_copy["external"])
            if ext_copy.get("api_key"):
                ext_copy["api_key"] = "***"
            wd_copy["external"] = ext_copy
        safe_settings["wd_tagger"] = wd_copy
    safe_settings.pop("secret_key", None)
    safe_settings["custom_background"] = settings.CUSTOM_BACKGROUND
    return safe_settings

@router.post("/test-redis")
async def test_redis(data: dict, current_user: User = Depends(require_admin_mode)):
    """Test Redis connection"""
    import redis
    try:
        host = data.get('host', 'redis')
        port = data.get('port', 6379)
        db = data.get('db', 0)
        password = data.get('password')
        if password == "***":
            password = settings.REDIS_PASSWORD

        client = redis.Redis(
            host=host,
            port=port,
            db=db,
            password=password,
            decode_responses=True,
            socket_connect_timeout=2
        )
        client.ping()
        return {"success": True, "message_key": "notifications.admin.redis_connection_successful"}
    except Exception as e:
        return {"success": False, "message_key": "notifications.admin.redis_connection_failed", "error": str(e)}

@router.patch("/settings")
async def update_settings(
    updates: SettingsUpdate,
    current_user: User = Depends(require_admin_mode),
):
    """Update settings"""
    update_dict = updates.dict(exclude_unset=True)
    
    if "redis" in update_dict and update_dict["redis"].get("password") == "***":
        update_dict["redis"]["password"] = settings.REDIS_PASSWORD
    
    if "shared_tags" in update_dict and update_dict["shared_tags"].get("password") == "***":
        update_dict["shared_tags"]["password"] = settings.SHARED_TAG_DB_PASSWORD

    if "wd_tagger" in update_dict and isinstance(update_dict["wd_tagger"], dict):
        ext_upd = update_dict["wd_tagger"].get("external")
        if isinstance(ext_upd, dict) and ext_upd.get("api_key") == "***":
            ext_upd["api_key"] = (settings.WD_TAGGER_SETTINGS.get("external") or {}).get("api_key", "")

    custom_bg_updated = "custom_background" in update_dict
    if custom_bg_updated:
        bg_data = sanitize_custom_background_dict(update_dict["custom_background"])
        uploaded_fname = bg_data.get("uploaded_filename")
        if uploaded_fname is not None:
            if get_background_file_path(uploaded_fname) is None:
                raise HTTPException(
                    status_code=400,
                    detail="Uploaded background file not found",
                )
            bg_data["media_id"] = None
        if bg_data.get("enabled") and not bg_data.get("media_id") and not bg_data.get("uploaded_filename"):
            bg_data["enabled"] = False
        update_dict["custom_background"] = bg_data

    settings.save_settings(update_dict)

    if custom_bg_updated:
        cleanup_orphaned_custom_backgrounds(
            active_filename=update_dict["custom_background"].get("uploaded_filename"),
            max_age_seconds=0,
        )
    
    from ...redis_client import redis_cache
    if "redis" in update_dict:
        redis_cache._enabled = settings.REDIS_ENABLED
        redis_cache._client = None
    
    if "shared_tags" in update_dict:
        from ...database import init_shared_db, reconnect_shared_db
        reconnect_shared_db()
        if settings.SHARED_TAGS_ENABLED:
            init_shared_db()
        
    if "similarity_weights" in update_dict:
        from ...services.similarity import similarity_index, schedule_rebuild
        import asyncio
        new_weights = {k: float(v) for k, v in update_dict["similarity_weights"].items()}
        if similarity_index.update_weights(new_weights):
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(schedule_rebuild(delay_seconds=0.0))
            except RuntimeError:
                pass

    if "booru_proxy_url" in update_dict:
        from ...services.booru import clear_client_cache
        clear_client_cache()

    invalidate_media_cache(rebuild_similarity=False)
        
    return {"message_key": "notifications.admin.settings_updated"}

@router.get("/themes")
async def get_themes():
    """Get all available themes"""
    themes = theme_registry.get_all_themes()
    return {
        "themes": [theme.to_dict() for theme in themes],
        "current_theme": settings.CURRENT_THEME
    }

@router.get("/languages")
async def get_languages():
    """Get all available languages"""
    from ...translations import language_registry
    languages = language_registry.get_all_languages()
    return {
        "languages": [lang.to_dict() for lang in languages],
        "current_language": settings.CURRENT_LANGUAGE
    }

@router.get("/translations")
async def get_translations(lang: str = None):
    """Get translation strings for the current or specified language"""
    from ...translations import translation_helper
    target_lang = lang or settings.CURRENT_LANGUAGE
    return translation_helper.get_translations(target_lang)

@router.get("/cache-stats")
async def get_cache_stats(current_user: User = Depends(require_admin_mode)):
    """Get stripped-media cache statistics (file count and total size)."""
    from ...utils.media_helpers import get_stripped_cache_stats
    return get_stripped_cache_stats()

@router.post("/clear-cache")
async def clear_cache(
    current_user: User = Depends(require_admin_mode),
    db: Session = Depends(get_db)
):
    """Manually clear dead stripped-media cache files."""
    from ...utils.media_helpers import cleanup_dead_media_cache
    deleted = cleanup_dead_media_cache(db)
    return {"deleted": deleted}
