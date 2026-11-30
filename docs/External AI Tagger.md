# External AI Tagger

> [!NOTE]
> Last updated: `November 30, 2026`

Blombooru can offload AI tag inference over HTTP to another machine (such as a desktop PC with a GPU) instead of running ONNX models locally on a low-spec server like a Raspberry Pi or small VPS.

---

## Overview, Setup, and Behavior

### Setup & Workflow

External AI processing is configured under **Admin Panel > Content > AI Tag Predictor > External AI Processing**.

When enabled, Blombooru splits the tagging pipeline between your Blombooru host and the remote tagger server:

- **Local Frame Sampling:** For still images, animations, and videos, Blombooru samples frames locally using your configured multi-frame settings, flattens transparency onto a white RGB canvas, caps the longest side to `max(768, input_size)`, and encodes each frame as lossless PNG before sending it.
- **Remote Inference:** The external server runs tag prediction on the uploaded frames and returns predicted tags.
- **Local Post-Processing:** Tag alias resolution, implication expansion, category lookup, blacklisted tags, blacklisted categories, and multi-frame consistency aggregation always run locally against Blombooru's database.
- **Separate Model Settings:** External model selection (`wd_tagger.external.model_name`) and per-model overrides (`wd_tagger.external.model_settings`) are stored independently from your local model (`wd_tagger.model_name`). Toggling External AI Processing on or off, or using local fallback, never overwrites your local model choice.

### Offline Handling, Fallback, and Automatic Recovery

- **Interactive Requests:** When the external server is unreachable or times out and local fallback is disabled, interactive prediction endpoints return HTTP `502` or `504`.
- **Background Jobs:** Background tagging jobs retry transient connection or timeout failures 3 times (`1s`, `3s`, `5s`). If the remote server is still unreachable and fallback is disabled, the job saves any in-flight video frame checkpoints and transitions to `interrupted` so you can click **Resume** once the remote machine is back online.
- **Local Fallback & Recovery:** When **Fall back to local processing if external server is unreachable** is enabled and a running background job, foreground stream, or batch falls back to the local model, Blombooru probes the external server every 30 seconds (using `GET /v1/health` for Blombooru Tagger API, or a fast TCP check for third-party providers) and automatically switches back to external processing at the next media-item boundary once the remote server is reachable again.

> [!NOTE]
> **Fall back to local processing if external server is unreachable** is disabled by default to protect low-spec servers from accidental local CPU inference. Local fallback is only used when a valid local model is already downloaded on the Blombooru host.

### Network & Security

- Both `http://` and `https://` URLs are supported, including LAN (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), loopback (`localhost`, `127.0.0.0/8`, `::1`), and Tailscale/CGNAT (`100.64.0.0/10`).
- Non-HTTP(S) schemes, cloud metadata link-local addresses (`169.254.169.254`, `metadata.google.internal`), and automatic HTTP redirects are blocked.
- API keys are masked as `"***"` in settings API responses and are never written into background job metadata files on disk.

---

## Supported Providers

### 1. Blombooru Tagger API (`blombooru_tagger`)

Connects to the standalone **Blombooru External AI Tagger** companion server implementing the v1 specification below.

- **Endpoint URL:** Base URL of the tagger server (for example, `http://192.168.1.50:8080`).
- **Admin Panel Integration:** Proxies remote model listing, model status, streaming HuggingFace model downloads (SSE), download cancellation, model deletion, and custom ONNX model uploads directly through Blombooru's Admin Panel.
- **Batched Multi-Frame Inference:** Sends multi-frame chunks to `POST /v1/predict-frames` for higher GPU throughput on videos and animations.

> [!NOTE]
> Inference thresholds and `inference_config` overrides are passed statelessly on every request. This allows you to edit and save Blombooru's external settings even while the remote machine is powered off, and lets multiple Blombooru instances share a single tagger server safely.

---

### 2. Danbooru Autotagger (`danbooru_autotagger`)

Connects to a `danbooru/autotagger` instance.

- **Endpoint URL:** Base URL (for example, `http://192.168.1.50:5000`, which automatically calls `/evaluate`) or a custom full endpoint path.
- **Request Format:** Sends `multipart/form-data` with `file` (PNG image) and `format=json`.
- **Response Handling:** Unwraps the `[{"filename": "...", "tags": {"1girl": 0.98, ...}}]` payload, resolves missing tag categories locally, and applies Blombooru's `general_threshold` and `character_threshold`.

---

### 3. Generic / Custom HTTP (`generic`)

Connects to any custom HTTP tagging endpoint or wrapper script.

#### Request Options

| Setting | Default | Description |
|---|---|---|
| **Endpoint URL** | *(required)* | Full prediction URL (for example, `http://192.168.1.50:9000/tag`) |
| **Request Format** | `multipart` | `multipart` sends `multipart/form-data` under `Image Field Name`; `json_base64` sends `application/json` `{ "<image_field>": "<base64>" }` |
| **Image Field Name** | `file` | Multipart form field or JSON key holding the image |
| **Include `data:image/png;base64,` prefix** | `false` | When using `json_base64`, prepends the data URI prefix |
| **API Key / Password** | *(empty)* | Optional credential; omitted from headers when empty |
| **Auth Header** | `Authorization` | Header name used when an API key is configured |
| **Auth Prefix** | `Bearer` | Prefix placed before the API key (leave empty to send the raw value) |
| **Request Timeout (seconds)** | `60` | Per-request timeout (5 to 600 seconds) |

#### Supported Response Formats

Blombooru auto-detects and parses all of the following JSON and plain-text response shapes. Common top-level wrappers (`tags`, `results`, `predictions`, `data`, `output`, or single-element file arrays such as `[{"filename": "...", "tags": ...}]`) are unwrapped automatically.

#### Example 1: Flat Score Dictionary (`score_map`)

Scores are filtered locally using Blombooru's thresholds:

```json
{
  "1girl": 0.96,
  "hatsune_miku": 0.91,
  "rating:general": 0.88
}
```

#### Example 2: Categorized Score Dictionary (`categorized_scores`)

Tags grouped by category with confidence scores filtered locally:

```json
{
  "general": {
    "1girl": 0.96,
    "blue_eyes": 0.82
  },
  "character": {
    "hatsune_miku": 0.91
  },
  "rating": {
    "general": 0.88
  }
}
```

#### Example 3: Tag Object Array (`object_list`)

Accepts key aliases `name`/`tag`/`label`/`text`, `category`/`cat`/`type`, and `confidence`/`score`/`prob`/`probability`/`weight`:

```json
[
  { "name": "1girl", "category": "general", "confidence": 0.96 },
  { "tag": "hatsune_miku", "cat": "character", "score": 0.91 }
]
```

#### Example 4: Categorized Tag Lists (`categorized_lists`)

Scoreless tag arrays grouped by category:

```json
{
  "general": ["1girl", "blue_eyes"],
  "character": ["hatsune_miku"]
}
```

#### Example 5: Plain Tag List (`tag_list`)

Scoreless flat array of tag names:

```json
["1girl", "blue_eyes", "hatsune_miku"]
```

#### Example 6: Delimited String (`delimited_string`)

Scoreless comma-, semicolon-, or newline-delimited string (as a JSON string or `text/plain` response body):

```text
1girl, blue_eyes, hatsune_miku
```

> [!NOTE]
> When a third-party response omits tag categories, Blombooru resolves aliases and looks up categories in its local `Tag` and `SharedTag` tables **before** applying `general_threshold` vs `character_threshold` and **before** multi-frame consistency aggregation (unknown tags default to `general`). When confidence scores are omitted, tags are treated as passing (`confidence = 1.0`), `character` tags appearing in at least 1 frame are kept, and non-character categories require the configured **Minimum Frame Consistency (%)**. Rating tags (category `rating` or `rating:*` prefix) are aggregated by picking the most explicit rating above `0.5`, then stripped when `hide_rating_tags` is enabled.

---

## Blombooru External AI Tagger v1 API Specification

**Base path:** `/v1`

This section defines the HTTP contract used by Blombooru's `blombooru_tagger` client and implemented by the standalone companion tagger server. For Blombooru's own internal proxy endpoints, see [AI Tagger](/docs/Internal%20API/API/AI%20Tagger.md).

> [!NOTE]
> **Authentication & Errors:** When an API key is configured on the tagger server, all `/v1/*` endpoints (including `GET /v1/health`) must require `Authorization: Bearer <token>` (optionally also `X-API-Key: <token>`) and return `401` on missing or invalid credentials. Errors use FastAPI's JSON format `{ "detail": "..." }` with standard HTTP status codes (`400`, `401`, `404`, `409`, `500`).

### Health check

```
GET /v1/health
```

**Response:**

```json
{
  "status": "ok",
  "version": "1.0.0",
  "provider": "CUDAExecutionProvider",
  "available_providers": ["CUDAExecutionProvider", "CPUExecutionProvider"],
  "device": "auto",
  "loaded": true,
  "loaded_model": "wd-eva02-large-tagger-v3"
}
```

---

### List models

Returns all built-in models sorted by `accuracy_rank` ascending, followed by custom models (`custom:<slug>`). Clients also accept `{ "models": [...] }`.

```
GET /v1/models
```

**Response:** `ModelDescriptor[]`

```json
[
  {
    "id": "wd-eva02-large-tagger-v3",
    "name": "wd-eva02-large-tagger-v3",
    "display_name": "wd-eva02-large-tagger-v3",
    "is_custom": false,
    "repo_id": "SmilingWolf/wd-eva02-large-tagger-v3",
    "is_downloaded": true,
    "is_loaded": true,
    "is_downloading": false,
    "download_size_mb": 850,
    "fixed_batch_one": false,
    "speed_rank": 4,
    "accuracy_rank": 2,
    "default_config": {
      "batch_size": 8,
      "temperature": 1.0,
      "input_size": 448,
      "input_layout": "nhwc",
      "color_space": "bgr",
      "resize_mode": "pad_white",
      "interpolation": "bicubic",
      "normalization": "none_255",
      "norm_mean": [0.5, 0.5, 0.5],
      "norm_std": [0.5, 0.5, 0.5],
      "output_activation": "none",
      "output_index": 0
    },
    "effective_config": {
      "batch_size": 8,
      "temperature": 1.0,
      "input_size": 448,
      "input_layout": "nhwc",
      "color_space": "bgr",
      "resize_mode": "pad_white",
      "interpolation": "bicubic",
      "normalization": "none_255",
      "norm_mean": [0.5, 0.5, 0.5],
      "norm_std": [0.5, 0.5, 0.5],
      "output_activation": "none",
      "output_index": 0
    },
    "model_info": null
  }
]
```

---

### Get model download / load status

```
GET /v1/model-status/{model_name}
```

**Response:**

```json
{
  "model_name": "wd-eva02-large-tagger-v3",
  "display_name": "wd-eva02-large-tagger-v3",
  "is_custom": false,
  "is_downloaded": true,
  "is_loaded": true,
  "is_downloading": false,
  "download_size_mb": 850,
  "optimal_batch_size": 8,
  "fixed_batch_one": false,
  "default_config": { /* ModelInferenceConfig */ },
  "effective_config": { /* ModelInferenceConfig */ }
}
```

Returns `400` if `model_name` is unknown.

---

### Download a model

Downloads and loads a built-in model from HuggingFace Hub with Server-Sent Events progress streaming.

```
POST /v1/download/{model_name}
```

**Response:** `text/event-stream`. Each `data:` line is a JSON object matching Blombooru's internal download stream format:

```json
{
  "type": "progress",
  "filename": "model.onnx",
  "file_index": 1,
  "file_downloaded_bytes": 10485760,
  "file_total_bytes": 850000000,
  "downloaded_bytes": 10485760,
  "total_bytes": 850000000,
  "percent": 1.2,
  "speed_bps": 5242880.0,
  "elapsed_seconds": 2.0
}
```

Terminal stream events:

```json
{
  "type": "complete",
  "model": "wd-eva02-large-tagger-v3",
  "optimal_batch_size": 8,
  "message": "Model wd-eva02-large-tagger-v3 downloaded and loaded successfully"
}
```
```json
{ "type": "cancelled" }
```
```json
{ "type": "error", "error": "Connection error" }
```

---

### Cancel model download

```
POST /v1/download/{model_name}/cancel
```

**Response:** `{ "success": true }`

---

### Cancel all active downloads

```
POST /v1/cancel-download
```

**Response:** `{ "success": true }`

---

### Delete downloaded or custom model

Deletes a cached built-in model or uninstalls a custom model and unloads it from memory if currently loaded.

```
DELETE /v1/model/{model_name}
```

**Response:**

```json
{
  "success": true,
  "model_name": "wd-eva02-large-tagger-v3",
  "is_custom": false
}
```

Returns `400` if the model name is unknown, `404` if not downloaded, or `409` if currently downloading.

---

### Upload custom ONNX model

Uploads and validates a custom `.onnx` model, a label file (`.csv`, `.json`, or `.txt`), and optional `config.json` or external weight files (`.data`, `.onnx_data`, `.pb`, `.bin`, `.weights`).

```
POST /v1/custom-models
Content-Type: multipart/form-data
```

| Field | Type | Required | Description |
|---|---|---|---|
| `files` | file[] | Yes | Model, label, and optional config or weight files |
| `name` | string | No | Display name (defaults to config metadata or `.onnx` filename stem) |

**Response:** `{ "success": true, "model": ModelDescriptor, "warnings": string[] }` (`201 Created`)

---

### Pre-load a model

Loads the specified model into RAM/VRAM without running inference.

```
POST /v1/load?model_name=wd-eva02-large-tagger-v3
```

**Response:**

```json
{
  "success": true,
  "model": "wd-eva02-large-tagger-v3",
  "optimal_batch_size": 8,
  "provider": "CUDAExecutionProvider",
  "message": "Model wd-eva02-large-tagger-v3 loaded successfully"
}
```

---

### Predict frames (batched)

Runs stateless batched inference over one or more lossless RGB PNG frames.

```
POST /v1/predict-frames
Content-Type: multipart/form-data
```

| Field | Type | Required | Description |
|---|---|---|---|
| `frames` | file[] | Yes | One or more PNG image files in frame order |
| `payload` | string (JSON) | Yes | Per-request inference parameters |

`payload` JSON:

```json
{
  "model_name": "wd-eva02-large-tagger-v3",
  "general_threshold": 0.35,
  "character_threshold": 0.85,
  "hide_rating_tags": false,
  "character_tags_first": true,
  "inference_config": { /* optional ModelInferenceConfig overrides */ }
}
```

**Response:** Must return one entry in `frames` per uploaded frame in the same input order.

```json
{
  "model_used": "wd-eva02-large-tagger-v3",
  "provider": "CUDAExecutionProvider",
  "inference_time_ms": 48.2,
  "frames": [
    {
      "tags": [
        { "name": "1girl", "category": "general", "confidence": 0.96 },
        { "name": "hatsune_miku", "category": "character", "confidence": 0.91 }
      ]
    }
  ]
}
```

---

### Test model

Runs diagnostic inference on a single PNG image (`no-thumbnail.png`) using live per-request parameters without mutating server-side config.

```
POST /v1/test
Content-Type: multipart/form-data
```

| Field | Type | Required | Description |
|---|---|---|---|
| `file` | file | Yes | PNG image file |
| `payload` | string (JSON) | Yes | Same JSON schema as `POST /v1/predict-frames` |

**Response:**

```json
{
  "success": true,
  "model_used": "wd-eva02-large-tagger-v3",
  "display_name": "wd-eva02-large-tagger-v3",
  "is_custom": false,
  "inference_time_ms": 31.4,
  "provider": "CUDAExecutionProvider",
  "resolved_activation": "none",
  "model_info": { /* ONNX tensor metadata */ },
  "effective_settings": {
    "general_threshold": 0.35,
    "character_threshold": 0.85,
    "hide_rating_tags": true,
    "character_tags_first": true,
    "inference_config": { /* clamped ModelInferenceConfig used */ }
  },
  "tags": [
    { "name": "1girl", "category": "general", "confidence": 0.95 }
  ],
  "top_raw_tags": [
    { "name": "1girl", "category": "general", "confidence": 0.95 }
  ],
  "warnings": []
}
```
