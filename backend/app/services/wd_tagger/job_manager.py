from collections import deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import uuid

import numpy as np

from ...config import settings
from ...utils.logger import logger
from .external_client import (
    EXTERNAL_RECOVERY_PROBE_INTERVAL,
    ExternalTaggerAuthError,
    ExternalTaggerConfigError,
    ExternalTaggerError,
    ExternalTaggerTimeoutError,
    ExternalTaggerUnreachableError,
    PROVIDER_BLOMBOORU_TAGGER,
    create_external_client,
    infer_external_frame_batch,
    prepare_external_frames_for_timestamps,
    prepare_external_frames_with_timestamps,
    probe_external_server,
    resolve_external_batch_size,
    resolve_external_frame_max_side,
    resolve_external_inference_config,
    validate_external_url,
)
from .multiframe import MultiFrameSettings, aggregate_external_frame_tags, get_multi_frame_settings
from .registry import ModelInferenceConfig, clamp_model_config
from .tagger import WDTagger, get_wd_tagger

VALID_JOB_ID_RE = re.compile(r"^[a-f0-9]{12,64}$")
ACTIVE_STATUSES = ("queued", "running")
BANNER_STATUSES = ("completed", "failed")
RESUMABLE_STATUSES = ("interrupted", "cancelled", "failed")
DB_FETCH_BATCH_SIZE = 500
META_FLUSH_INTERVAL = 2.0
EXTERNAL_RETRY_DELAYS = (1.0, 3.0, 5.0)

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def _atomic_write_json(path: Path, data: Any) -> None:
    tmp_path = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp_path, path)

def _append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")
        f.flush()

def _save_frame_checkpoint(
    checkpoints_dir: Path,
    media_id: int,
    timestamps: List[float],
    scores: List[np.ndarray],
) -> None:
    if not timestamps:
        return
    checkpoints_dir.mkdir(parents=True, exist_ok=True)
    target = checkpoints_dir / f"{media_id}.npz"
    tmp_target = checkpoints_dir / f"{media_id}.tmp.{os.getpid()}.{threading.get_ident()}.npz"
    ts_arr = np.asarray(timestamps, dtype=np.float64)
    if scores:
        scores_arr = np.stack(scores, axis=0).astype(np.float32, copy=False)
    else:
        scores_arr = np.empty((0, 0), dtype=np.float32)
    try:
        np.savez_compressed(tmp_target, timestamps=ts_arr, scores=scores_arr)
        os.replace(tmp_target, target)
    except Exception as e:
        logger.warning(f"Failed to save frame checkpoint for media {media_id}: {e}")
        try:
            if tmp_target.exists():
                tmp_target.unlink()
        except Exception:
            pass

def _load_frame_checkpoint(
    checkpoints_dir: Path,
    media_id: int,
) -> Optional[Tuple[List[float], List[np.ndarray]]]:
    target = checkpoints_dir / f"{media_id}.npz"
    if not target.is_file():
        return None
    try:
        with np.load(target, allow_pickle=False) as data:
            timestamps = [float(t) for t in data["timestamps"].tolist()]
            scores_arr = data["scores"]
            if scores_arr.ndim == 2 and scores_arr.shape[0] > 0:
                scores = [scores_arr[i].copy() for i in range(scores_arr.shape[0])]
            else:
                scores = []
            return timestamps, scores
    except Exception as e:
        logger.warning(f"Failed to load frame checkpoint for media {media_id}: {e}")
        return None

def _save_external_frame_checkpoint(
    checkpoints_dir: Path,
    media_id: int,
    timestamps: List[float],
    frame_tags: List[List[Dict[str, Any]]],
) -> None:
    if not timestamps:
        return
    checkpoints_dir.mkdir(parents=True, exist_ok=True)
    target = checkpoints_dir / f"{media_id}.json"
    try:
        _atomic_write_json(target, {"timestamps": [float(t) for t in timestamps], "frame_tags": frame_tags})
    except Exception as e:
        logger.warning(f"Failed to save external frame checkpoint for media {media_id}: {e}")

def _load_external_frame_checkpoint(
    checkpoints_dir: Path,
    media_id: int,
) -> Optional[Tuple[List[float], List[List[Dict[str, Any]]]]]:
    target = checkpoints_dir / f"{media_id}.json"
    if not target.is_file():
        return None
    try:
        with target.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        timestamps = [float(t) for t in (data.get("timestamps") or [])]
        frame_tags = data.get("frame_tags") or []
        if not isinstance(frame_tags, list):
            return None
        return timestamps, frame_tags
    except Exception as e:
        logger.warning(f"Failed to load external frame checkpoint for media {media_id}: {e}")
        return None

def _delete_frame_checkpoint(checkpoints_dir: Path, media_id: int) -> None:
    for ext in ("npz", "json"):
        target = checkpoints_dir / f"{media_id}.{ext}"
        try:
            if target.exists():
                target.unlink()
        except Exception:
            pass

def _extract_tag_names(tags: List[Any]) -> List[str]:
    names: List[str] = []
    for t in tags or []:
        if isinstance(t, dict):
            name = t.get("name")
        else:
            name = str(t) if t is not None else ""
        if name:
            names.append(name.replace(" ", "_"))
    return names

class ForegroundStreamSession:
    """Tracks an active foreground SSE stream so it can be promoted to background without losing work."""

    def __init__(self, stream_id: str, media_ids: List[int], settings_snapshot: Dict[str, Any]):
        self.stream_id = stream_id
        self.media_ids = list(media_ids)
        self.settings_snapshot = dict(settings_snapshot)
        self.lock = threading.Lock()
        self.promoted_event = threading.Event()
        self.promoted_job_id: Optional[str] = None
        self.completed_results: Dict[int, Dict[str, Any]] = {}
        self.in_flight_checkpoints: Dict[int, Tuple[List[float], List[np.ndarray]]] = {}
        self.in_flight_external_checkpoints: Dict[int, Tuple[List[float], List[List[Dict[str, Any]]]]] = {}

    def record_result(self, media_id: int, tags: List[Any], has_new_tags: Optional[bool] = None) -> None:
        tag_names = _extract_tag_names(tags)
        with self.lock:
            self.completed_results[int(media_id)] = {
                "media_id": int(media_id),
                "status": "ok",
                "tags": tag_names,
                "has_new_tags": bool(tag_names) if has_new_tags is None else bool(has_new_tags),
            }
            self.in_flight_checkpoints.pop(int(media_id), None)
            self.in_flight_external_checkpoints.pop(int(media_id), None)

    def record_error(self, media_id: int, error: str) -> None:
        with self.lock:
            self.completed_results[int(media_id)] = {
                "media_id": int(media_id),
                "status": "error",
                "error": str(error),
            }
            self.in_flight_checkpoints.pop(int(media_id), None)
            self.in_flight_external_checkpoints.pop(int(media_id), None)

    def update_frame_checkpoint(
        self,
        media_id: int,
        timestamps: Optional[List[float]],
        scores: List[np.ndarray],
    ) -> None:
        if not timestamps or len(timestamps) <= 1:
            return
        with self.lock:
            self.in_flight_checkpoints[int(media_id)] = (
                list(timestamps),
                [s.copy() for s in scores],
            )

    def update_external_frame_checkpoint(
        self,
        media_id: int,
        timestamps: Optional[List[float]],
        frame_tags: List[List[Dict[str, Any]]],
    ) -> None:
        if not timestamps or len(timestamps) <= 1:
            return
        with self.lock:
            self.in_flight_external_checkpoints[int(media_id)] = (
                list(timestamps),
                [list(ft) for ft in frame_tags],
            )

    def clear_frame_checkpoint(self, media_id: int) -> None:
        with self.lock:
            self.in_flight_checkpoints.pop(int(media_id), None)
            self.in_flight_external_checkpoints.pop(int(media_id), None)

    def snapshot_for_promotion(self) -> Tuple[List[Dict[str, Any]], Dict[int, Tuple[List[float], List[np.ndarray]]]]:
        with self.lock:
            results = list(self.completed_results.values())
            checkpoints = {
                mid: (list(ts), [s.copy() for s in sc])
                for mid, (ts, sc) in self.in_flight_checkpoints.items()
                if mid not in self.completed_results
            }
            return results, checkpoints

class AITaggerJobManager:
    """Manages persistent background AI tagger jobs on a sequential FIFO worker."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._queue_cond = threading.Condition(self._lock)
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._queue: deque[str] = deque()
        self._cancel_events: Dict[str, threading.Event] = {}
        self._streams: Dict[str, ForegroundStreamSession] = {}
        self._worker_thread: Optional[threading.Thread] = None
        self._shutdown_event = threading.Event()

    def _jobs_dir(self) -> Path:
        base = settings.AI_TAGGER_JOBS_DIR
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _job_dir(self, job_id: str) -> Path:
        if not VALID_JOB_ID_RE.match(job_id or ""):
            raise ValueError(f"Invalid job ID: {job_id}")
        return self._jobs_dir() / job_id

    @staticmethod
    def build_settings_snapshot(
        model_name: str,
        general_threshold: float = 0.35,
        character_threshold: float = 0.85,
        hide_rating_tags: bool = True,
        character_tags_first: bool = True,
    ) -> Dict[str, Any]:
        wd_settings = settings.WD_TAGGER_SETTINGS or {}
        ext = wd_settings.get("external") or {}
        mf = get_multi_frame_settings()
        base_mf = {
            "enabled": mf.enabled,
            "max_frames": mf.max_frames,
            "consistency_percent": mf.consistency_percent,
            "dedup_max_distance": mf.dedup_max_distance,
        }

        if ext.get("enabled"):
            provider = ext.get("provider") or PROVIDER_BLOMBOORU_TAGGER
            ext_model = (model_name or "").strip() if provider == PROVIDER_BLOMBOORU_TAGGER else ""
            if provider == PROVIDER_BLOMBOORU_TAGGER and not ext_model:
                ext_model = (ext.get("model_name") or "").strip()
            ext_inf_cfg = (
                resolve_external_inference_config(ext, ext_model)
                if provider == PROVIDER_BLOMBOORU_TAGGER
                else None
            )
            local_fallback = wd_settings.get("model_name") or "wd-eva02-large-tagger-v3"
            # Never store api_key in meta.json; read it live from settings when executing requests
            return {
                "external_enabled": True,
                "external_provider": provider,
                "external_url": ext.get("url") or "",
                "external_auth_header": ext.get("auth_header") or "Authorization",
                "external_auth_prefix": ext.get("auth_prefix") if ext.get("auth_prefix") is not None else "Bearer",
                "external_request_format": ext.get("request_format") or "multipart",
                "external_image_field": ext.get("image_field") or "file",
                "external_base64_data_uri": bool(ext.get("base64_data_uri", False)),
                "external_timeout_seconds": int(ext.get("timeout_seconds", 60)),
                "fallback_to_local": bool(ext.get("fallback_to_local", False)),
                "local_fallback_model_name": local_fallback,
                "model_name": ext_model or provider,
                "model_display_name": ext_model or provider,
                "general_threshold": float(general_threshold),
                "character_threshold": float(character_threshold),
                "hide_rating_tags": bool(hide_rating_tags),
                "character_tags_first": bool(character_tags_first),
                "blacklisted_tags": list(wd_settings.get("blacklisted_tags") or []),
                "blacklisted_categories": list(wd_settings.get("blacklisted_categories") or []),
                "inference_config": ext_inf_cfg,
                "multi_frame": base_mf,
            }

        eff_cfg = WDTagger.get_effective_config(model_name)
        return {
            "external_enabled": False,
            "model_name": model_name,
            "model_display_name": WDTagger.get_display_name(model_name),
            "general_threshold": float(general_threshold),
            "character_threshold": float(character_threshold),
            "hide_rating_tags": bool(hide_rating_tags),
            "character_tags_first": bool(character_tags_first),
            "blacklisted_tags": list(wd_settings.get("blacklisted_tags") or []),
            "blacklisted_categories": list(wd_settings.get("blacklisted_categories") or []),
            "inference_config": eff_cfg.to_dict(),
            "multi_frame": base_mf,
        }

    def register_foreground_stream(
        self,
        media_ids: List[int],
        settings_snapshot: Dict[str, Any],
    ) -> ForegroundStreamSession:
        stream_id = uuid.uuid4().hex
        session = ForegroundStreamSession(stream_id, media_ids, settings_snapshot)
        with self._lock:
            self._streams[stream_id] = session
        return session

    def unregister_foreground_stream(self, stream_id: str) -> None:
        with self._lock:
            self._streams.pop(stream_id, None)

    def promote_stream(self, stream_id: str) -> Dict[str, Any]:
        with self._lock:
            session = self._streams.get(stream_id)
        if session is None:
            raise KeyError(f"Active tagging stream '{stream_id}' not found")

        with session.lock:
            if session.promoted_job_id:
                existing = self.get_job(session.promoted_job_id)
                if existing is not None:
                    return existing
            session.promoted_event.set()
            results = list(session.completed_results.values())
            checkpoints = {
                mid: (list(ts), [s.copy() for s in sc])
                for mid, (ts, sc) in session.in_flight_checkpoints.items()
                if mid not in session.completed_results
            }
            external_checkpoints = {
                mid: (list(ts), [list(ft) for ft in fts])
                for mid, (ts, fts) in session.in_flight_external_checkpoints.items()
                if mid not in session.completed_results
            }

        job = self.create_job(
            media_ids=session.media_ids,
            settings_snapshot=session.settings_snapshot,
            initial_results=results,
            initial_checkpoints=checkpoints,
            initial_external_checkpoints=external_checkpoints,
        )
        with session.lock:
            session.promoted_job_id = job["id"]
        return job

    def _ensure_worker_started(self) -> None:
        if self._shutdown_event.is_set():
            self._shutdown_event.clear()
        if self._worker_thread is None or not self._worker_thread.is_alive():
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="wd_bg_job_worker",
                daemon=True,
            )
            self._worker_thread.start()

    def create_job(
        self,
        media_ids: List[int],
        settings_snapshot: Dict[str, Any],
        initial_results: Optional[List[Dict[str, Any]]] = None,
        initial_checkpoints: Optional[Dict[int, Tuple[List[float], List[np.ndarray]]]] = None,
        initial_external_checkpoints: Optional[Dict[int, Tuple[List[float], List[List[Dict[str, Any]]]]]] = None,
    ) -> Dict[str, Any]:
        seen: Set[int] = set()
        ordered_ids: List[int] = []
        for mid in media_ids:
            try:
                imid = int(mid)
            except (TypeError, ValueError):
                continue
            if imid not in seen:
                seen.add(imid)
                ordered_ids.append(imid)

        if not ordered_ids:
            raise ValueError("bulk_modal.manual.empty_message")

        job_id = uuid.uuid4().hex
        job_dir = self._jobs_dir() / job_id
        checkpoints_dir = job_dir / "checkpoints"
        job_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(job_dir / "media_ids.json", ordered_ids)

        results_path = job_dir / "results.jsonl"
        completed_map: Dict[int, Dict[str, Any]] = {}
        for item in initial_results or []:
            try:
                mid = int(item.get("media_id"))
            except (TypeError, ValueError):
                continue
            if mid not in seen:
                continue
            status = item.get("status")
            if status == "error":
                rec = {"media_id": mid, "status": "error", "error": str(item.get("error") or "Error")}
            else:
                tag_names = _extract_tag_names(item.get("tags") or [])
                has_new = item.get("has_new_tags")
                rec = {
                    "media_id": mid,
                    "status": "ok",
                    "tags": tag_names,
                    "has_new_tags": bool(tag_names) if has_new is None else bool(has_new),
                }
            completed_map[mid] = rec

        if completed_map:
            with results_path.open("w", encoding="utf-8") as f:
                for rec in completed_map.values():
                    f.write(json.dumps(rec, separators=(",", ":")) + "\n")
                f.flush()
        else:
            results_path.touch()

        if initial_checkpoints:
            for mid, (ts, sc) in initial_checkpoints.items():
                if int(mid) in seen and int(mid) not in completed_map:
                    _save_frame_checkpoint(checkpoints_dir, int(mid), ts, sc)

        if initial_external_checkpoints:
            for mid, (ts, fts) in initial_external_checkpoints.items():
                if int(mid) in seen and int(mid) not in completed_map:
                    _save_external_frame_checkpoint(checkpoints_dir, int(mid), ts, fts)

        processed = len(completed_map)
        failed = sum(1 for r in completed_map.values() if r.get("status") == "error")
        tagged = sum(1 for r in completed_map.values() if r.get("status") == "ok" and r.get("has_new_tags"))
        skipped = max(0, processed - tagged - failed)
        now = _utc_now_iso()
        already_done = processed >= len(ordered_ids)

        meta: Dict[str, Any] = {
            "id": job_id,
            "status": "completed" if already_done else "queued",
            "created_at": now,
            "started_at": now if already_done else None,
            "finished_at": now if already_done else None,
            "updated_at": now,
            "banner_dismissed": False,
            "settings_snapshot": dict(settings_snapshot),
            "total": len(ordered_ids),
            "processed": processed,
            "tagged": tagged,
            "skipped": skipped,
            "failed": failed,
            "has_predictions": any(r.get("status") == "ok" and bool(r.get("tags")) for r in completed_map.values()),
            "current_media_id": None,
            "current_filename": None,
            "frames_done": 0,
            "frames_total": 0,
            "error": None,
        }
        _atomic_write_json(job_dir / "meta.json", meta)

        with self._queue_cond:
            self._jobs[job_id] = dict(meta)
            if not already_done:
                self._cancel_events[job_id] = threading.Event()
                self._queue.append(job_id)
                self._ensure_worker_started()
                self._queue_cond.notify()

        return dict(meta)

    def initialize_on_startup(self) -> None:
        """Scan persisted jobs on startup and mark any previously active jobs as interrupted."""
        jobs_dir = self._jobs_dir()
        loaded: Dict[str, Dict[str, Any]] = {}
        now = _utc_now_iso()

        for entry in sorted(jobs_dir.iterdir()):
            if not entry.is_dir() or not VALID_JOB_ID_RE.match(entry.name):
                continue
            meta_path = entry / "meta.json"
            media_ids_path = entry / "media_ids.json"
            if not meta_path.is_file() or not media_ids_path.is_file():
                continue
            try:
                with meta_path.open("r", encoding="utf-8") as f:
                    meta = json.load(f)
                if not isinstance(meta, dict) or meta.get("id") != entry.name:
                    continue
                if meta.get("status") in ACTIVE_STATUSES:
                    meta["status"] = "interrupted"
                    meta["current_media_id"] = None
                    meta["current_filename"] = None
                    meta["frames_done"] = 0
                    meta["frames_total"] = 0
                    meta["updated_at"] = now
                    _atomic_write_json(meta_path, meta)
                loaded[entry.name] = meta
            except Exception as e:
                logger.warning(f"Skipping unreadable AI tagger job '{entry.name}': {e}")

        with self._lock:
            self._jobs = loaded
            self._queue.clear()
            self._cancel_events.clear()

    def shutdown(self, timeout: float = 5.0) -> None:
        """Stop the background worker cleanly so in-flight checkpoints flush before exit."""
        with self._queue_cond:
            self._shutdown_event.set()
            worker = self._worker_thread
            self._queue_cond.notify_all()
        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)

    def list_jobs(self) -> Dict[str, Any]:
        with self._lock:
            jobs = [dict(m) for m in self._jobs.values()]
        jobs.sort(key=lambda j: j.get("created_at") or "", reverse=True)
        active_count = sum(1 for j in jobs if j.get("status") in ACTIVE_STATUSES)
        banner_jobs = [
            j for j in jobs
            if j.get("status") in BANNER_STATUSES and not j.get("banner_dismissed", False)
        ]
        return {
            "jobs": jobs,
            "active_count": active_count,
            "banner_jobs": banner_jobs,
        }

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        if not VALID_JOB_ID_RE.match(job_id or ""):
            return None
        with self._lock:
            meta = self._jobs.get(job_id)
            return dict(meta) if meta is not None else None

    def _read_results_map(self, job_dir: Path) -> Dict[int, Dict[str, Any]]:
        results_path = job_dir / "results.jsonl"
        results_map: Dict[int, Dict[str, Any]] = {}
        if not results_path.is_file():
            return results_map
        with results_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    mid = int(rec["media_id"])
                    results_map[mid] = rec
                except Exception:
                    continue
        return results_map

    def get_job_results(self, job_id: str) -> Optional[Dict[str, Any]]:
        meta = self.get_job(job_id)
        if meta is None:
            return None
        job_dir = self._job_dir(job_id)
        results_map = self._read_results_map(job_dir)
        results: List[Dict[str, Any]] = []
        failed_ids: List[int] = []
        for mid, rec in results_map.items():
            if rec.get("status") == "error":
                failed_ids.append(mid)
            else:
                tags = rec.get("tags") or []
                if tags:
                    results.append({"media_id": mid, "tags": tags})
        return {
            "job": meta,
            "results": results,
            "failed_ids": failed_ids,
        }

    def cancel_job(self, job_id: str) -> Dict[str, Any]:
        with self._queue_cond:
            meta = self._jobs.get(job_id)
            if meta is None:
                raise KeyError(f"Job '{job_id}' not found")
            status = meta.get("status")
            if status == "queued":
                try:
                    self._queue.remove(job_id)
                except ValueError:
                    pass
                self._cancel_events.pop(job_id, None)
                now = _utc_now_iso()
                meta["status"] = "cancelled"
                meta["finished_at"] = now
                meta["updated_at"] = now
                _atomic_write_json(self._job_dir(job_id) / "meta.json", meta)
                return dict(meta)
            if status == "running":
                ev = self._cancel_events.get(job_id)
                if ev is not None:
                    ev.set()
                return dict(meta)
            return dict(meta)

    def resume_job(self, job_id: str) -> Dict[str, Any]:
        with self._queue_cond:
            meta = self._jobs.get(job_id)
            if meta is None:
                raise KeyError(f"Job '{job_id}' not found")
            if meta.get("status") not in RESUMABLE_STATUSES:
                raise ValueError("admin.ai_tagger.error_job_cannot_resume")

            snap = meta.get("settings_snapshot") or {}
            if snap.get("external_enabled"):
                try:
                    validate_external_url(snap.get("external_url") or "")
                except ExternalTaggerConfigError as e:
                    raise ValueError(e.message_key)
            else:
                model_name = snap.get("model_name")
                if not WDTagger.is_valid_model(model_name):
                    raise ValueError("admin.ai_tagger.error_model_unavailable")
                if not WDTagger.is_model_downloaded(model_name):
                    raise ValueError("admin.ai_tagger.error_model_not_downloaded")

            job_dir = self._job_dir(job_id)
            media_ids_path = job_dir / "media_ids.json"
            if not media_ids_path.is_file():
                raise ValueError("admin.ai_tagger.error_job_data_missing")
            with media_ids_path.open("r", encoding="utf-8") as f:
                media_ids = json.load(f)
            results_map = self._read_results_map(job_dir)

            now = _utc_now_iso()
            if len(results_map) >= len(media_ids):
                meta["status"] = "completed"
                meta["finished_at"] = now
                meta["updated_at"] = now
                meta["error"] = None
                _atomic_write_json(job_dir / "meta.json", meta)
                return dict(meta)

            meta["status"] = "queued"
            meta["error"] = None
            meta["finished_at"] = None
            meta["banner_dismissed"] = False
            meta["updated_at"] = now
            _atomic_write_json(job_dir / "meta.json", meta)

            self._cancel_events[job_id] = threading.Event()
            if job_id not in self._queue:
                self._queue.append(job_id)
            self._ensure_worker_started()
            self._queue_cond.notify()
            return dict(meta)

    def dismiss_banner(self, job_id: str) -> Dict[str, Any]:
        with self._lock:
            meta = self._jobs.get(job_id)
            if meta is None:
                raise KeyError(f"Job '{job_id}' not found")
            meta["banner_dismissed"] = True
            meta["updated_at"] = _utc_now_iso()
            _atomic_write_json(self._job_dir(job_id) / "meta.json", meta)
            return dict(meta)

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            meta = self._jobs.get(job_id)
            if meta is None:
                raise KeyError(f"Job '{job_id}' not found")
            if meta.get("status") in ACTIVE_STATUSES:
                raise RuntimeError("admin.ai_tagger.error_job_delete_active")
            self._jobs.pop(job_id, None)
            self._cancel_events.pop(job_id, None)
        job_dir = self._job_dir(job_id)
        shutil.rmtree(job_dir, ignore_errors=True)
        return True

    def is_model_in_use(self, model_name: str) -> bool:
        with self._lock:
            for meta in self._jobs.values():
                if meta.get("status") in ACTIVE_STATUSES:
                    if (meta.get("settings_snapshot") or {}).get("model_name") == model_name:
                        return True
        return False

    def _update_meta(self, job_id: str, updates: Dict[str, Any], flush: bool = False) -> None:
        with self._lock:
            meta = self._jobs.get(job_id)
            if meta is None:
                return
            meta.update(updates)
            meta["updated_at"] = _utc_now_iso()
            snapshot = dict(meta) if flush else None
        if flush and snapshot is not None:
            _atomic_write_json(self._job_dir(job_id) / "meta.json", snapshot)

    def _worker_loop(self) -> None:
        while True:
            with self._queue_cond:
                while not self._queue and not self._shutdown_event.is_set():
                    self._queue_cond.wait(timeout=1.0)
                if self._shutdown_event.is_set():
                    return
                job_id = self._queue.popleft()
                meta = self._jobs.get(job_id)
                if meta is None or meta.get("status") != "queued":
                    continue
                cancel_event = self._cancel_events.get(job_id)
                if cancel_event is None:
                    cancel_event = threading.Event()
                    self._cancel_events[job_id] = cancel_event
                now = _utc_now_iso()
                meta["status"] = "running"
                if not meta.get("started_at"):
                    meta["started_at"] = now
                meta["updated_at"] = now
                _atomic_write_json(self._job_dir(job_id) / "meta.json", dict(meta))

            try:
                self._run_job(job_id, cancel_event)
            except Exception as e:
                logger.error(f"Unhandled error in AI tagger background job '{job_id}': {e}", exc_info=True)
                err_key = str(e) if isinstance(str(e), str) and str(e).startswith(("admin.", "common.", "notifications.")) else "notifications.error_occurred"
                self._update_meta(
                    job_id,
                    {
                        "status": "failed",
                        "error": err_key,
                        "current_media_id": None,
                        "current_filename": None,
                        "frames_done": 0,
                        "frames_total": 0,
                        "finished_at": _utc_now_iso(),
                    },
                    flush=True,
                )
            finally:
                with self._lock:
                    self._cancel_events.pop(job_id, None)

    def _build_external_cfg_from_snap(self, snap: Dict[str, Any]) -> Dict[str, Any]:
        live_ext = (settings.WD_TAGGER_SETTINGS or {}).get("external") or {}
        return {
            "provider": snap.get("external_provider") or PROVIDER_BLOMBOORU_TAGGER,
            "url": snap.get("external_url") or "",
            "api_key": live_ext.get("api_key") or "",
            "auth_header": snap.get("external_auth_header") or "Authorization",
            "auth_prefix": snap.get("external_auth_prefix") if snap.get("external_auth_prefix") is not None else "Bearer",
            "request_format": snap.get("external_request_format") or "multipart",
            "image_field": snap.get("external_image_field") or "file",
            "base64_data_uri": bool(snap.get("external_base64_data_uri", False)),
            "timeout_seconds": int(snap.get("external_timeout_seconds", 60)),
        }

    def _run_job(self, job_id: str, cancel_event: threading.Event) -> None:
        job_dir = self._job_dir(job_id)
        checkpoints_dir = job_dir / "checkpoints"
        results_path = job_dir / "results.jsonl"

        meta = self.get_job(job_id)
        if meta is None:
            return
        snap = meta.get("settings_snapshot") or {}
        model_name = snap["model_name"]

        mf_raw = snap.get("multi_frame") or {}
        multi_frame = MultiFrameSettings(
            enabled=bool(mf_raw.get("enabled", True)),
            max_frames=int(mf_raw.get("max_frames", 12)),
            consistency_percent=int(mf_raw.get("consistency_percent", 30)),
            dedup_max_distance=int(mf_raw.get("dedup_max_distance", 31)),
        )

        with (job_dir / "media_ids.json").open("r", encoding="utf-8") as f:
            all_media_ids: List[int] = [int(x) for x in json.load(f)]

        def load_progress() -> Tuple[List[int], int, int, int, int, bool]:
            existing_results = self._read_results_map(job_dir)
            completed_ids: Set[int] = set(existing_results.keys())
            processed = len(completed_ids)
            failed = sum(1 for r in existing_results.values() if r.get("status") == "error")
            tagged = sum(1 for r in existing_results.values() if r.get("status") == "ok" and r.get("has_new_tags"))
            skipped = max(0, processed - tagged - failed)
            has_predictions = any(
                r.get("status") == "ok" and bool(r.get("tags")) for r in existing_results.values()
            )
            remaining = [mid for mid in all_media_ids if mid not in completed_ids]
            return remaining, processed, tagged, skipped, failed, has_predictions

        def mark_completed(processed: int, tagged: int, skipped: int, failed: int, has_predictions: bool) -> None:
            self._update_meta(
                job_id,
                {
                    "status": "completed",
                    "processed": processed,
                    "tagged": tagged,
                    "skipped": skipped,
                    "failed": failed,
                    "has_predictions": has_predictions,
                    "current_media_id": None,
                    "current_filename": None,
                    "frames_done": 0,
                    "frames_total": 0,
                    "finished_at": _utc_now_iso(),
                },
                flush=True,
            )

        def should_stop() -> bool:
            return cancel_event.is_set() or self._shutdown_event.is_set()

        remaining_ids, processed, tagged, skipped, failed, has_predictions = load_progress()
        if not remaining_ids:
            mark_completed(processed, tagged, skipped, failed, has_predictions)
            return

        if snap.get("external_enabled"):
            while remaining_ids and not should_stop():
                fallback_model = self._run_external_job(
                    job_id=job_id,
                    job_dir=job_dir,
                    checkpoints_dir=checkpoints_dir,
                    results_path=results_path,
                    snap=snap,
                    remaining_ids=remaining_ids,
                    multi_frame=multi_frame,
                    cancel_event=cancel_event,
                    initial_counts=(processed, tagged, skipped, failed, has_predictions),
                )
                if not fallback_model:
                    return

                remaining_ids, processed, tagged, skipped, failed, has_predictions = load_progress()
                if not remaining_ids:
                    mark_completed(processed, tagged, skipped, failed, has_predictions)
                    return
                if should_stop():
                    self._finalize_stopped(job_id, cancel_event, processed, tagged, skipped, failed, has_predictions)
                    return

                recovered_to_external = self._run_local_job(
                    job_id=job_id,
                    checkpoints_dir=checkpoints_dir,
                    results_path=results_path,
                    snap=snap,
                    model_name=fallback_model,
                    remaining_ids=remaining_ids,
                    multi_frame=multi_frame,
                    cancel_event=cancel_event,
                    initial_counts=(processed, tagged, skipped, failed, has_predictions),
                    external_recovery_cfg=self._build_external_cfg_from_snap(snap),
                )
                if not recovered_to_external:
                    return

                remaining_ids, processed, tagged, skipped, failed, has_predictions = load_progress()
                if not remaining_ids:
                    mark_completed(processed, tagged, skipped, failed, has_predictions)
                    return

            if should_stop():
                self._finalize_stopped(job_id, cancel_event, processed, tagged, skipped, failed, has_predictions)
            return

        self._run_local_job(
            job_id=job_id,
            checkpoints_dir=checkpoints_dir,
            results_path=results_path,
            snap=snap,
            model_name=model_name,
            remaining_ids=remaining_ids,
            multi_frame=multi_frame,
            cancel_event=cancel_event,
            initial_counts=(processed, tagged, skipped, failed, has_predictions),
            external_recovery_cfg=None,
        )

    def _run_local_job(
        self,
        job_id: str,
        checkpoints_dir: Path,
        results_path: Path,
        snap: Dict[str, Any],
        model_name: str,
        remaining_ids: List[int],
        multi_frame: MultiFrameSettings,
        cancel_event: threading.Event,
        initial_counts: Tuple[int, int, int, int, bool],
        external_recovery_cfg: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Run local tagging over remaining_ids; returns True when external recovery should resume."""
        from ... import database as db_module
        from ...models import Media
        from ...routes.ai_tagger import find_media_file, postprocess_predicted_tags
        from sqlalchemy.orm import selectinload

        processed, tagged, skipped, failed, has_predictions = initial_counts
        general_threshold = float(snap.get("general_threshold", 0.35))
        character_threshold = float(snap.get("character_threshold", 0.85))
        hide_rating_tags = bool(snap.get("hide_rating_tags", True))
        character_tags_first = bool(snap.get("character_tags_first", True))
        blacklisted_tags = list(snap.get("blacklisted_tags") or [])
        blacklisted_categories = list(snap.get("blacklisted_categories") or [])

        def should_stop() -> bool:
            return cancel_event.is_set() or self._shutdown_event.is_set()

        tagger = get_wd_tagger()
        tagger.ensure_loaded(model_name, is_cancelled=should_stop)
        if should_stop():
            self._finalize_stopped(job_id, cancel_event, processed, tagged, skipped, failed, has_predictions)
            return False

        base_cfg = WDTagger.get_default_config(model_name)
        cfg_override = None if snap.get("external_enabled") else snap.get("inference_config")
        cfg = clamp_model_config(cfg_override, base=base_cfg) if cfg_override else tagger._resolve_loaded_config()
        max_batch = 1 if getattr(tagger, "_fixed_batch_one", False) else max(1, int(cfg.batch_size))
        prefetch = max(1, getattr(tagger, "_num_preprocess_workers", 2))
        last_flush = time.monotonic()
        recovering_to_external = False
        ran_local_batch = False
        next_external_probe_at = (
            time.monotonic() + EXTERNAL_RECOVERY_PROBE_INTERVAL
            if external_recovery_cfg is not None
            else None
        )

        def maybe_flush(extra: Optional[Dict[str, Any]] = None, force: bool = False) -> None:
            nonlocal last_flush
            now_mono = time.monotonic()
            do_flush = force or (now_mono - last_flush >= META_FLUSH_INTERVAL)
            payload = {
                "processed": processed,
                "tagged": tagged,
                "skipped": skipped,
                "failed": failed,
                "has_predictions": has_predictions,
            }
            if extra:
                payload.update(extra)
            self._update_meta(job_id, payload, flush=do_flush)
            if do_flush:
                last_flush = now_mono

        def record_error_item(mid: int, error_msg: str) -> None:
            nonlocal processed, failed
            _append_jsonl(results_path, {"media_id": mid, "status": "error", "error": error_msg})
            _delete_frame_checkpoint(checkpoints_dir, mid)
            processed += 1
            failed += 1
            maybe_flush()

        def record_ok_item(mid: int, raw_tags: List[dict], current_tag_names: Set[str]) -> None:
            nonlocal processed, tagged, skipped, has_predictions
            db = db_module.SessionLocal()
            try:
                final_tags = postprocess_predicted_tags(
                    raw_tags, db, blacklisted_tags, blacklisted_categories
                )
            finally:
                db.close()
            tag_names = _extract_tag_names(final_tags)
            has_new = any(t.lower() not in current_tag_names for t in tag_names)
            _append_jsonl(
                results_path,
                {
                    "media_id": mid,
                    "status": "ok",
                    "tags": tag_names,
                    "has_new_tags": has_new,
                },
            )
            _delete_frame_checkpoint(checkpoints_dir, mid)
            processed += 1
            if tag_names:
                has_predictions = True
            if has_new:
                tagged += 1
            else:
                skipped += 1
            maybe_flush({"frames_done": 0, "frames_total": 0})

        try:
            for chunk_start in range(0, len(remaining_ids), DB_FETCH_BATCH_SIZE):
                if should_stop():
                    break
                chunk_ids = remaining_ids[chunk_start:chunk_start + DB_FETCH_BATCH_SIZE]

                db = db_module.SessionLocal()
                try:
                    media_records = (
                        db.query(Media)
                        .options(selectinload(Media.tags))
                        .filter(Media.id.in_(chunk_ids))
                        .all()
                    )
                    media_info: Dict[int, Tuple[str, Optional[float], Set[str]]] = {
                        m.id: (
                            m.filename,
                            m.duration,
                            {t.name.lower() for t in (m.tags or []) if t.name},
                        )
                        for m in media_records
                    }
                finally:
                    db.close()

                units: List[Dict[str, Any]] = []
                for mid in chunk_ids:
                    if should_stop():
                        break
                    info = media_info.get(mid)
                    if info is None:
                        record_error_item(mid, "Media not found")
                        continue
                    filename, duration, existing_tag_names = info
                    file_path = find_media_file(filename)
                    if not file_path:
                        record_error_item(mid, "File not found")
                        continue
                    units.append({
                        "media_id": mid,
                        "filename": filename,
                        "path": str(file_path),
                        "duration": duration,
                        "existing_tags": existing_tag_names,
                        "future": None,
                        "resumed_from_checkpoint": False,
                        "timestamps": None,
                        "frames_total": 0,
                        "scores": [],
                    })

                if should_stop() or not units:
                    continue

                unit_total = len(units)
                target_size = 1
                next_submit = 0
                next_collect = 0
                frame_queue: deque = deque()

                def submit_next() -> None:
                    nonlocal next_submit
                    while next_submit < unit_total and next_submit < next_collect + prefetch:
                        unit = units[next_submit]
                        ckpt = _load_frame_checkpoint(checkpoints_dir, unit["media_id"])
                        if ckpt is not None:
                            saved_ts, saved_scores = ckpt
                            unit["resumed_from_checkpoint"] = True
                            unit["timestamps"] = saved_ts
                            unit["scores"] = saved_scores
                            rem_ts = saved_ts[len(saved_scores):]
                            if rem_ts:
                                unit["future"] = tagger.submit_prepare_frames_for_timestamps(
                                    unit["path"], rem_ts, cfg, should_stop, unit["duration"],
                                )
                            else:
                                unit["future"] = None
                        else:
                            unit["future"] = tagger.submit_prepare_frames_with_timestamps(
                                unit["path"], cfg, multi_frame, should_stop, unit["duration"],
                            )
                        next_submit += 1

                def cancel_pending() -> None:
                    for u in units:
                        fut = u.get("future")
                        if fut is not None and not fut.done():
                            fut.cancel()

                submit_next()
                try:
                    while True:
                        if should_stop():
                            cancel_pending()
                            break

                        has_more_uncollected = (next_collect < unit_total) or (chunk_start + DB_FETCH_BATCH_SIZE < len(remaining_ids))
                        if (
                            external_recovery_cfg is not None
                            and ran_local_batch
                            and not recovering_to_external
                            and has_more_uncollected
                            and next_external_probe_at is not None
                            and time.monotonic() >= next_external_probe_at
                        ):
                            next_external_probe_at = time.monotonic() + EXTERNAL_RECOVERY_PROBE_INTERVAL
                            if probe_external_server(external_recovery_cfg):
                                logger.info(f"External tagger is back online for job '{job_id}', switching back from local fallback")
                                recovering_to_external = True
                                cancel_pending()

                        while not recovering_to_external and len(frame_queue) < target_size and next_collect < unit_total:
                            if should_stop():
                                break
                            unit_idx = next_collect
                            unit = units[unit_idx]
                            next_collect += 1
                            submit_next()

                            if unit["resumed_from_checkpoint"] and unit["future"] is None:
                                # All frame scores were already checkpointed before interruption
                                tags = tagger.aggregate_scores(
                                    np.stack(unit["scores"], axis=0),
                                    general_threshold,
                                    character_threshold,
                                    hide_rating_tags,
                                    character_tags_first,
                                    multi_frame=multi_frame,
                                )
                                unit["scores"] = []
                                record_ok_item(unit["media_id"], tags, unit["existing_tags"])
                                continue

                            fut_res = unit["future"].result()
                            unit["future"] = None

                            if should_stop():
                                break

                            if unit["resumed_from_checkpoint"]:
                                _, prepared = fut_res
                                timestamps = unit["timestamps"]
                            else:
                                _, prepared, timestamps = fut_res
                                unit["timestamps"] = timestamps

                            if not prepared:
                                if unit["scores"]:
                                    tags = tagger.aggregate_scores(
                                        np.stack(unit["scores"], axis=0),
                                        general_threshold,
                                        character_threshold,
                                        hide_rating_tags,
                                        character_tags_first,
                                        multi_frame=multi_frame,
                                    )
                                    unit["scores"] = []
                                    record_ok_item(unit["media_id"], tags, unit["existing_tags"])
                                else:
                                    record_ok_item(unit["media_id"], [], unit["existing_tags"])
                                continue

                            unit["frames_total"] = len(unit["scores"]) + len(prepared)
                            if timestamps and len(timestamps) > 1 and not unit["resumed_from_checkpoint"]:
                                _save_frame_checkpoint(checkpoints_dir, unit["media_id"], timestamps, unit["scores"])

                            for frame in prepared:
                                frame_queue.append((unit_idx, frame))

                            if unit["frames_total"] > 1:
                                maybe_flush({
                                    "current_media_id": unit["media_id"],
                                    "current_filename": unit["filename"],
                                    "frames_done": len(unit["scores"]),
                                    "frames_total": unit["frames_total"],
                                })

                        if should_stop() or not frame_queue:
                            break

                        batch_count = min(target_size, len(frame_queue))
                        batch_items = [frame_queue.popleft() for _ in range(batch_count)]
                        batch_frames = [frame for _, frame in batch_items]

                        probs = tagger.infer_frame_batch(batch_frames, config=cfg, model_name=model_name)
                        ran_local_batch = True

                        touched: List[int] = []
                        for (unit_idx, _), row in zip(batch_items, probs):
                            units[unit_idx]["scores"].append(row)
                            if unit_idx not in touched:
                                touched.append(unit_idx)

                        for unit_idx in touched:
                            unit = units[unit_idx]
                            if len(unit["scores"]) >= unit["frames_total"]:
                                tags = tagger.aggregate_scores(
                                    np.stack(unit["scores"], axis=0),
                                    general_threshold,
                                    character_threshold,
                                    hide_rating_tags,
                                    character_tags_first,
                                    multi_frame=multi_frame,
                                )
                                unit["scores"] = []
                                record_ok_item(unit["media_id"], tags, unit["existing_tags"])
                            elif unit["frames_total"] > 1 and unit["timestamps"]:
                                _save_frame_checkpoint(
                                    checkpoints_dir,
                                    unit["media_id"],
                                    unit["timestamps"],
                                    unit["scores"],
                                )
                                maybe_flush({
                                    "current_media_id": unit["media_id"],
                                    "current_filename": unit["filename"],
                                    "frames_done": len(unit["scores"]),
                                    "frames_total": unit["frames_total"],
                                })

                        target_size = tagger.next_batch_size(target_size, max_batch)
                finally:
                    cancel_pending()
                    # Flush any partial multi-frame checkpoints before leaving chunk
                    for u in units:
                        if u.get("scores") and u.get("timestamps") and len(u["timestamps"]) > 1:
                            _save_frame_checkpoint(checkpoints_dir, u["media_id"], u["timestamps"], u["scores"])

                if recovering_to_external:
                    break

            if recovering_to_external:
                return True

            if should_stop():
                self._finalize_stopped(job_id, cancel_event, processed, tagged, skipped, failed, has_predictions)
            else:
                self._update_meta(
                    job_id,
                    {
                        "status": "completed",
                        "processed": processed,
                        "tagged": tagged,
                        "skipped": skipped,
                        "failed": failed,
                        "has_predictions": has_predictions,
                        "current_media_id": None,
                        "current_filename": None,
                        "frames_done": 0,
                        "frames_total": 0,
                        "finished_at": _utc_now_iso(),
                    },
                    flush=True,
                )
            return False
        finally:
            tagger._reset_idle_timer()

    def _run_external_job(
        self,
        job_id: str,
        job_dir: Path,
        checkpoints_dir: Path,
        results_path: Path,
        snap: Dict[str, Any],
        remaining_ids: List[int],
        multi_frame: MultiFrameSettings,
        cancel_event: threading.Event,
        initial_counts: Tuple[int, int, int, int, bool],
    ) -> Optional[str]:
        """Run a background job against an external tagger; returns local fallback model if needed."""
        from ... import database as db_module
        from ...models import Media
        from ...routes.ai_tagger import find_media_file, postprocess_predicted_tags
        from sqlalchemy.orm import selectinload

        processed, tagged, skipped, failed, has_predictions = initial_counts
        provider = snap.get("external_provider") or PROVIDER_BLOMBOORU_TAGGER
        model_name = snap.get("model_name") or ""
        general_threshold = float(snap.get("general_threshold", 0.35))
        character_threshold = float(snap.get("character_threshold", 0.85))
        hide_rating_tags = bool(snap.get("hide_rating_tags", True))
        character_tags_first = bool(snap.get("character_tags_first", True))
        blacklisted_tags = list(snap.get("blacklisted_tags") or [])
        blacklisted_categories = list(snap.get("blacklisted_categories") or [])
        inference_config = snap.get("inference_config") if provider == PROVIDER_BLOMBOORU_TAGGER else None

        external_cfg = self._build_external_cfg_from_snap(snap)

        def should_stop() -> bool:
            return cancel_event.is_set() or self._shutdown_event.is_set()

        last_flush = time.monotonic()

        def maybe_flush(extra: Optional[Dict[str, Any]] = None, force: bool = False) -> None:
            nonlocal last_flush
            now_mono = time.monotonic()
            do_flush = force or (now_mono - last_flush >= META_FLUSH_INTERVAL)
            payload = {
                "processed": processed,
                "tagged": tagged,
                "skipped": skipped,
                "failed": failed,
                "has_predictions": has_predictions,
            }
            if extra:
                payload.update(extra)
            self._update_meta(job_id, payload, flush=do_flush)
            if do_flush:
                last_flush = now_mono

        def record_error_item(mid: int, error_msg: str) -> None:
            nonlocal processed, failed
            _append_jsonl(results_path, {"media_id": mid, "status": "error", "error": error_msg})
            _delete_frame_checkpoint(checkpoints_dir, mid)
            processed += 1
            failed += 1
            maybe_flush()

        def record_ok_item(mid: int, raw_tags: List[dict], current_tag_names: Set[str]) -> None:
            nonlocal processed, tagged, skipped, has_predictions
            db = db_module.SessionLocal()
            try:
                final_tags = postprocess_predicted_tags(
                    raw_tags, db, blacklisted_tags, blacklisted_categories
                )
            finally:
                db.close()
            tag_names = _extract_tag_names(final_tags)
            has_new = any(t.lower() not in current_tag_names for t in tag_names)
            _append_jsonl(
                results_path,
                {
                    "media_id": mid,
                    "status": "ok",
                    "tags": tag_names,
                    "has_new_tags": has_new,
                },
            )
            _delete_frame_checkpoint(checkpoints_dir, mid)
            processed += 1
            if tag_names:
                has_predictions = True
            if has_new:
                tagged += 1
            else:
                skipped += 1
            maybe_flush({"frames_done": 0, "frames_total": 0})

        def sleep_cancellable(delay: float) -> bool:
            deadline = time.monotonic() + delay
            while time.monotonic() < deadline:
                if should_stop():
                    return False
                time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
            return not should_stop()

        def call_with_retry(fn: Callable[[], Any]) -> Any:
            last_exc: Optional[Exception] = None
            for attempt in range(len(EXTERNAL_RETRY_DELAYS) + 1):
                if should_stop():
                    return None
                try:
                    return fn()
                except (ExternalTaggerUnreachableError, ExternalTaggerTimeoutError) as e:
                    last_exc = e
                    if attempt < len(EXTERNAL_RETRY_DELAYS):
                        if not sleep_cancellable(EXTERNAL_RETRY_DELAYS[attempt]):
                            return None
                        continue
                    raise
            if last_exc:
                raise last_exc
            return None

        try:
            client = create_external_client(external_cfg)
        except ExternalTaggerError as e:
            self._update_meta(
                job_id,
                {
                    "status": "failed",
                    "error": e.message_key,
                    "current_media_id": None,
                    "current_filename": None,
                    "frames_done": 0,
                    "frames_total": 0,
                    "finished_at": _utc_now_iso(),
                },
                flush=True,
            )
            return None

        max_side = resolve_external_frame_max_side(inference_config)
        batch_size = resolve_external_batch_size(provider, inference_config)

        for chunk_start in range(0, len(remaining_ids), DB_FETCH_BATCH_SIZE):
            if should_stop():
                break
            chunk_ids = remaining_ids[chunk_start:chunk_start + DB_FETCH_BATCH_SIZE]

            db = db_module.SessionLocal()
            try:
                media_records = (
                    db.query(Media)
                    .options(selectinload(Media.tags))
                    .filter(Media.id.in_(chunk_ids))
                    .all()
                )
                media_info: Dict[int, Tuple[str, Optional[float], Set[str]]] = {
                    m.id: (
                        m.filename,
                        m.duration,
                        {t.name.lower() for t in (m.tags or []) if t.name},
                    )
                    for m in media_records
                }
            finally:
                db.close()

            for mid in chunk_ids:
                if should_stop():
                    break
                info = media_info.get(mid)
                if info is None:
                    record_error_item(mid, "Media not found")
                    continue
                filename, duration, existing_tag_names = info
                file_path = find_media_file(filename)
                if not file_path:
                    record_error_item(mid, "File not found")
                    continue

                ckpt = _load_external_frame_checkpoint(checkpoints_dir, mid)
                saved_ts: Optional[List[float]] = None
                collected_frame_tags: List[List[Dict[str, Any]]] = []
                if ckpt is not None:
                    saved_ts, collected_frame_tags = ckpt
                    rem_ts = saved_ts[len(collected_frame_tags):]
                    if rem_ts:
                        encoded_frames = prepare_external_frames_for_timestamps(
                            str(file_path), rem_ts, max_side=max_side, is_cancelled=should_stop, duration=duration
                        )
                    else:
                        encoded_frames = []
                else:
                    encoded_frames, saved_ts = prepare_external_frames_with_timestamps(
                        str(file_path), multi_frame, max_side=max_side, is_cancelled=should_stop, duration=duration
                    )

                if should_stop():
                    if saved_ts and len(saved_ts) > 1 and collected_frame_tags:
                        _save_external_frame_checkpoint(checkpoints_dir, mid, saved_ts, collected_frame_tags)
                    break

                if encoded_frames is None:
                    if collected_frame_tags:
                        tags = aggregate_external_frame_tags(
                            collected_frame_tags,
                            general_threshold,
                            character_threshold,
                            multi_frame.consistency,
                            hide_rating_tags,
                            character_tags_first,
                        )
                        record_ok_item(mid, tags, existing_tag_names)
                    else:
                        record_ok_item(mid, [], existing_tag_names)
                    continue

                frames_total = len(collected_frame_tags) + len(encoded_frames)
                if frames_total > 1:
                    if saved_ts and len(saved_ts) > 1 and ckpt is None:
                        _save_external_frame_checkpoint(checkpoints_dir, mid, saved_ts, collected_frame_tags)
                    maybe_flush({
                        "current_media_id": mid,
                        "current_filename": filename,
                        "frames_done": len(collected_frame_tags),
                        "frames_total": frames_total,
                    })

                try:
                    for offset in range(0, len(encoded_frames), batch_size):
                        if should_stop():
                            break
                        png_chunk = encoded_frames[offset:offset + batch_size]

                        def do_infer_chunk(chunk_bytes=png_chunk):
                            if provider == PROVIDER_BLOMBOORU_TAGGER:
                                return infer_external_frame_batch(
                                    client=client,
                                    provider=provider,
                                    png_frames=chunk_bytes,
                                    model_name=model_name,
                                    general_threshold=general_threshold,
                                    character_threshold=character_threshold,
                                    character_tags_first=character_tags_first,
                                    db=None,
                                    inference_config=inference_config,
                                )
                            infer_db = db_module.SessionLocal()
                            try:
                                return infer_external_frame_batch(
                                    client=client,
                                    provider=provider,
                                    png_frames=chunk_bytes,
                                    model_name=model_name,
                                    general_threshold=general_threshold,
                                    character_threshold=character_threshold,
                                    character_tags_first=character_tags_first,
                                    db=infer_db,
                                    inference_config=None,
                                )
                            finally:
                                infer_db.close()

                        chunk_tags = call_with_retry(do_infer_chunk)
                        if chunk_tags is None or should_stop():
                            break
                        collected_frame_tags.extend(chunk_tags)
                        if frames_total > 1 and saved_ts and len(collected_frame_tags) < frames_total:
                            _save_external_frame_checkpoint(checkpoints_dir, mid, saved_ts, collected_frame_tags)
                            maybe_flush({
                                "current_media_id": mid,
                                "current_filename": filename,
                                "frames_done": len(collected_frame_tags),
                                "frames_total": frames_total,
                            })
                except (ExternalTaggerUnreachableError, ExternalTaggerTimeoutError) as e:
                    if snap.get("fallback_to_local"):
                        fallback_model = (
                            snap.get("local_fallback_model_name")
                            or (settings.WD_TAGGER_SETTINGS or {}).get("model_name")
                        )
                        if fallback_model and WDTagger.is_valid_model(fallback_model) and WDTagger.is_model_downloaded(fallback_model):
                            _delete_frame_checkpoint(checkpoints_dir, mid)
                            logger.warning(f"External tagger unreachable for job '{job_id}', falling back locally to '{fallback_model}'")
                            return fallback_model

                    if saved_ts and len(saved_ts) > 1 and collected_frame_tags:
                        _save_external_frame_checkpoint(checkpoints_dir, mid, saved_ts, collected_frame_tags)
                    self._update_meta(
                        job_id,
                        {
                            "status": "interrupted",
                            "error": e.message_key,
                            "processed": processed,
                            "tagged": tagged,
                            "skipped": skipped,
                            "failed": failed,
                            "has_predictions": has_predictions,
                            "current_media_id": None,
                            "current_filename": None,
                            "frames_done": 0,
                            "frames_total": 0,
                        },
                        flush=True,
                    )
                    return None
                except (ExternalTaggerAuthError, ExternalTaggerConfigError) as e:
                    if saved_ts and len(saved_ts) > 1 and collected_frame_tags:
                        _save_external_frame_checkpoint(checkpoints_dir, mid, saved_ts, collected_frame_tags)
                    self._update_meta(
                        job_id,
                        {
                            "status": "failed",
                            "error": e.message_key,
                            "processed": processed,
                            "tagged": tagged,
                            "skipped": skipped,
                            "failed": failed,
                            "has_predictions": has_predictions,
                            "current_media_id": None,
                            "current_filename": None,
                            "frames_done": 0,
                            "frames_total": 0,
                            "finished_at": _utc_now_iso(),
                        },
                        flush=True,
                    )
                    return None
                except ExternalTaggerError as e:
                    record_error_item(mid, e.message_key)
                    continue

                if should_stop():
                    if saved_ts and len(saved_ts) > 1 and collected_frame_tags:
                        _save_external_frame_checkpoint(checkpoints_dir, mid, saved_ts, collected_frame_tags)
                    break

                tags = aggregate_external_frame_tags(
                    collected_frame_tags,
                    general_threshold,
                    character_threshold,
                    multi_frame.consistency,
                    hide_rating_tags,
                    character_tags_first,
                )
                record_ok_item(mid, tags, existing_tag_names)

        if should_stop():
            self._finalize_stopped(job_id, cancel_event, processed, tagged, skipped, failed, has_predictions)
        else:
            self._update_meta(
                job_id,
                {
                    "status": "completed",
                    "processed": processed,
                    "tagged": tagged,
                    "skipped": skipped,
                    "failed": failed,
                    "has_predictions": has_predictions,
                    "current_media_id": None,
                    "current_filename": None,
                    "frames_done": 0,
                    "frames_total": 0,
                    "finished_at": _utc_now_iso(),
                },
                flush=True,
            )
        return None

    def _finalize_stopped(
        self,
        job_id: str,
        cancel_event: threading.Event,
        processed: int,
        tagged: int,
        skipped: int,
        failed: int,
        has_predictions: bool,
    ) -> None:
        final_status = "cancelled" if cancel_event.is_set() else "interrupted"
        self._update_meta(
            job_id,
            {
                "status": final_status,
                "processed": processed,
                "tagged": tagged,
                "skipped": skipped,
                "failed": failed,
                "has_predictions": has_predictions,
                "current_media_id": None,
                "current_filename": None,
                "frames_done": 0,
                "frames_total": 0,
                "finished_at": _utc_now_iso() if final_status == "cancelled" else None,
            },
            flush=True,
        )

ai_tagger_job_manager = AITaggerJobManager()
