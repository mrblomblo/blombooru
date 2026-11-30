from __future__ import annotations

import base64
from io import BytesIO
import ipaddress
import json
import socket
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import quote, urlparse

from PIL import Image
import requests

from .external_parser import filter_frame_tags, parse_external_response, resolve_missing_categories
from .frame_sampler import _flatten_to_rgb, open_frame_reader, sample_file_frames
from .multiframe import MultiFrameSettings

PROVIDER_BLOMBOORU_TAGGER = "blombooru_tagger"
PROVIDER_DANBOORU_AUTOTAGGER = "danbooru_autotagger"
PROVIDER_GENERIC = "generic"

VALID_EXTERNAL_PROVIDERS = (
    PROVIDER_BLOMBOORU_TAGGER,
    PROVIDER_DANBOORU_AUTOTAGGER,
    PROVIDER_GENERIC,
)
VALID_REQUEST_FORMATS = ("multipart", "json_base64")

EXTERNAL_TIMEOUT_RANGE = (5, 600)
DEFAULT_EXTERNAL_TIMEOUT = 60
DEFAULT_FRAME_MAX_SIDE = 768
EXTERNAL_RECOVERY_PROBE_INTERVAL = 30.0

_BLOCKED_HOSTNAMES = {
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
}

class ExternalTaggerError(Exception):
    """Base error for external AI tagger communication."""

    message_key: str = "admin.ai_tagger.error_external_unreachable"
    http_status: int = 502

    def __init__(self, detail: str = "", message_key: Optional[str] = None, http_status: Optional[int] = None):
        if message_key:
            self.message_key = message_key
        if http_status is not None:
            self.http_status = http_status
        self.detail = detail or self.message_key
        super().__init__(self.detail)

class ExternalTaggerConfigError(ExternalTaggerError):
    message_key = "admin.ai_tagger.error_external_invalid_url"
    http_status = 400

class ExternalTaggerUnreachableError(ExternalTaggerError):
    message_key = "admin.ai_tagger.error_external_unreachable"
    http_status = 502

class ExternalTaggerTimeoutError(ExternalTaggerError):
    message_key = "admin.ai_tagger.error_external_timeout"
    http_status = 504

class ExternalTaggerAuthError(ExternalTaggerError):
    message_key = "admin.ai_tagger.error_external_auth"
    http_status = 502

class ExternalTaggerResponseError(ExternalTaggerError):
    message_key = "admin.ai_tagger.error_external_invalid_response"
    http_status = 502

class ExternalTaggerRemoteAPIError(ExternalTaggerError):
    message_key = "admin.ai_tagger.error_external_invalid_response"
    http_status = 502

def clamp_external_timeout(value: Any, default: int = DEFAULT_EXTERNAL_TIMEOUT) -> int:
    try:
        num = int(round(float(value)))
    except (TypeError, ValueError):
        num = default
    return max(EXTERNAL_TIMEOUT_RANGE[0], min(EXTERNAL_TIMEOUT_RANGE[1], num))

def validate_external_url(raw_url: str) -> str:
    """Validate an external tagger URL, permitting LAN, loopback, and Tailscale while blocking unsafe targets."""
    url = (raw_url or "").strip()
    if not url:
        raise ExternalTaggerConfigError("External URL is required", "admin.ai_tagger.error_external_invalid_url")

    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ExternalTaggerConfigError("External URL must use http or https", "admin.ai_tagger.error_external_invalid_url")

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ExternalTaggerConfigError("External URL must include a hostname", "admin.ai_tagger.error_external_invalid_url")

    if hostname in _BLOCKED_HOSTNAMES:
        raise ExternalTaggerConfigError("Blocked metadata host", "admin.ai_tagger.error_external_invalid_url")

    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None

    if ip is not None:
        if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            raise ExternalTaggerConfigError("Blocked IP address", "admin.ai_tagger.error_external_invalid_url")

    return url.rstrip("/")

def build_auth_headers(
    api_key: str,
    auth_header: str = "Authorization",
    auth_prefix: str = "Bearer",
) -> Dict[str, str]:
    token = (api_key or "").strip()
    if not token:
        return {}
    header_name = (auth_header or "Authorization").strip() or "Authorization"
    prefix = (auth_prefix or "").strip()
    if any(c in header_name for c in ("\r", "\n")) or any(c in token for c in ("\r", "\n")) or any(c in prefix for c in ("\r", "\n")):
        raise ExternalTaggerConfigError("Invalid authentication header value", "admin.ai_tagger.error_external_invalid_url")
    value = f"{prefix} {token}" if prefix else token
    return {header_name: value}

def mask_external_settings(ext: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    data = dict(ext or {})
    has_key = bool((data.get("api_key") or "").strip())
    data["api_key"] = "***" if has_key else ""
    data["has_api_key"] = has_key
    return data

def merge_external_settings(existing: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(existing or {})
    if "enabled" in incoming and incoming["enabled"] is not None:
        merged["enabled"] = bool(incoming["enabled"])
    if "provider" in incoming and incoming["provider"] is not None:
        provider = str(incoming["provider"]).strip()
        if provider not in VALID_EXTERNAL_PROVIDERS:
            raise ExternalTaggerConfigError(f"Unsupported provider: {provider}", "admin.ai_tagger.error_external_invalid_provider")
        merged["provider"] = provider
    if "url" in incoming and incoming["url"] is not None:
        url_val = str(incoming["url"]).strip()
        if url_val:
            url_val = validate_external_url(url_val)
        merged["url"] = url_val
    if "api_key" in incoming and incoming["api_key"] is not None:
        raw_key = str(incoming["api_key"])
        if raw_key != "***":
            merged["api_key"] = raw_key.strip()
    if "auth_header" in incoming and incoming["auth_header"] is not None:
        merged["auth_header"] = str(incoming["auth_header"]).strip() or "Authorization"
    if "auth_prefix" in incoming and incoming["auth_prefix"] is not None:
        merged["auth_prefix"] = str(incoming["auth_prefix"]).strip()
    if "request_format" in incoming and incoming["request_format"] is not None:
        fmt = str(incoming["request_format"]).strip()
        if fmt in VALID_REQUEST_FORMATS:
            merged["request_format"] = fmt
    if "image_field" in incoming and incoming["image_field"] is not None:
        merged["image_field"] = str(incoming["image_field"]).strip() or "file"
    if "base64_data_uri" in incoming and incoming["base64_data_uri"] is not None:
        merged["base64_data_uri"] = bool(incoming["base64_data_uri"])
    if "model_name" in incoming and incoming["model_name"] is not None:
        merged["model_name"] = str(incoming["model_name"]).strip()
    if "timeout_seconds" in incoming and incoming["timeout_seconds"] is not None:
        merged["timeout_seconds"] = clamp_external_timeout(incoming["timeout_seconds"], merged.get("timeout_seconds", DEFAULT_EXTERNAL_TIMEOUT))
    if "fallback_to_local" in incoming and incoming["fallback_to_local"] is not None:
        merged["fallback_to_local"] = bool(incoming["fallback_to_local"])
    if not isinstance(merged.get("model_settings"), dict):
        merged["model_settings"] = {}
    return merged

def encode_pil_frame_png(img: Image.Image, max_side: int = DEFAULT_FRAME_MAX_SIDE) -> bytes:
    """Flatten image transparency onto white RGB, cap longest side, and encode as lossless PNG."""
    rgb = _flatten_to_rgb(img)
    limit = max(DEFAULT_FRAME_MAX_SIDE, int(max_side or DEFAULT_FRAME_MAX_SIDE))
    if max(rgb.size) > limit:
        if rgb is img:
            rgb = rgb.copy()
        rgb.thumbnail((limit, limit), Image.Resampling.BILINEAR)
    buf = BytesIO()
    rgb.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()

def _make_timeout(timeout_seconds: int) -> Tuple[float, float]:
    total = float(clamp_external_timeout(timeout_seconds))
    connect = min(10.0, total)
    return (connect, total)

def _raise_for_request_error(exc: Exception) -> None:
    if isinstance(exc, requests.Timeout):
        raise ExternalTaggerTimeoutError(str(exc)) from exc
    if isinstance(exc, requests.RequestException):
        raise ExternalTaggerUnreachableError(str(exc)) from exc
    raise ExternalTaggerUnreachableError(str(exc)) from exc

def _check_http_response(resp: requests.Response) -> None:
    if 300 <= resp.status_code < 400:
        raise ExternalTaggerResponseError("External server attempted a redirect")
    if resp.status_code in (401, 403):
        raise ExternalTaggerAuthError(f"HTTP {resp.status_code}")
    if resp.status_code >= 400:
        detail = ""
        try:
            data = resp.json()
            if isinstance(data, dict):
                detail = str(data.get("detail") or data.get("error") or data.get("message") or "")
        except Exception:
            detail = (resp.text or "").strip()[:200]
        if resp.status_code in (400, 404, 409):
            raise ExternalTaggerRemoteAPIError(
                detail or f"HTTP {resp.status_code}",
                message_key="admin.ai_tagger.error_external_invalid_response",
                http_status=resp.status_code,
            )
        raise ExternalTaggerResponseError(detail or f"HTTP {resp.status_code}")

def _parse_response_body(resp: requests.Response) -> Any:
    ctype = (resp.headers.get("content-type") or "").lower()
    if "application/json" in ctype or "+json" in ctype:
        try:
            return resp.json()
        except ValueError as e:
            raise ExternalTaggerResponseError(f"Invalid JSON: {e}") from e
    try:
        return resp.json()
    except ValueError:
        text = (resp.text or "").strip()
        if text:
            return text
        raise ExternalTaggerResponseError("Empty response from external tagger")

class BlombooruTaggerClient:
    """HTTP client for the standalone Blombooru External AI Tagger v1 API."""

    def __init__(self, url: str, api_key: str = "", timeout_seconds: int = DEFAULT_EXTERNAL_TIMEOUT):
        base = validate_external_url(url)
        if base.endswith("/v1"):
            base = base[:-3]
        self.base_url = base
        self.headers = build_auth_headers(api_key, "Authorization", "Bearer")
        self.timeout = _make_timeout(timeout_seconds)

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        headers = {**self.headers, **(kwargs.pop("headers", None) or {})}
        timeout = kwargs.pop("timeout", self.timeout)
        with requests.Session() as session:
            try:
                resp = session.request(
                    method,
                    f"{self.base_url}{path}",
                    headers=headers,
                    timeout=timeout,
                    allow_redirects=False,
                    **kwargs,
                )
            except requests.RequestException as e:
                _raise_for_request_error(e)
        _check_http_response(resp)
        return resp

    def get_health(self, timeout: Optional[Tuple[float, float]] = None) -> Dict[str, Any]:
        req_timeout = timeout or (min(5.0, self.timeout[0]), min(15.0, self.timeout[1]))
        resp = self._request("GET", "/v1/health", timeout=req_timeout)
        data = _parse_response_body(resp)
        if not isinstance(data, dict):
            raise ExternalTaggerResponseError("Expected JSON object from /v1/health")
        return data

    def list_models(self) -> List[Dict[str, Any]]:
        resp = self._request("GET", "/v1/models", timeout=(min(5.0, self.timeout[0]), min(20.0, self.timeout[1])))
        data = _parse_response_body(resp)
        if isinstance(data, dict) and isinstance(data.get("models"), list):
            return data["models"]
        if isinstance(data, list):
            return data
        raise ExternalTaggerResponseError("Expected model list from /v1/models")

    def get_model_status(self, model_name: str) -> Dict[str, Any]:
        resp = self._request("GET", f"/v1/model-status/{quote(model_name, safe='')}")
        data = _parse_response_body(resp)
        if not isinstance(data, dict):
            raise ExternalTaggerResponseError("Expected JSON object from /v1/model-status")
        return data

    def stream_download_model(self, model_name: str) -> Iterator[bytes]:
        with requests.Session() as session:
            try:
                resp = session.post(
                    f"{self.base_url}/v1/download/{quote(model_name, safe='')}",
                    headers=self.headers,
                    timeout=(self.timeout[0], None),
                    allow_redirects=False,
                    stream=True,
                )
            except requests.RequestException as e:
                _raise_for_request_error(e)
            try:
                _check_http_response(resp)
                for line in resp.iter_lines(decode_unicode=False):
                    if line is None:
                        continue
                    yield line + b"\n"
            finally:
                resp.close()

    def cancel_download(self, model_name: str) -> Dict[str, Any]:
        resp = self._request("POST", f"/v1/download/{quote(model_name, safe='')}/cancel")
        return _parse_response_body(resp) if resp.content else {"success": True}

    def cancel_all_downloads(self) -> Dict[str, Any]:
        resp = self._request("POST", "/v1/cancel-download")
        return _parse_response_body(resp) if resp.content else {"success": True}

    def delete_model(self, model_name: str) -> Dict[str, Any]:
        resp = self._request("DELETE", f"/v1/model/{quote(model_name, safe='')}")
        return _parse_response_body(resp) if resp.content else {"success": True}

    def upload_custom_model(
        self,
        files_payload: List[Tuple[str, Tuple[str, bytes, str]]],
        name: str = "",
    ) -> Dict[str, Any]:
        resp = self._request(
            "POST",
            "/v1/custom-models",
            files=files_payload,
            data={"name": name or ""},
            timeout=(self.timeout[0], max(300.0, self.timeout[1])),
        )
        data = _parse_response_body(resp)
        if not isinstance(data, dict):
            raise ExternalTaggerResponseError("Expected JSON object from /v1/custom-models")
        return data

    def load_model(self, model_name: str) -> Dict[str, Any]:
        resp = self._request("POST", "/v1/load", params={"model_name": model_name})
        data = _parse_response_body(resp)
        if not isinstance(data, dict):
            raise ExternalTaggerResponseError("Expected JSON object from /v1/load")
        return data

    def predict_frames(
        self,
        png_frames: Sequence[bytes],
        model_name: str,
        general_threshold: float,
        character_threshold: float,
        hide_rating_tags: bool,
        character_tags_first: bool,
        inference_config: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[List[Dict[str, Any]]], Dict[str, Any]]:
        payload: Dict[str, Any] = {
            "model_name": model_name,
            "general_threshold": float(general_threshold),
            "character_threshold": float(character_threshold),
            "hide_rating_tags": bool(hide_rating_tags),
            "character_tags_first": bool(character_tags_first),
        }
        if inference_config:
            payload["inference_config"] = inference_config

        files = [
            ("frames", (f"frame_{idx}.png", frame_bytes, "image/png"))
            for idx, frame_bytes in enumerate(png_frames)
        ]
        resp = self._request(
            "POST",
            "/v1/predict-frames",
            files=files,
            data={"payload": json.dumps(payload)},
        )
        data = _parse_response_body(resp)
        if not isinstance(data, dict) or not isinstance(data.get("frames"), list):
            raise ExternalTaggerResponseError("Expected {'frames': [...]} from /v1/predict-frames")

        frame_results: List[List[Dict[str, Any]]] = []
        for entry in data["frames"]:
            if isinstance(entry, dict) and isinstance(entry.get("tags"), list):
                frame_results.append(entry["tags"])
            elif isinstance(entry, list):
                frame_results.append(entry)
            else:
                raise ExternalTaggerResponseError("Invalid frame entry in /v1/predict-frames response")

        if len(frame_results) != len(png_frames):
            raise ExternalTaggerResponseError(
                f"Expected {len(png_frames)} frame results from /v1/predict-frames, got {len(frame_results)}"
            )
        return frame_results, data

    def test_model(
        self,
        png_bytes: bytes,
        model_name: str,
        general_threshold: float,
        character_threshold: float,
        hide_rating_tags: bool,
        character_tags_first: bool,
        inference_config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model_name": model_name,
            "general_threshold": float(general_threshold),
            "character_threshold": float(character_threshold),
            "hide_rating_tags": bool(hide_rating_tags),
            "character_tags_first": bool(character_tags_first),
        }
        if inference_config:
            payload["inference_config"] = inference_config
        resp = self._request(
            "POST",
            "/v1/test",
            files={"file": ("no-thumbnail.png", png_bytes, "image/png")},
            data={"payload": json.dumps(payload)},
        )
        data = _parse_response_body(resp)
        if not isinstance(data, dict):
            raise ExternalTaggerResponseError("Expected JSON object from /v1/test")
        return data

class DanbooruAutotaggerClient:
    """HTTP client for Danbooru Autotagger (POST /evaluate with format=json)."""

    def __init__(self, url: str, api_key: str = "", timeout_seconds: int = DEFAULT_EXTERNAL_TIMEOUT):
        base = validate_external_url(url)
        parsed = urlparse(base)
        if not parsed.path or parsed.path == "/":
            self.endpoint_url = f"{base}/evaluate"
        else:
            self.endpoint_url = base
        self.headers = build_auth_headers(api_key, "Authorization", "Bearer")
        self.timeout = _make_timeout(timeout_seconds)

    def predict_frame(self, png_bytes: bytes) -> Any:
        with requests.Session() as session:
            try:
                resp = session.post(
                    self.endpoint_url,
                    headers=self.headers,
                    files={"file": ("frame.png", png_bytes, "image/png")},
                    data={"format": "json"},
                    timeout=self.timeout,
                    allow_redirects=False,
                )
            except requests.RequestException as e:
                _raise_for_request_error(e)
        _check_http_response(resp)
        return _parse_response_body(resp)

class GenericHTTPClient:
    """HTTP client for custom / generic tagger endpoints supporting multipart or base64 JSON."""

    def __init__(
        self,
        url: str,
        api_key: str = "",
        auth_header: str = "Authorization",
        auth_prefix: str = "Bearer",
        request_format: str = "multipart",
        image_field: str = "file",
        base64_data_uri: bool = False,
        timeout_seconds: int = DEFAULT_EXTERNAL_TIMEOUT,
    ):
        self.endpoint_url = validate_external_url(url)
        self.headers = build_auth_headers(api_key, auth_header, auth_prefix)
        self.request_format = request_format if request_format in VALID_REQUEST_FORMATS else "multipart"
        self.image_field = (image_field or "file").strip() or "file"
        self.base64_data_uri = bool(base64_data_uri)
        self.timeout = _make_timeout(timeout_seconds)

    def predict_frame(self, png_bytes: bytes) -> Any:
        with requests.Session() as session:
            try:
                if self.request_format == "json_base64":
                    encoded = base64.b64encode(png_bytes).decode("ascii")
                    if self.base64_data_uri:
                        encoded = f"data:image/png;base64,{encoded}"
                    resp = session.post(
                        self.endpoint_url,
                        headers=self.headers,
                        json={self.image_field: encoded},
                        timeout=self.timeout,
                        allow_redirects=False,
                    )
                else:
                    resp = session.post(
                        self.endpoint_url,
                        headers=self.headers,
                        files={self.image_field: ("frame.png", png_bytes, "image/png")},
                        timeout=self.timeout,
                        allow_redirects=False,
                    )
            except requests.RequestException as e:
                _raise_for_request_error(e)
        _check_http_response(resp)
        return _parse_response_body(resp)

def create_external_client(external_cfg: Dict[str, Any]):
    provider = external_cfg.get("provider") or PROVIDER_BLOMBOORU_TAGGER
    url = external_cfg.get("url") or ""
    api_key = external_cfg.get("api_key") or ""
    timeout_seconds = clamp_external_timeout(external_cfg.get("timeout_seconds", DEFAULT_EXTERNAL_TIMEOUT))

    if provider == PROVIDER_BLOMBOORU_TAGGER:
        return BlombooruTaggerClient(url=url, api_key=api_key, timeout_seconds=timeout_seconds)
    if provider == PROVIDER_DANBOORU_AUTOTAGGER:
        return DanbooruAutotaggerClient(url=url, api_key=api_key, timeout_seconds=timeout_seconds)
    if provider == PROVIDER_GENERIC:
        return GenericHTTPClient(
            url=url,
            api_key=api_key,
            auth_header=external_cfg.get("auth_header") or "Authorization",
            auth_prefix=external_cfg.get("auth_prefix") if external_cfg.get("auth_prefix") is not None else "Bearer",
            request_format=external_cfg.get("request_format") or "multipart",
            image_field=external_cfg.get("image_field") or "file",
            base64_data_uri=bool(external_cfg.get("base64_data_uri", False)),
            timeout_seconds=timeout_seconds,
        )
    raise ExternalTaggerConfigError(f"Unsupported provider: {provider}", "admin.ai_tagger.error_external_invalid_provider")

def probe_external_server(external_cfg: Dict[str, Any], timeout_seconds: float = 3.0) -> bool:
    """Lightweight reachability check to detect when a previously offline external tagger returns."""
    provider = external_cfg.get("provider") or PROVIDER_BLOMBOORU_TAGGER
    try:
        if provider == PROVIDER_BLOMBOORU_TAGGER:
            probe_cfg = dict(external_cfg)
            probe_cfg["timeout_seconds"] = 5
            client = create_external_client(probe_cfg)
            if isinstance(client, BlombooruTaggerClient):
                health = client.get_health(timeout=(min(2.0, timeout_seconds), timeout_seconds))
            else:
                health = client.get_health()
            return isinstance(health, dict)

        url = validate_external_url(external_cfg.get("url") or "")
        parsed = urlparse(url)
        host = parsed.hostname
        if not host:
            return False
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        with socket.create_connection((host, port), timeout=min(2.0, timeout_seconds)):
            return True
    except Exception:
        return False

def test_external_connection(
    external_cfg: Dict[str, Any],
    test_image_bytes: Optional[bytes] = None,
) -> Dict[str, Any]:
    """Probe the configured external tagger and report latency, format/worker info, and remote models."""
    provider = external_cfg.get("provider") or PROVIDER_BLOMBOORU_TAGGER
    start = time.perf_counter()

    if provider == PROVIDER_BLOMBOORU_TAGGER:
        client = create_external_client(external_cfg)
        health = client.get_health()
        latency_ms = round((time.perf_counter() - start) * 1000.0, 1)
        remote_models: List[Dict[str, Any]] = []
        try:
            remote_models = client.list_models()
        except ExternalTaggerError:
            pass
        return {
            "success": True,
            "provider": provider,
            "latency_ms": latency_ms,
            "worker_info": health,
            "remote_models": remote_models,
            "detected_format": "blombooru_v1",
            "message_key": "common.connection_successful",
        }

    if not test_image_bytes:
        img = Image.new("RGB", (64, 64), (255, 255, 255))
        test_image_bytes = encode_pil_frame_png(img, max_side=64)

    client = create_external_client(external_cfg)
    raw = client.predict_frame(test_image_bytes)
    latency_ms = round((time.perf_counter() - start) * 1000.0, 1)
    try:
        parsed_items, _, detected_format = parse_external_response(raw)
    except ValueError as e:
        raise ExternalTaggerResponseError(str(e)) from e

    return {
        "success": True,
        "provider": provider,
        "latency_ms": latency_ms,
        "worker_info": None,
        "remote_models": [],
        "detected_format": detected_format,
        "tag_count": len(parsed_items),
        "message_key": "common.connection_successful",
    }

def resolve_external_inference_config(external_cfg: Dict[str, Any], model_name: str) -> Optional[Dict[str, Any]]:
    model_settings = external_cfg.get("model_settings")
    if isinstance(model_settings, dict) and model_name and isinstance(model_settings.get(model_name), dict):
        return dict(model_settings[model_name])
    return None

def resolve_external_frame_max_side(inference_config: Optional[Dict[str, Any]] = None) -> int:
    try:
        input_size = int((inference_config or {}).get("input_size") or 448)
    except (TypeError, ValueError):
        input_size = 448
    return max(DEFAULT_FRAME_MAX_SIDE, input_size)

def resolve_external_batch_size(provider: str, inference_config: Optional[Dict[str, Any]] = None) -> int:
    if provider != PROVIDER_BLOMBOORU_TAGGER:
        return 1
    try:
        bs = int((inference_config or {}).get("batch_size") or 8)
    except (TypeError, ValueError):
        bs = 8
    return max(1, min(32, bs))

def prepare_external_frames_with_timestamps(
    file_path: str,
    multi_frame: MultiFrameSettings,
    max_side: int = DEFAULT_FRAME_MAX_SIDE,
    is_cancelled=None,
    duration: Optional[float] = None,
) -> Tuple[Optional[List[bytes]], Optional[List[float]]]:
    """Sample frames for a file and encode them to lossless PNG bytes."""
    frames: List[Image.Image] = []
    try:
        frames, sampled = sample_file_frames(
            file_path,
            max_frames=multi_frame.effective_max_frames,
            dedup_max_distance=multi_frame.dedup_max_distance,
            is_cancelled=is_cancelled,
            duration=duration,
        )
        if is_cancelled and is_cancelled():
            return None, None
        if not frames:
            return None, None
        encoded = [encode_pil_frame_png(f, max_side=max_side) for f in frames]
        timestamps = list(sampled.timestamps) if sampled is not None and sampled.timestamps else None
        return encoded, timestamps
    except Exception:
        return None, None
    finally:
        for frame in frames:
            try:
                frame.close()
            except Exception:
                pass

def prepare_external_frames_for_timestamps(
    file_path: str,
    timestamps: Sequence[float],
    max_side: int = DEFAULT_FRAME_MAX_SIDE,
    is_cancelled=None,
    duration: Optional[float] = None,
) -> Optional[List[bytes]]:
    """Decode only the requested timestamps for resuming an animated external tagging job."""
    frames: List[Optional[Image.Image]] = []
    reader = None
    still = None
    try:
        if not timestamps:
            return []
        reader, still = open_frame_reader(file_path, duration=duration)
        if reader is None:
            if still is None:
                return None
            return [encode_pil_frame_png(still, max_side=max_side)]
        frames = reader.read_many(timestamps, is_cancelled=is_cancelled)
        if is_cancelled and is_cancelled():
            return None
        encoded = [encode_pil_frame_png(f, max_side=max_side) for f in frames if f is not None]
        return encoded if encoded else None
    except Exception:
        return None
    finally:
        if reader is not None:
            reader.close()
        if still is not None:
            try:
                still.close()
            except Exception:
                pass
        for frame in frames:
            if frame is not None:
                try:
                    frame.close()
                except Exception:
                    pass

def infer_external_frame_batch(
    client,
    provider: str,
    png_frames: Sequence[bytes],
    model_name: str,
    general_threshold: float,
    character_threshold: float,
    character_tags_first: bool,
    db=None,
    inference_config: Optional[Dict[str, Any]] = None,
) -> List[List[Dict[str, Any]]]:
    """Send a batch (or single frame) to an external tagger and return per-frame filtered tag dicts."""
    if not png_frames:
        return []
    if provider == PROVIDER_BLOMBOORU_TAGGER:
        frame_lists, _ = client.predict_frames(
            png_frames=png_frames,
            model_name=model_name,
            general_threshold=general_threshold,
            character_threshold=character_threshold,
            hide_rating_tags=False,
            character_tags_first=character_tags_first,
            inference_config=inference_config,
        )
        return frame_lists

    out: List[List[Dict[str, Any]]] = []
    for png_bytes in png_frames:
        raw = client.predict_frame(png_bytes)
        try:
            parsed_items, has_scores, _ = parse_external_response(raw)
        except ValueError as e:
            raise ExternalTaggerResponseError(str(e)) from e
        resolved = resolve_missing_categories(parsed_items, db)
        filtered = filter_frame_tags(resolved, has_scores, general_threshold, character_threshold)
        out.append(filtered)
    return out
