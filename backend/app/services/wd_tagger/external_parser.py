from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from ...config import settings
from ...utils.logger import logger

VALID_CATEGORIES = ("general", "character", "copyright", "artist", "meta", "rating")

_CATEGORY_ALIASES: Dict[str, str] = {
    "0": "general",
    "1": "artist",
    "3": "copyright",
    "4": "character",
    "5": "meta",
    "9": "rating",
    "general": "general",
    "character": "character",
    "characters": "character",
    "copyright": "copyright",
    "copyrights": "copyright",
    "series": "copyright",
    "artist": "artist",
    "artists": "artist",
    "meta": "meta",
    "rating": "rating",
    "ratings": "rating",
}

_ENVELOPE_KEYS = ("tags", "results", "predictions", "data", "output")
_NAME_KEYS = ("name", "tag", "label", "text")
_CAT_KEYS = ("category", "cat", "type")
_SCORE_KEYS = ("confidence", "score", "prob", "probability", "weight")

def _normalize_tag_name(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    return re.sub(r"\s+", "_", cleaned)

def _normalize_category(raw: Any) -> Optional[str]:
    if raw is None or isinstance(raw, bool):
        return None
    key = str(raw).strip().lower()
    return _CATEGORY_ALIASES.get(key)

def _parse_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None
    return None

def _is_numeric_map(d: dict) -> bool:
    if not d:
        return False
    return all(_parse_float(v) is not None for v in d.values())

def _split_delimited_string(text: str) -> List[str]:
    stripped = text.strip()
    if not stripped:
        return []
    if any(sep in stripped for sep in (",", ";", "\n", "\r")):
        parts = re.split(r"[,;\r\n]+", stripped)
    else:
        parts = stripped.split()
    out: List[str] = []
    for p in parts:
        name = _normalize_tag_name(p)
        if name:
            out.append(name)
    return out

def _unwrap_envelope(payload: Any) -> Any:
    current = payload
    for _ in range(4):
        if isinstance(current, str):
            s = current.strip()
            if s.startswith("{") or s.startswith("["):
                try:
                    current = json.loads(s)
                    continue
                except json.JSONDecodeError:
                    break
            break
        if isinstance(current, list) and len(current) == 1 and isinstance(current[0], dict):
            item = current[0]
            # Unwrap file-result wrappers such as Danbooru Autotagger: [{"filename": "...", "tags": {...}}]
            unwrapped = False
            for key in ("tags", "predictions", "results"):
                if key in item and isinstance(item[key], (dict, list, str)):
                    current = item[key]
                    unwrapped = True
                    break
            if unwrapped:
                continue
            break
        if isinstance(current, dict):
            # Do not treat flat numeric score maps as envelopes even if a tag is named "data" or "tags"
            if _is_numeric_map(current):
                break
            # Do not unwrap categorized dicts whose keys are already tag categories
            norm_keys = {_normalize_category(k) for k in current.keys()}
            if norm_keys and all(nk is not None for nk in norm_keys):
                break
            unwrapped = False
            for key in _ENVELOPE_KEYS:
                if key in current and isinstance(current[key], (dict, list, str)):
                    current = current[key]
                    unwrapped = True
                    break
            if unwrapped:
                continue
            break
        break
    return current

def _parse_object_list(items: list) -> Tuple[List[Dict[str, Any]], bool]:
    out: List[Dict[str, Any]] = []
    has_scores = False
    for obj in items:
        if not isinstance(obj, dict):
            continue
        raw_name = None
        for nk in _NAME_KEYS:
            if nk in obj and obj[nk] is not None:
                raw_name = obj[nk]
                break
        name = _normalize_tag_name(raw_name)
        if not name:
            continue

        cat = None
        for ck in _CAT_KEYS:
            if ck in obj and obj[ck] is not None:
                cat = _normalize_category(obj[ck])
                break
        if cat is None and name.lower().startswith("rating:"):
            cat = "rating"

        score = None
        for sk in _SCORE_KEYS:
            if sk in obj and obj[sk] is not None:
                score = _parse_float(obj[sk])
                if score is not None:
                    has_scores = True
                    break

        entry: Dict[str, Any] = {
            "name": name,
            "category": cat,
            "confidence": score,
        }
        if "rating" in obj and isinstance(obj["rating"], str):
            entry["rating"] = obj["rating"]
        out.append(entry)
    return out, has_scores

def parse_external_response(payload: Any) -> Tuple[List[Dict[str, Any]], bool, str]:
    """Parse external tagger responses into (raw_items, has_scores, detected_format)."""
    unwrapped = _unwrap_envelope(payload)

    if isinstance(unwrapped, str):
        names = _split_delimited_string(unwrapped)
        items = [{"name": n, "category": "rating" if n.lower().startswith("rating:") else None, "confidence": None} for n in names]
        return items, False, "delimited_string"

    if isinstance(unwrapped, list):
        if not unwrapped:
            return [], False, "tag_list"
        if all(isinstance(x, str) for x in unwrapped):
            items = []
            for raw in unwrapped:
                name = _normalize_tag_name(raw)
                if name:
                    cat = "rating" if name.lower().startswith("rating:") else None
                    items.append({"name": name, "category": cat, "confidence": None})
            return items, False, "tag_list"
        if any(isinstance(x, dict) for x in unwrapped):
            items, has_scores = _parse_object_list(unwrapped)
            return items, has_scores, "object_list"
        raise ValueError("Unsupported list items in external tagger response")

    if isinstance(unwrapped, dict):
        if not unwrapped:
            return [], True, "score_map"
        if _is_numeric_map(unwrapped):
            items = []
            for raw_k, raw_v in unwrapped.items():
                name = _normalize_tag_name(raw_k)
                score = _parse_float(raw_v)
                if not name or score is None:
                    continue
                cat = "rating" if name.lower().startswith("rating:") else None
                items.append({"name": name, "category": cat, "confidence": score})
            return items, True, "score_map"

        cat_entries = []
        for k, v in unwrapped.items():
            norm_cat = _normalize_category(k)
            if norm_cat is not None and isinstance(v, (list, dict)):
                cat_entries.append((norm_cat, v))

        if cat_entries:
            items: List[Dict[str, Any]] = []
            has_scores = False
            saw_score_dict = False
            for norm_cat, val in cat_entries:
                if isinstance(val, dict):
                    saw_score_dict = True
                    for raw_k, raw_v in val.items():
                        name = _normalize_tag_name(raw_k)
                        score = _parse_float(raw_v)
                        if not name or score is None:
                            continue
                        has_scores = True
                        items.append({"name": name, "category": norm_cat, "confidence": score})
                elif isinstance(val, list):
                    for elem in val:
                        if isinstance(elem, str):
                            name = _normalize_tag_name(elem)
                            if name:
                                items.append({"name": name, "category": norm_cat, "confidence": None})
                        elif isinstance(elem, dict):
                            parsed_objs, obj_scores = _parse_object_list([elem])
                            if obj_scores:
                                has_scores = True
                            for po in parsed_objs:
                                po["category"] = po["category"] or norm_cat
                                items.append(po)
            fmt = "categorized_scores" if (saw_score_dict or has_scores) else "categorized_lists"
            return items, has_scores, fmt

    raise ValueError("Unsupported external tagger response format")

def resolve_missing_categories(
    raw_items: List[Dict[str, Any]],
    db: Optional[Session],
) -> List[Dict[str, Any]]:
    """Populate missing tag categories from local Tag/TagAlias and SharedTag tables before thresholding."""
    if not raw_items:
        return []

    missing_names = [
        item["name"].lower()
        for item in raw_items
        if item.get("category") is None and item.get("name")
    ]
    if not missing_names or db is None:
        return [
            {**item, "category": item.get("category") or "general"}
            for item in raw_items
        ]

    from ...models import Tag
    from ...utils.tag_utils import resolve_aliases

    unique_missing = list(dict.fromkeys(missing_names))
    alias_map: Dict[str, Tuple[str, str]] = {}
    for i in range(0, len(unique_missing), 500):
        alias_map.update(resolve_aliases(db, unique_missing[i:i + 500]))

    cat_by_lower: Dict[str, str] = {}
    canonical_to_query: List[str] = []
    for raw_lower in unique_missing:
        if raw_lower in alias_map:
            target_name, target_cat = alias_map[raw_lower]
            if target_cat:
                cat_by_lower[raw_lower] = target_cat
            else:
                canonical_to_query.append(target_name.lower())
        else:
            canonical_to_query.append(raw_lower)

    canonical_unique = list(dict.fromkeys(canonical_to_query))
    for i in range(0, len(canonical_unique), 500):
        chunk = canonical_unique[i:i + 500]
        rows = db.query(Tag.name, Tag.category).filter(func.lower(Tag.name).in_(chunk)).all()
        for t_name, t_cat in rows:
            if t_name and t_cat:
                cat_by_lower[t_name.lower()] = t_cat

    unresolved = [n for n in unique_missing if n not in cat_by_lower]
    if unresolved and settings.SHARED_TAGS_ENABLED:
        _fill_categories_from_shared_db(unresolved, cat_by_lower)

    resolved: List[Dict[str, Any]] = []
    for item in raw_items:
        cat = item.get("category")
        if cat is None:
            raw_lower = item["name"].lower()
            if raw_lower in cat_by_lower:
                cat = cat_by_lower[raw_lower]
            elif raw_lower in alias_map:
                cat = cat_by_lower.get(alias_map[raw_lower][0].lower()) or alias_map[raw_lower][1] or "general"
            else:
                cat = "general"
        resolved.append({**item, "category": cat})
    return resolved

def _fill_categories_from_shared_db(names_lower: List[str], cat_by_lower: Dict[str, str]) -> None:
    try:
        from ... import database as db_module
        from ...shared_tag_models import SharedTag, SharedTagAlias

        if not db_module.is_shared_db_available() or db_module.SharedSessionLocal is None:
            return
        shared_db = db_module.SharedSessionLocal()
        try:
            for i in range(0, len(names_lower), 500):
                chunk = names_lower[i:i + 500]
                rows = shared_db.query(SharedTag.name, SharedTag.category).filter(
                    func.lower(SharedTag.name).in_(chunk)
                ).all()
                for s_name, s_cat in rows:
                    if s_name and s_cat:
                        cat_by_lower[s_name.lower()] = s_cat

                still_missing = [n for n in chunk if n not in cat_by_lower]
                if still_missing:
                    aliases = shared_db.query(SharedTagAlias).filter(
                        func.lower(SharedTagAlias.alias_name).in_(still_missing)
                    ).all()
                    for alias in aliases:
                        if alias.target_tag and alias.target_tag.category:
                            cat_by_lower[alias.alias_name.lower()] = alias.target_tag.category
        finally:
            shared_db.close()
    except Exception as e:
        logger.debug(f"Shared tag category lookup skipped: {e}")

def filter_frame_tags(
    items: List[Dict[str, Any]],
    has_scores: bool,
    general_threshold: float,
    character_threshold: float,
) -> List[Dict[str, Any]]:
    """Apply per-category thresholds to a single frame's parsed tags (retaining rating tags for aggregation)."""
    best: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for item in items:
        name = item.get("name")
        if not name:
            continue
        category = item.get("category") or "general"
        raw_conf = item.get("confidence")

        if has_scores:
            if raw_conf is None:
                continue
            conf = float(raw_conf)
            if category == "character":
                if conf < character_threshold:
                    continue
            elif category == "rating":
                if conf <= 0.5:
                    continue
            else:
                if conf < general_threshold:
                    continue
        else:
            conf = float(raw_conf) if raw_conf is not None else 1.0

        key = (name.lower(), category)
        existing = best.get(key)
        if existing is None or conf > existing["confidence"]:
            entry = {"name": name, "category": category, "confidence": conf}
            if "rating" in item and item["rating"]:
                entry["rating"] = item["rating"]
            best[key] = entry

    return list(best.values())
