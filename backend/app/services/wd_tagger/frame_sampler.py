from __future__ import annotations

import bisect
import math
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Callable, Hashable, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image

from ...utils.logger import logger
from ...utils.perceptual_hash import compute_phash_from_image, mirror_hamming_distance

EDGE_SKIP_FRACTION = 0.03
ATTEMPT_MULTIPLIER = 3
MIN_GAP_SECONDS = 0.25
EXTRACT_LONG_SIDE = 768
LUMA_MIN_MEAN = 8.0
LUMA_MAX_MEAN = 247.0
LUMA_MIN_STD = 6.0
FFMPEG_FRAME_TIMEOUT = 30
FFMPEG_PROBE_TIMEOUT = 15
DEFAULT_ANIMATED_FRAME_MS = 100
MAX_FRAMES_LIMIT = 32

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_FPS_RE = re.compile(r"Stream\s+#\d+:\d+.*?Video:.*?(\d+(?:\.\d+)?)\s+fps")

# Dedicated pool for ffmpeg frame reads (kept separate from the tagger's preprocess pool)
_read_executor: Optional[ThreadPoolExecutor] = None
_read_executor_lock = threading.Lock()

def _get_read_executor() -> ThreadPoolExecutor:
    global _read_executor
    if _read_executor is None:
        with _read_executor_lock:
            if _read_executor is None:
                _read_executor = ThreadPoolExecutor(
                    max_workers=min(4, os.cpu_count() or 4),
                    thread_name_prefix="wd_frame_read",
                )
    return _read_executor

def shutdown_frame_sampler() -> None:
    global _read_executor
    with _read_executor_lock:
        if _read_executor is not None:
            _read_executor.shutdown(wait=False, cancel_futures=True)
            _read_executor = None

def target_frame_count(duration_s: Optional[float], max_frames: int, available_frames: Optional[int] = None) -> int:
    """Number of distinct frames to aim for, based on duration and the admin cap."""
    max_frames = max(1, min(int(max_frames), MAX_FRAMES_LIMIT))
    if not duration_s or duration_s <= 0:
        k = 1.0
    elif duration_s <= 10:
        k = 4.0
    elif duration_s <= 60:
        k = 4.0 + 4.0 * (duration_s - 10.0) / 50.0
    else:
        k = 8.0 + 2.0 * math.log2(duration_s / 60.0)
    count = max(1, min(int(round(k)), max_frames))
    if available_frames:
        count = min(count, max(1, int(available_frames)))
    return count

def _downscale(img: Image.Image, long_side: int = EXTRACT_LONG_SIDE) -> Image.Image:
    if max(img.size) > long_side:
        img = img.copy()
        img.thumbnail((long_side, long_side), Image.Resampling.BILINEAR)
    return img

def _flatten_to_rgb(img: Image.Image) -> Image.Image:
    if img.mode == "RGB":
        return img
    if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
        rgba = img.convert("RGBA")
        canvas = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        canvas.alpha_composite(rgba)
        return canvas.convert("RGB")
    return img.convert("RGB")

class VideoFrameReader:
    """Reads single frames from a video with fast ffmpeg input seeking."""

    def __init__(
        self,
        file_path: str,
        ffmpeg_exe: Optional[str] = None,
        duration: Optional[float] = None,
    ):
        self.file_path = str(file_path)
        if ffmpeg_exe is None:
            import imageio_ffmpeg
            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        self.ffmpeg_exe = ffmpeg_exe
        self.duration: Optional[float] = float(duration) if duration and duration > 0 else None
        self.frame_count: Optional[int] = None
        self.min_gap = MIN_GAP_SECONDS
        if self.duration is None:
            self._probe()

    def _run_cancellable(
        self,
        cmd: Sequence[str],
        timeout: float,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> Tuple[Optional[int], bytes, bytes]:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + timeout
        try:
            while True:
                if is_cancelled and is_cancelled():
                    proc.kill()
                    proc.communicate()
                    return None, b"", b""
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc.kill()
                    proc.communicate()
                    return None, b"", b""
                step = min(0.1, remaining) if is_cancelled else remaining
                try:
                    out, err = proc.communicate(timeout=step)
                    return proc.returncode, out, err
                except subprocess.TimeoutExpired:
                    continue
        except Exception:
            try:
                proc.kill()
                proc.communicate()
            except Exception:
                pass
            raise

    def _probe(self) -> None:
        try:
            _, _, stderr_bytes = self._run_cancellable(
                [self.ffmpeg_exe, "-hide_banner", "-nostdin", "-i", self.file_path],
                timeout=FFMPEG_PROBE_TIMEOUT,
            )
        except Exception as e:
            logger.debug(f"Frame sampler: probe failed for {self.file_path}: {e}")
            return
        stderr = stderr_bytes.decode("utf-8", errors="replace")
        m = _DURATION_RE.search(stderr)
        if m:
            hours, minutes, seconds = int(m.group(1)), int(m.group(2)), float(m.group(3))
            duration = hours * 3600 + minutes * 60 + seconds
            if duration > 0:
                self.duration = duration
        fps_match = _FPS_RE.search(stderr)
        if fps_match and self.duration:
            try:
                fps = float(fps_match.group(1))
                if fps > 0:
                    self.frame_count = max(1, int(self.duration * fps))
                    self.min_gap = max(MIN_GAP_SECONDS, 1.0 / fps)
            except ValueError:
                pass

    def frame_key(self, t: float) -> Hashable:
        return round(t, 3)

    def _read_one(
        self,
        t: float,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> Optional[Image.Image]:
        if is_cancelled and is_cancelled():
            return None
        scale = (
            f"scale=w='min({EXTRACT_LONG_SIDE},iw)':h='min({EXTRACT_LONG_SIDE},ih)'"
            ":force_original_aspect_ratio=decrease"
        )
        cmd = [
            self.ffmpeg_exe, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-threads", "2",
            "-ss", f"{max(0.0, t):.3f}",
            "-i", self.file_path,
            "-map", "0:V:0",
            "-frames:v", "1",
            "-vf", scale,
            "-f", "image2pipe", "-c:v", "bmp",
            "pipe:1",
        ]
        try:
            rc, stdout, _ = self._run_cancellable(
                cmd, timeout=FFMPEG_FRAME_TIMEOUT, is_cancelled=is_cancelled,
            )
        except Exception as e:
            logger.debug(f"Frame sampler: ffmpeg read failed at {t:.3f}s for {self.file_path}: {e}")
            return None
        if rc != 0 or not stdout:
            return None
        try:
            with Image.open(BytesIO(stdout)) as img:
                img.load()
                return _flatten_to_rgb(img)
        except Exception:
            return None

    def read_many(
        self,
        timestamps: Sequence[float],
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> List[Optional[Image.Image]]:
        if not timestamps:
            return []
        if is_cancelled and is_cancelled():
            return [None] * len(timestamps)
        if len(timestamps) == 1:
            return [self._read_one(timestamps[0], is_cancelled=is_cancelled)]
        return list(_get_read_executor().map(lambda t: self._read_one(t, is_cancelled=is_cancelled), timestamps))

    def close(self) -> None:
        pass

class AnimatedImageFrameReader:
    """Reads frames from an animated GIF/WebP/APNG by timestamp (sequential Pillow seeks)."""

    def __init__(self, image: Image.Image):
        self.image = image
        n_frames = int(getattr(image, "n_frames", 1) or 1)
        starts: List[float] = []
        total_ms = 0.0
        min_ms = None
        for i in range(n_frames):
            try:
                image.seek(i)
            except EOFError:
                break
            starts.append(total_ms / 1000.0)
            ms = image.info.get("duration") or 0
            try:
                ms = float(ms)
            except (TypeError, ValueError):
                ms = 0.0
            if ms <= 0:
                ms = DEFAULT_ANIMATED_FRAME_MS
            total_ms += ms
            min_ms = ms if min_ms is None else min(min_ms, ms)
        try:
            image.seek(0)
        except EOFError:
            pass
        self._starts = starts or [0.0]
        self.frame_count = len(self._starts)
        self.duration = total_ms / 1000.0 if total_ms > 0 else None
        self.min_gap = (min_ms or DEFAULT_ANIMATED_FRAME_MS) / 1000.0

    def _index_for(self, t: float) -> int:
        idx = bisect.bisect_right(self._starts, max(0.0, t)) - 1
        return max(0, min(idx, self.frame_count - 1))

    def frame_key(self, t: float) -> Hashable:
        return self._index_for(t)

    def read_many(
        self,
        timestamps: Sequence[float],
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> List[Optional[Image.Image]]:
        # Pillow composites animation frames incrementally, so read in frame order.
        order = sorted(range(len(timestamps)), key=lambda i: timestamps[i])
        out: List[Optional[Image.Image]] = [None] * len(timestamps)
        for i in order:
            if is_cancelled and is_cancelled():
                break
            try:
                self.image.seek(self._index_for(timestamps[i]))
                frame = _flatten_to_rgb(self.image)
                if frame is self.image:
                    frame = self.image.copy()
                out[i] = _downscale(frame)
            except Exception as e:
                logger.debug(f"Frame sampler: animated frame read failed at {timestamps[i]:.3f}s: {e}")
                out[i] = None
        return out

    def close(self) -> None:
        try:
            self.image.close()
        except Exception:
            pass

@dataclass
class FrameAnalysis:
    phash: Optional[int]
    luma_mean: float
    luma_std: float

    @property
    def is_non_content(self) -> bool:
        return (
            self.phash is None
            or self.luma_mean < LUMA_MIN_MEAN
            or self.luma_mean > LUMA_MAX_MEAN
            or self.luma_std < LUMA_MIN_STD
        )

def analyze_frame(img: Image.Image) -> FrameAnalysis:
    grey = img.convert("L").resize((64, 64), Image.Resampling.BILINEAR)
    arr = np.asarray(grey, dtype=np.float32)
    try:
        phash = compute_phash_from_image(img)
    except Exception:
        phash = None
    return FrameAnalysis(phash=phash, luma_mean=float(arr.mean()), luma_std=float(arr.std()))

@dataclass
class SampledFrames:
    frames: List[Image.Image] = field(default_factory=list)
    timestamps: List[float] = field(default_factory=list)
    target: int = 0
    duration: Optional[float] = None
    attempts: int = 0
    failed_reads: int = 0
    rejected_non_content: int = 0
    rejected_duplicate: int = 0
    used_fallback: bool = False

    def describe(self) -> str:
        return (
            f"{len(self.frames)}/{self.target} frames accepted "
            f"(attempts={self.attempts}, failed={self.failed_reads}, "
            f"non_content={self.rejected_non_content}, duplicates={self.rejected_duplicate}, "
            f"fallback={self.used_fallback}, duration={self.duration})"
        )

def next_gap_midpoints(tried: Sequence[float], lo: float, hi: float, count: int, min_gap: float) -> List[float]:
    """Midpoints of the largest untried gaps, picked one at a time (each pick splits its gap)."""
    points = sorted(set([lo, hi] + [t for t in tried if lo <= t <= hi]))
    picks: List[float] = []
    for _ in range(max(0, count)):
        best_len, best_mid = -1.0, None
        for a, b in zip(points, points[1:]):
            gap = b - a
            if gap > best_len:
                best_len, best_mid = gap, (a + b) / 2.0
        if best_mid is None or best_len < min_gap:
            break
        picks.append(best_mid)
        bisect.insort(points, best_mid)
    return picks

def sample_frames(
    reader,
    max_frames: int,
    dedup_max_distance: int,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> SampledFrames:
    """Pick up to ``target_frame_count`` distinct, content-bearing frames from ``reader``."""
    duration = reader.duration
    target = target_frame_count(duration, max_frames, getattr(reader, "frame_count", None))
    result = SampledFrames(target=target, duration=duration)

    if not duration or duration <= 0:
        lo = hi = 0.0
        initial = [0.0]
    else:
        if duration < 1.0:
            lo, hi = 0.0, duration
        else:
            lo, hi = duration * EDGE_SKIP_FRACTION, duration * (1.0 - EDGE_SKIP_FRACTION)
        step = (hi - lo) / target
        initial = [lo + (i + 0.5) * step for i in range(target)]

    max_attempts = ATTEMPT_MULTIPLIER * target
    min_gap = max(1e-3, float(getattr(reader, "min_gap", MIN_GAP_SECONDS)))
    tried: List[float] = []
    tried_keys = set()
    accepted: List[Tuple[float, Image.Image, int]] = []
    fallback: Optional[Tuple[float, float, Image.Image]] = None  # (detail, t, image)

    pending = initial
    guard = 0
    while pending and guard < 8 * max_attempts + 8:
        guard += 1
        if is_cancelled and is_cancelled():
            break

        to_read: List[float] = []
        for t in pending:
            tried.append(t)
            key = reader.frame_key(t)
            if key in tried_keys:
                continue
            tried_keys.add(key)
            to_read.append(t)

        if to_read:
            try:
                images = reader.read_many(to_read, is_cancelled=is_cancelled)
            except TypeError:
                images = reader.read_many(to_read)
            result.attempts += len(to_read)
            for t, img in sorted(zip(to_read, images), key=lambda pair: pair[0]):
                if img is None:
                    result.failed_reads += 1
                    continue
                if len(accepted) >= target:
                    try:
                        img.close()
                    except Exception:
                        pass
                    continue
                info = analyze_frame(img)
                if info.is_non_content:
                    result.rejected_non_content += 1
                    if fallback is None or info.luma_std > fallback[0]:
                        if fallback is not None:
                            try:
                                fallback[2].close()
                            except Exception:
                                pass
                        fallback = (info.luma_std, t, img)
                    else:
                        try:
                            img.close()
                        except Exception:
                            pass
                    continue
                if any(
                    mirror_hamming_distance(info.phash, other_hash) <= dedup_max_distance
                    for _, _, other_hash in accepted
                ):
                    result.rejected_duplicate += 1
                    try:
                        img.close()
                    except Exception:
                        pass
                    continue
                accepted.append((t, img, info.phash))

        if len(accepted) >= target or result.attempts >= max_attempts or hi <= lo:
            break
        need = min(target - len(accepted), max_attempts - result.attempts)
        pending = next_gap_midpoints(tried, lo, hi, need, min_gap)

    if not accepted and fallback is None and not (is_cancelled and is_cancelled()):
        key0 = reader.frame_key(0.0)
        if key0 not in tried_keys:
            try:
                first_imgs = reader.read_many([0.0], is_cancelled=is_cancelled)
            except TypeError:
                first_imgs = reader.read_many([0.0])
            result.attempts += 1
            if first_imgs and first_imgs[0] is not None:
                fallback = (0.0, 0.0, first_imgs[0])

    if not accepted and fallback is not None:
        accepted.append((fallback[1], fallback[2], 0))
        result.used_fallback = True
    elif fallback is not None:
        try:
            fallback[2].close()
        except Exception:
            pass

    accepted.sort(key=lambda item: item[0])
    result.frames = [img for _, img, _ in accepted]
    result.timestamps = [t for t, _, _ in accepted]
    return result

def open_frame_reader(file_path: str, duration: Optional[float] = None):
    """Return a frame reader for videos and animated images, or ``None`` for still images."""
    from ...utils.format_registry import format_registry

    if format_registry.is_video(file_path):
        return VideoFrameReader(file_path, duration=duration), None

    img = Image.open(file_path)
    if getattr(img, "is_animated", False) and int(getattr(img, "n_frames", 1) or 1) > 1:
        return AnimatedImageFrameReader(img), None
    return None, img

def sample_file_frames(
    file_path: str,
    max_frames: int,
    dedup_max_distance: int,
    is_cancelled: Optional[Callable[[], bool]] = None,
    duration: Optional[float] = None,
) -> Tuple[List[Image.Image], Optional[SampledFrames]]:
    """Frames to tag for ``file_path``: sampled frames for animated media, else the single image."""
    reader, still = open_frame_reader(file_path, duration=duration)
    if reader is None:
        return [still], None
    try:
        sampled = sample_frames(reader, max_frames, dedup_max_distance, is_cancelled=is_cancelled)
    finally:
        reader.close()
    logger.debug(f"Frame sampler: {Path(file_path).name}: {sampled.describe()}")
    return sampled.frames, sampled
