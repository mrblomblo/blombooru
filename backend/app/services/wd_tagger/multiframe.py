from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import numpy as np

from .preprocessing import extract_tags_from_scores

DEFAULT_MULTI_FRAME_ENABLED = True
DEFAULT_MULTI_FRAME_MAX_FRAMES = 12
DEFAULT_MULTI_FRAME_CONSISTENCY = 30
MULTI_FRAME_MAX_FRAMES_RANGE = (1, 32)
MULTI_FRAME_CONSISTENCY_RANGE = (1, 100)

RATING_THRESHOLD = 0.5
_RATING_SEVERITY = {
    "general": 0,
    "safe": 0,
    "sensitive": 1,
    "questionable": 2,
    "explicit": 3,
}

def _clamp_int(value: Any, default: int, bounds: tuple) -> int:
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        number = default
    return max(bounds[0], min(bounds[1], number))

def clamp_multi_frame_max_frames(value: Any, default: int = DEFAULT_MULTI_FRAME_MAX_FRAMES) -> int:
    return _clamp_int(value, default, MULTI_FRAME_MAX_FRAMES_RANGE)

def clamp_multi_frame_consistency(value: Any, default: int = DEFAULT_MULTI_FRAME_CONSISTENCY) -> int:
    return _clamp_int(value, default, MULTI_FRAME_CONSISTENCY_RANGE)

@dataclass(frozen=True)
class MultiFrameSettings:
    enabled: bool = DEFAULT_MULTI_FRAME_ENABLED
    max_frames: int = DEFAULT_MULTI_FRAME_MAX_FRAMES
    consistency_percent: int = DEFAULT_MULTI_FRAME_CONSISTENCY
    dedup_max_distance: int = 31

    @property
    def effective_max_frames(self) -> int:
        """Frames to sample per file; 1 when multi-frame tagging is disabled."""
        return self.max_frames if self.enabled else 1

    @property
    def consistency(self) -> float:
        return self.consistency_percent / 100.0

def get_multi_frame_settings() -> MultiFrameSettings:
    """Read the saved multi-frame settings (clamped) and the near-duplicate distance."""
    from ...config import settings

    wd = settings.WD_TAGGER_SETTINGS
    try:
        dedup = int(settings.NEAR_DUPLICATE_SETTINGS.get("max_distance", 31))
    except (TypeError, ValueError, AttributeError):
        dedup = 31
    return MultiFrameSettings(
        enabled=bool(wd.get("multi_frame_enabled", DEFAULT_MULTI_FRAME_ENABLED)),
        max_frames=clamp_multi_frame_max_frames(wd.get("multi_frame_max_frames")),
        consistency_percent=clamp_multi_frame_consistency(wd.get("multi_frame_consistency")),
        dedup_max_distance=max(0, dedup),
    )

def required_frame_hits(num_frames: int, consistency: float) -> int:
    """Frames a tag must pass the threshold in to be kept (at least 1)."""
    return max(1, int(math.ceil(consistency * num_frames - 1e-9)))

def _rating_severity(name: str) -> Optional[int]:
    key = (name or "").strip().lower()
    if ":" in key:
        key = key.split(":")[-1]
    return _RATING_SEVERITY.get(key)

def aggregate_frame_scores(
    tag_data: dict,
    scores: np.ndarray,
    general_threshold: float,
    character_threshold: float,
    consistency: float,
    hide_rating_tags: bool,
    character_tags_first: bool,
) -> List[Dict[str, Any]]:
    """Combine per-frame probabilities (shape ``[N, T]``) into one tag list.

    - character tags: kept if any frame reaches ``character_threshold``
    - copyright/artist/general/meta: kept if at least ``ceil(consistency * N)`` frames reach
      ``general_threshold``
    - rating: the most explicit rating scoring above 0.5 in any frame
    - confidence: mean score over the frames that passed

    With a single frame this is identical to :func:`extract_tags_from_scores`.
    """
    scores = np.asarray(scores, dtype=np.float32)
    if scores.ndim == 1:
        scores = scores[None, :]
    num_frames = scores.shape[0]
    if num_frames == 0:
        return []
    if num_frames == 1:
        return extract_tags_from_scores(
            tag_data, scores[0], general_threshold, character_threshold,
            hide_rating_tags, character_tags_first,
        )

    names = tag_data["names"]
    num_scores = scores.shape[1]
    min_hits = required_frame_hits(num_frames, consistency)

    category_specs = [
        ("character", character_threshold, 1),
        ("copyright", general_threshold, min_hits),
        ("artist", general_threshold, min_hits),
        ("general", general_threshold, min_hits),
        ("meta", general_threshold, min_hits),
    ]

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for category, threshold, hits_needed in category_specs:
        raw_indices = tag_data.get(category)
        if raw_indices is None or len(raw_indices) == 0:
            continue
        indices = np.asarray(raw_indices)
        indices = indices[indices < num_scores]
        if len(indices) == 0:
            continue
        cat_scores = scores[:, indices]
        passed = cat_scores >= threshold
        hit_counts = passed.sum(axis=0)
        keep = hit_counts >= hits_needed
        if not keep.any():
            continue
        conf = (cat_scores * passed).sum(axis=0)[keep] / hit_counts[keep]
        cat_tags = [
            {"name": names[idx], "category": category, "confidence": float(c)}
            for idx, c in zip(indices[keep], conf)
            if names[idx]
        ]
        if cat_tags:
            grouped[category] = cat_tags

    if not hide_rating_tags:
        rating_tag = _aggregate_rating(tag_data, scores, num_scores)
        if rating_tag:
            grouped["rating"] = [rating_tag]

    order = [spec[0] for spec in category_specs] + ["rating"]
    if character_tags_first:
        results: List[Dict[str, Any]] = []
        for category in order:
            if category in grouped:
                results.extend(sorted(grouped[category], key=lambda x: x["confidence"], reverse=True))
        return results

    results = [tag for cat_tags in grouped.values() for tag in cat_tags]
    results.sort(key=lambda x: x["confidence"], reverse=True)
    return results

def _aggregate_rating(tag_data: dict, scores: np.ndarray, num_scores: int) -> Optional[Dict[str, Any]]:
    raw_indices = tag_data.get("rating")
    if raw_indices is None or len(raw_indices) == 0:
        return None
    indices = np.asarray(raw_indices)
    indices = indices[indices < num_scores]
    if len(indices) == 0:
        return None
    names = tag_data["names"]
    rating_scores = scores[:, indices]
    passed = rating_scores > RATING_THRESHOLD
    candidates = []
    for col, idx in enumerate(indices):
        if not passed[:, col].any() or not names[idx]:
            continue
        severity = _rating_severity(names[idx])
        conf = float(rating_scores[passed[:, col], col].mean())
        peak = float(rating_scores[:, col].max())
        candidates.append((severity if severity is not None else -1, peak, idx, conf))
    if not candidates:
        return None
    _, _, best_idx, best_conf = max(candidates, key=lambda c: (c[0], c[1]))
    return {"name": names[best_idx], "category": "rating", "confidence": best_conf}

def aggregate_external_frame_tags(
    frame_tag_lists: List[List[Dict[str, Any]]],
    general_threshold: float,
    character_threshold: float,
    consistency: float,
    hide_rating_tags: bool,
    character_tags_first: bool,
) -> List[Dict[str, Any]]:
    """Combine per-frame external tag lists using the same consistency and rating rules as local inference."""
    num_frames = len(frame_tag_lists)
    if num_frames == 0:
        return []

    category_order = ["character", "copyright", "artist", "general", "meta", "rating"]
    min_hits = 1 if num_frames == 1 else required_frame_hits(num_frames, consistency)

    # Track per-tag passing scores across frames: (category, lower_name) -> {name, scores, rating}
    buckets: Dict[tuple, Dict[str, Any]] = {}
    rating_buckets: Dict[str, Dict[str, Any]] = {}

    for frame_tags in frame_tag_lists:
        seen_in_frame = set()
        for tag in frame_tags or []:
            name = (tag.get("name") or "").strip()
            if not name:
                continue
            category = (tag.get("category") or "general").strip().lower()
            conf = float(tag.get("confidence", 1.0))

            if category == "rating":
                if hide_rating_tags or conf <= RATING_THRESHOLD:
                    continue
                rkey = name.lower()
                if ("rating", rkey) in seen_in_frame:
                    continue
                seen_in_frame.add(("rating", rkey))
                rb = rating_buckets.setdefault(rkey, {"name": name, "scores": []})
                rb["scores"].append(conf)
                continue

            threshold = character_threshold if category == "character" else general_threshold
            if conf < threshold:
                continue

            key = (category, name.lower())
            if key in seen_in_frame:
                continue
            seen_in_frame.add(key)
            entry = buckets.setdefault(key, {"name": name, "category": category, "scores": []})
            entry["scores"].append(conf)

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for (category, _), entry in buckets.items():
        hits_needed = 1 if category == "character" else min_hits
        scores = entry["scores"]
        if len(scores) < hits_needed:
            continue
        mean_conf = float(sum(scores) / len(scores))
        grouped.setdefault(category, []).append({
            "name": entry["name"],
            "category": category,
            "confidence": mean_conf,
        })

    if not hide_rating_tags and rating_buckets:
        candidates = []
        for rb in rating_buckets.values():
            severity = _rating_severity(rb["name"])
            peak = max(rb["scores"])
            mean_conf = float(sum(rb["scores"]) / len(rb["scores"]))
            candidates.append((severity if severity is not None else -1, peak, rb["name"], mean_conf))
        _, _, best_name, best_conf = max(candidates, key=lambda c: (c[0], c[1]))
        grouped["rating"] = [{"name": best_name, "category": "rating", "confidence": best_conf}]

    if character_tags_first:
        results: List[Dict[str, Any]] = []
        for cat in category_order:
            if cat in grouped:
                results.extend(sorted(grouped[cat], key=lambda x: x["confidence"], reverse=True))
        for cat, cat_tags in grouped.items():
            if cat not in category_order:
                results.extend(sorted(cat_tags, key=lambda x: x["confidence"], reverse=True))
        return results

    results = [tag for cat_tags in grouped.values() for tag in cat_tags]
    results.sort(key=lambda x: x["confidence"], reverse=True)
    return results
