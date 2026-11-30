import functools
import ipaddress
import json
import os
from pathlib import Path
from typing import FrozenSet, List, Optional, Union

from dotenv import load_dotenv
from sqlalchemy.engine import URL

load_dotenv()

APP_VERSION = "2.1.0"
SCHEMA_VERSION = 19

class Settings:
    def __init__(self):
        self.BASE_DIR = Path(__file__).resolve().parent.parent.parent
        self.MEDIA_DIR = self.BASE_DIR / "media"
        self.ORIGINAL_DIR = self.MEDIA_DIR / "original"
        self.THUMBNAIL_DIR = self.MEDIA_DIR / "thumbnails"
        self.TRANSCODED_DIR = self.MEDIA_DIR / "transcoded"
        self.CACHE_DIR = self.MEDIA_DIR / "cache"
        self.STRIPPED_CACHE_DIR = self.CACHE_DIR / "stripped"
        self.DATA_DIR = self.BASE_DIR / "data"
        self.MODELS_DIR = self.DATA_DIR / "models"
        self.CUSTOM_MODELS_DIR = self.DATA_DIR / "custom_models"
        self.AI_TAGGER_JOBS_DIR = self.DATA_DIR / "ai_tagger_jobs"
        self.CUSTOM_BACKGROUNDS_DIR = self.DATA_DIR / "custom_backgrounds"
        self.SETTINGS_FILE = self.DATA_DIR / "settings.json"
        
        self.ORIGINAL_DIR.mkdir(parents=True, exist_ok=True)
        self.THUMBNAIL_DIR.mkdir(parents=True, exist_ok=True)
        self.TRANSCODED_DIR.mkdir(parents=True, exist_ok=True)
        self.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self.STRIPPED_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.MODELS_DIR.mkdir(parents=True, exist_ok=True)
        self.CUSTOM_MODELS_DIR.mkdir(parents=True, exist_ok=True)
        self.AI_TAGGER_JOBS_DIR.mkdir(parents=True, exist_ok=True)
        self.CUSTOM_BACKGROUNDS_DIR.mkdir(parents=True, exist_ok=True)
        
        self.file_settings = self._load_file_settings()
        self.settings = self._get_default_settings()
        self.settings.update(self.file_settings)

        # Persist the generated secret_key immediately so that a manual edit
        # removing the key from settings.json does not silently rotate it on
        # the next restart and invalidate all existing JWT tokens.
        if "secret_key" not in self.file_settings:
            self.file_settings["secret_key"] = self.settings["secret_key"]
            try:
                with open(self.SETTINGS_FILE, 'w') as _f:
                    json.dump(self.settings, _f, indent=2)
            except Exception:
                pass 
        
    @property
    def DEBUG(self) -> bool:
        return os.getenv("BLOMBOORU_DEBUG", "false").lower() == "true"
    
    def _load_file_settings(self) -> dict:
        if self.SETTINGS_FILE.exists():
            with open(self.SETTINGS_FILE, 'r') as f:
                try:
                    return json.load(f)
                except json.JSONDecodeError:
                    return {}
        return {}
        
    def _get_default_settings(self) -> dict:
        return {
            "app_name": "Blombooru",
            "first_run": True,
            "last_seen_version": "",
            "database": {
                "host": "db",
                "port": 5432,
                "name": "blombooru",
                "user": "postgres",
                "password": ""
            },
            "redis": {
                "host": "redis",
                "port": 6379,
                "db": 0,
                "password": "",
                "enabled": False
            },
            "shared_tags": {
                "enabled": False,
                "host": "shared-tag-db",
                "port": 5432,
                "name": "shared_tags",
                "user": "postgres",
                "password": ""
            },
            "items_per_page": 64,
            "default_sort": "uploaded_at",
            "default_order": "desc",
            "popular_tags_mode": "current_page",
            "popular_tags_limit": 20,
            "sidebar_filter_mode": "rating",
            "sidebar_custom_buttons": [],
            "media_type_tags": {"image": [], "gif": [], "video": []},
            "auto_apply_ai_tags": False,
            "wd_tagger": {
                "general_threshold": 0.35,
                "character_threshold": 0.85,
                "model_name": "wd-eva02-large-tagger-v3",
                "blacklisted_tags": [],
                "blacklisted_categories": [],
                "model_settings": {},
                "external": {
                    "enabled": False,
                    "provider": "blombooru_tagger",
                    "url": "",
                    "api_key": "",
                    "auth_header": "Authorization",
                    "auth_prefix": "Bearer",
                    "request_format": "multipart",
                    "image_field": "file",
                    "base64_data_uri": False,
                    "model_name": "",
                    "model_settings": {},
                    "timeout_seconds": 60,
                    "fallback_to_local": False
                }
            },
            "custom_background": {
                "enabled": False,
                "media_id": None,
                "uploaded_filename": None,
                "blur": 10,
                "brightness": 100,
                "saturation": 65,
                "contrast": 100,
                "zoom": 100,
                "size": "cover",
                "position_x": 50,
                "position_y": 50,
                "opacity": 25
            },
            "keybindings": {},
            "secret_key": os.urandom(32).hex(),
            "similarity_weights": {
                "artist": 5.0,
                "character": 4.0,
                "general": 1.0,
                "copyright": 0.5,
                "meta": 0.05
            },
            "metadata_parsers": {
                "enabled": ["GalleryDlParser", "LoliSnatcherParser", "ExifXmpParser"],
                "priority": ["GalleryDlParser", "LoliSnatcherParser", "ExifXmpParser"],
                "exif_metadata_field_map": {
                    "tags": ["XPKeywords", "dc:subject", "Keywords", "tags"],
                    "rating": ["Rating", "xmp:Rating", "rating"],
                    "source": ["dc:description", "ImageDescription", "source"],
                    "description": ["UserComment", "Description", "description"]
                }
            },
            "stripped_cache_max_mb": 0,
            "booru_proxy_url": None,
            "blur_explicit_thumbnails": False
        }
    
    def get_items_per_page(self) -> int:
        """Get items per page setting"""
        return self.settings.get("items_per_page", 64)
    
    def get_default_sort(self) -> str:
        """Get default sort setting"""
        return self.settings.get("default_sort", "uploaded_at")
        
    def get_default_order(self) -> str:
        """Get default order setting"""
        return self.settings.get("default_order", "desc")
    
    def get_popular_tags_mode(self) -> str:
        """Get popular tags mode: 'current_page' or 'search_related'"""
        return self.settings.get("popular_tags_mode", "current_page")

    def get_popular_tags_limit(self) -> int:
        """Get popular tags limit (applies to both modes)"""
        return int(self.settings.get("popular_tags_limit", 20))
    
    def save_settings(self, settings: dict):
        settings.pop("secret_key", None)
        self.settings.update(settings)
        self.file_settings.update(settings)
        with open(self.SETTINGS_FILE, 'w') as f:
            json.dump(self.settings, f, indent=2)
    
    @property
    def DB_USER(self) -> str:
        return self.file_settings.get("database", {}).get('user') or os.getenv("POSTGRES_USER") or self.settings.get("database", {}).get('user', 'postgres')

    @property
    def DB_PASSWORD(self) -> str:
        return self.file_settings.get("database", {}).get('password') or os.getenv("POSTGRES_PASSWORD") or self.settings.get("database", {}).get('password', '')

    @property
    def DB_HOST(self) -> str:
        return self.file_settings.get("database", {}).get('host') or os.getenv("POSTGRES_HOST") or self.settings.get("database", {}).get('host', 'localhost')

    @property
    def DB_PORT(self) -> int:
        return int(self.file_settings.get("database", {}).get('port') or os.getenv("POSTGRES_PORT") or self.settings.get("database", {}).get('port', 5432))

    @property
    def DB_NAME(self) -> str:
        return self.file_settings.get("database", {}).get('name') or os.getenv("POSTGRES_DB") or self.settings.get("database", {}).get('name', 'blombooru')

    @property
    def DATABASE_URL(self) -> URL:
        return URL.create(
            drivername="postgresql",
            username=self.DB_USER,
            password=self.DB_PASSWORD,
            host=self.DB_HOST,
            port=self.DB_PORT,
            database=self.DB_NAME
        )
    
    @property
    def REDIS_HOST(self) -> str:
        val = self.file_settings.get("redis", {}).get("host")
        if val is not None:
            return val
        return os.getenv("REDIS_HOST", self.settings.get("redis", {}).get("host", "localhost"))
    
    @property
    def REDIS_PORT(self) -> int:
        val = self.file_settings.get("redis", {}).get("port")
        if val is not None:
            return int(val)
        return int(os.getenv("REDIS_PORT") or self.settings.get("redis", {}).get("port", 6379))
    
    @property
    def REDIS_DB(self) -> int:
        val = self.file_settings.get("redis", {}).get("db")
        if val is not None:
            return int(val)
        return int(os.getenv("REDIS_DB", self.settings.get("redis", {}).get("db", 0)))
    
    @property
    def REDIS_PASSWORD(self) -> Optional[str]:
        val = self.file_settings.get("redis", {}).get("password")
        if val is not None:
            return val
        return os.getenv("REDIS_PASSWORD", self.settings.get("redis", {}).get("password"))
    
    @property
    def REDIS_ENABLED(self) -> bool:
        file_enabled = self.file_settings.get("redis", {}).get("enabled")
        if file_enabled is not None:
            if isinstance(file_enabled, bool):
                return file_enabled
            return str(file_enabled).lower() in ("true", "1", "yes")
            
        env_enabled = os.getenv("REDIS_ENABLED")
        if env_enabled is not None:
            return env_enabled.lower() in ("true", "1", "yes")
            
        return self.settings.get("redis", {}).get("enabled", False)
    
    @property
    def SECRET_KEY(self) -> str:
        # env var > settings file > generated default
        return os.getenv("BLOMBOORU_SECRET_KEY") or self.settings["secret_key"]
    
    @property
    def APP_NAME(self) -> str:
        val = self.file_settings.get("app_name")
        if val is not None:
            return val
        return os.getenv("APP_NAME", self.settings.get("app_name", "Blombooru"))
    
    @property
    def CURRENT_THEME(self) -> str:
        val = self.file_settings.get("theme")
        if val is not None:
            return val
        return os.getenv("BLOMBOORU_THEME", self.settings.get("theme", "default_dark"))
    
    @property
    def CURRENT_LANGUAGE(self) -> str:
        val = self.file_settings.get("language")
        if val is not None:
            return val
        return os.getenv("BLOMBOORU_LANGUAGE", self.settings.get("language", "en"))
    
    @property
    def IS_FIRST_RUN(self) -> bool:
        return self.settings.get("first_run", True)

    @property
    def LAST_SEEN_VERSION(self) -> Optional[str]:
        return self.file_settings.get("last_seen_version")
        
    @property
    def EXTERNAL_SHARE_URL(self) -> Optional[str]:
        val = self.file_settings.get("external_share_url")
        if val is not None:
            return val
        return os.getenv("BLOMBOORU_EXTERNAL_SHARE_URL") or self.settings.get("external_share_url")
    
    @property
    def REQUIRE_AUTH(self) -> bool:
        val = self.file_settings.get("require_auth")
        if val is not None:
            return bool(val)
        env_val = os.getenv("BLOMBOORU_REQUIRE_AUTH")
        if env_val is not None:
            return env_val.lower() in ("true", "1", "yes")
        return self.settings.get("require_auth", False)
    
    @property
    def BLUR_EXPLICIT_THUMBNAILS(self) -> bool:
        val = self.file_settings.get("blur_explicit_thumbnails")
        if val is not None:
            return bool(val)
        env_val = os.getenv("BLOMBOORU_BLUR_EXPLICIT_THUMBNAILS")
        if env_val is not None:
            return env_val.lower() in ("true", "1", "yes")
        return bool(self.settings.get("blur_explicit_thumbnails", False))
    
    @property
    def SIDEBAR_FILTER_MODE(self) -> str:
        """Get sidebar filter mode: 'rating', 'custom', 'both', or 'off'"""
        if "sidebar_filter_mode" in self.file_settings:
            val = self.file_settings["sidebar_filter_mode"]
            if isinstance(val, str) and val.lower() in ("rating", "custom", "both", "off"):
                return val.lower()
            return "rating"
        env_val = os.getenv("BLOMBOORU_SIDEBAR_FILTER_MODE")
        if env_val and env_val.lower() in ("rating", "custom", "both", "off"):
            return env_val.lower()
        val = self.settings.get("sidebar_filter_mode")
        if val and isinstance(val, str) and val.lower() in ("rating", "custom", "both", "off"):
            return val.lower()
        return "rating"

    @property
    def SIDEBAR_CUSTOM_BUTTONS(self) -> List[dict]:
        """Get custom sidebar buttons: list of {title, tags}"""
        val = self.file_settings.get("sidebar_custom_buttons")
        if val is not None:
            return val
        return self.settings.get("sidebar_custom_buttons", [])

    @property
    def WD_TAGGER_SETTINGS(self) -> dict:
        """Get WD tagger settings (thresholds, model name, per-model overrides, and external config)."""
        ext_defaults = {
            "enabled": False,
            "provider": "blombooru_tagger",
            "url": "",
            "api_key": "",
            "auth_header": "Authorization",
            "auth_prefix": "Bearer",
            "request_format": "multipart",
            "image_field": "file",
            "base64_data_uri": False,
            "model_name": "",
            "model_settings": {},
            "timeout_seconds": 60,
            "fallback_to_local": False,
        }
        defaults = {
            "general_threshold": 0.35,
            "character_threshold": 0.85,
            "model_name": "wd-eva02-large-tagger-v3",
            "blacklisted_tags": [],
            "blacklisted_categories": [],
            "model_settings": {},
            "multi_frame_enabled": True,
            "multi_frame_max_frames": 12,
            "multi_frame_consistency": 30,
            "external": ext_defaults,
        }
        saved = self.file_settings.get("wd_tagger") or self.settings.get("wd_tagger", {})
        merged = {**defaults, **(saved if isinstance(saved, dict) else {})}
        if not isinstance(merged.get("model_settings"), dict):
            merged["model_settings"] = {}
        raw_ext = merged.get("external")
        ext = {**ext_defaults, **(raw_ext if isinstance(raw_ext, dict) else {})}
        if not isinstance(ext.get("model_settings"), dict):
            ext["model_settings"] = {}
        merged["external"] = ext
        return merged

    @property
    def NEAR_DUPLICATE_SETTINGS(self) -> dict:
        """Near-duplicate (perceptual hash) detection settings.

        ``max_distance`` is the largest Hamming distance (out of 256 bits) between two perceptual
        hashes that still counts as a near-duplicate.
        """
        defaults = {"enabled": True, "max_distance": 31}
        saved = self.file_settings.get("near_duplicates") or self.settings.get("near_duplicates", {})
        merged = {**defaults, **(saved if isinstance(saved, dict) else {})}
        try:
            max_distance = int(merged.get("max_distance", defaults["max_distance"]))
        except (TypeError, ValueError):
            max_distance = defaults["max_distance"]
        return {
            "enabled": bool(merged.get("enabled", True)),
            "max_distance": max(0, min(64, max_distance)),
        }

    @property
    def MEDIA_TYPE_TAGS(self) -> dict:
        """Get per-media-type automatic upload tags: {image: [...], gif: [...], video: [...]}"""
        val = self.file_settings.get("media_type_tags")
        if val is not None:
            return val
        return self.settings.get("media_type_tags", {"image": [], "gif": [], "video": []})

    @property
    def AUTO_APPLY_AI_TAGS(self) -> bool:
        """Whether to automatically apply tags parsed from AI metadata on upload."""
        val = self.file_settings.get("auto_apply_ai_tags")
        if val is not None:
            return bool(val)
        return bool(self.settings.get("auto_apply_ai_tags", False))

    @property
    def BOORU_PROXY_URL(self) -> Optional[str]:
        """Get the configured proxy URL for booru requests and URL imports (SOCKS5/HTTP)."""
        val = self.file_settings.get("booru_proxy_url")
        if val is not None:
            val_str = str(val).strip()
            return val_str if val_str else None
        env_val = os.getenv("BLOMBOORU_BOORU_PROXY_URL")
        if env_val is not None:
            env_str = env_val.strip()
            return env_str if env_str else None
        saved = self.settings.get("booru_proxy_url")
        if saved:
            saved_str = str(saved).strip()
            return saved_str if saved_str else None
        return None

    def get_booru_proxies(self) -> Optional[dict]:
        """Return a requests-compatible proxies dict if a booru proxy is configured, else None."""
        proxy_url = self.BOORU_PROXY_URL
        if not proxy_url:
            return None
        return {
            "http": proxy_url,
            "https": proxy_url,
        }

    @property
    def CUSTOM_BACKGROUND(self) -> dict:
        """Get custom background settings."""
        from .services.custom_background import sanitize_custom_background_dict

        defaults = {
            "enabled": False,
            "media_id": None,
            "uploaded_filename": None,
            "blur": 10,
            "brightness": 100,
            "saturation": 65,
            "contrast": 100,
            "zoom": 100,
            "size": "cover",
            "position_x": 50,
            "position_y": 50,
            "opacity": 25
        }
        saved = self.file_settings.get("custom_background") or self.settings.get("custom_background", {})
        return sanitize_custom_background_dict(saved, defaults=defaults)

    @property
    def KEYBINDINGS(self) -> dict:
        from .keybindings import merge_with_defaults
        saved = self.file_settings.get("keybindings") or self.settings.get("keybindings", {})
        return merge_with_defaults(saved)
    
    @property
    def SHARED_TAGS_ENABLED(self) -> bool:
        """Check if shared tag database is enabled"""
        file_enabled = self.file_settings.get("shared_tags", {}).get("enabled")
        if file_enabled is not None:
            if isinstance(file_enabled, bool):
                return file_enabled
            return str(file_enabled).lower() in ("true", "1", "yes")
        
        env_enabled = os.getenv("SHARED_TAGS_ENABLED")
        if env_enabled is not None:
            return env_enabled.lower() in ("true", "1", "yes")
        
        return self.settings.get("shared_tags", {}).get("enabled", False)
    
    @property
    def SHARED_TAG_DB_HOST(self) -> str:
        return self.file_settings.get("shared_tags", {}).get("host") or os.getenv("SHARED_TAG_DB_HOST") or self.settings.get("shared_tags", {}).get("host", "localhost")
    
    @property
    def SHARED_TAG_DB_PORT(self) -> int:
        return int(self.file_settings.get("shared_tags", {}).get("port") or os.getenv("SHARED_TAG_DB_PORT") or self.settings.get("shared_tags", {}).get("port", 5432))
    
    @property
    def SHARED_TAG_DB_NAME(self) -> str:
        return self.file_settings.get("shared_tags", {}).get("name") or os.getenv("SHARED_TAG_DB_NAME") or os.getenv("SHARED_TAG_DB") or self.settings.get("shared_tags", {}).get("name", "shared_tags")
    
    @property
    def SHARED_TAG_DB_USER(self) -> str:
        return self.file_settings.get("shared_tags", {}).get("user") or os.getenv("SHARED_TAG_DB_USER") or self.settings.get("shared_tags", {}).get("user", "postgres")
    
    @property
    def SHARED_TAG_DB_PASSWORD(self) -> str:
        return self.file_settings.get("shared_tags", {}).get("password") or os.getenv("SHARED_TAG_DB_PASSWORD") or self.settings.get("shared_tags", {}).get("password", "")
    
    @property
    def SHARED_TAG_DATABASE_URL(self) -> URL:
        """Get shared tag database connection URL"""
        return URL.create(
            drivername="postgresql",
            username=self.SHARED_TAG_DB_USER,
            password=self.SHARED_TAG_DB_PASSWORD,
            host=self.SHARED_TAG_DB_HOST,
            port=self.SHARED_TAG_DB_PORT,
            database=self.SHARED_TAG_DB_NAME
        )

    @property
    def SIMILARITY_WEIGHTS(self) -> dict:
        """Get category weights used for TF-IDF similarity index."""
        defaults = {
            "artist": 5.0,
            "character": 4.0,
            "general": 1.0,
            "copyright": 0.5,
            "meta": 0.05,
        }
        saved = self.file_settings.get("similarity_weights") or self.settings.get("similarity_weights", {})
        merged = {**defaults, **saved}
        # Ensure all values are floats and positive, up to 99.99
        return {k: max(0.0, min(99.99, round(float(v), 2))) for k, v in merged.items()}

    @property
    def METADATA_PARSERS(self) -> dict:
        """Get modular metadata parser settings (enabled, priority, field mapping)."""
        defaults = {
            "enabled": ["GalleryDlParser", "LoliSnatcherParser", "ExifXmpParser"],
            "priority": ["GalleryDlParser", "LoliSnatcherParser", "ExifXmpParser"],
            "exif_metadata_field_map": {
                "tags": ["XPKeywords", "dc:subject", "Keywords", "tags"],
                "rating": ["Rating", "xmp:Rating", "rating"],
                "source": ["dc:description", "ImageDescription", "source"],
                "description": ["UserComment", "Description", "description"]
            }
        }
        saved = self.file_settings.get("metadata_parsers") or self.settings.get("metadata_parsers", {})
        return {**defaults, **saved}

    @property
    def STRIPPED_CACHE_MAX_MB(self) -> int:
        """Get max size of stripped cache in MB (0 = unlimited)."""
        val = self.file_settings.get("stripped_cache_max_mb")
        if val is not None:
            try:
                return max(0, int(val))
            except (ValueError, TypeError):
                pass
        env_val = os.getenv("BLOMBOORU_STRIPPED_CACHE_MAX_MB")
        if env_val:
            try:
                return max(0, int(env_val))
            except (ValueError, TypeError):
                pass
        val = self.settings.get("stripped_cache_max_mb", 0)
        try:
            return max(0, int(val))
        except (ValueError, TypeError):
            return 0

@functools.lru_cache(maxsize=16)
def _parse_trusted_proxies(raw: str) -> FrozenSet[Union[ipaddress.IPv4Network, ipaddress.IPv6Network]]:
    """Parse a comma-separated list of trusted-proxy CIDRs."""
    if not raw:
        return frozenset()
    import logging as _logging
    networks = set()
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            networks.add(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            _logging.getLogger("blombooru").warning(
                "BLOMBOORU_TRUSTED_PROXIES: %r is not a valid IP address or "
                "CIDR block and will be ignored. Check your configuration.",
                entry,
            )
    return frozenset(networks)

settings = Settings()
