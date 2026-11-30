## AI Tagger

> [!NOTE]
> Last updated: `November 30, 2026`

**Base path:** `/api/ai-tagger`

Uses tagger models to suggest tags for images, animations, and videos (with optional multi-frame sampling). Supports both local ONNX execution and offloading inference over HTTP to an external AI tagger server (see [External AI Tagger](/docs/External%20AI%20Tagger.md)). The `GET /api/ai-tagger/status` endpoint is public; all others require `require_admin_mode`.

### Available models

| Model | Approx. size | Speed Rank (CPU) | Accuracy Rank | Optimal Batch Size (CPU) |
|---|---|---|---|---|
| `pixai-tagger-v1.0` | ~1980 MB | 6 (Slowest) | 1 (Most accurate) | 1 |
| `wd-eva02-large-tagger-v3` (default) | ~850 MB | 4 | 2 | 2 |
| `wd-vit-large-tagger-v3` | ~1200 MB | 5 | 3 | 5 |
| `wd-swinv2-tagger-v3` | ~450 MB | 3 | 4 | 15 |
| `wd-convnext-tagger-v3` | ~350 MB | 2 | 5 | 1 |
| `wd-vit-tagger-v3` | ~350 MB | 1 (Fastest) | 6 (Least accurate) | 10 |

Custom models uploaded via `POST /api/ai-tagger/custom-models` receive IDs prefixed with `custom:` and appear alongside built-in models.

---

### Get tagger status

No auth required.

```
GET /api/ai-tagger/status
```

**Response:**

```json
{
  "available": true,
  "loaded": false,
  "current_model": null,
  "available_models": ["wd-eva02-large-tagger-v3", "..."],
  "external_enabled": false,
  "external_provider": "blombooru_tagger"
}
```

`available: false` means local dependencies are not installed and external processing is disabled.

---

### Get available models

Requires `require_admin_mode`. Returns built-in models sorted by `accuracy_rank` ascending, followed by custom models.

```
GET /api/ai-tagger/models
```

**Response:**

```json
[
  {
    "id": "pixai-tagger-v1.0",
    "name": "pixai-tagger-v1.0",
    "display_name": "pixai-tagger-v1.0",
    "is_custom": false,
    "repo_id": "noaione/pixai-tagger-v1.0-onnx",
    "is_downloaded": true,
    "is_loaded": false,
    "is_downloading": false,
    "download_size_mb": 1980,
    "fixed_batch_one": true,
    "speed_rank": 6,
    "accuracy_rank": 1,
    "default_config": { /* ModelInferenceConfig */ },
    "effective_config": { /* ModelInferenceConfig */ },
    "model_info": null
  }
]
```

---

### Get tagger settings

```
GET /api/ai-tagger/settings
```

**Response:** Current saved settings (`general_threshold`, `character_threshold`, `model_name`, `blacklisted_tags`, `blacklisted_categories`, `model_settings`, `multi_frame_enabled`, `multi_frame_max_frames`, `multi_frame_consistency`, `external`), `available_models`, `models`, `external_models`, `external_offline`, and `external_error`. `external.api_key` is masked as `"***"` when set alongside `external.has_api_key`.

---

### Save tagger settings

```
PUT /api/ai-tagger/settings
Content-Type: application/json

{
  "general_threshold": 0.35,
  "character_threshold": 0.85,
  "model_name": "wd-eva02-large-tagger-v3",
  "blacklisted_tags": ["rating:general", "rating:sensitive"],
  "blacklisted_categories": ["meta"],
  "inference_config": {
    "batch_size": 2,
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
  "multi_frame_enabled": true,
  "multi_frame_max_frames": 12,
  "multi_frame_consistency": 30,
  "external": {
    "enabled": false,
    "provider": "blombooru_tagger",
    "url": "http://192.168.1.50:8080",
    "api_key": "***",
    "auth_header": "Authorization",
    "auth_prefix": "Bearer",
    "request_format": "multipart",
    "image_field": "file",
    "base64_data_uri": false,
    "model_name": "wd-eva02-large-tagger-v3",
    "timeout_seconds": 60,
    "fallback_to_local": false
  }
}
```

Also accepts `POST /api/ai-tagger/settings`. All fields are optional and clamped to safe bounds. Passing `"***"` for `external.api_key` preserves the stored key. Local `model_name` and `external.model_name` are stored independently, and settings can be saved while the external server is offline.

---

### Test external tagger connection

Requires `require_admin_mode`. Probes a live (unsaved) or saved external AI tagger configuration. Passing `"***"` for `api_key` reuses the stored key.

```
POST /api/ai-tagger/external/test-connection
Content-Type: application/json

{
  "provider": "blombooru_tagger",
  "url": "http://192.168.1.50:8080",
  "api_key": "***",
  "timeout_seconds": 60
}
```

**Response:**

```json
{
  "success": true,
  "provider": "blombooru_tagger",
  "latency_ms": 14.2,
  "worker_info": {
    "status": "ok",
    "version": "1.0.0",
    "provider": "CUDAExecutionProvider",
    "loaded_model": "wd-eva02-large-tagger-v3"
  },
  "remote_models": [ /* ModelDescriptor[] */ ],
  "detected_format": "blombooru_v1",
  "message_key": "common.connection_successful"
}
```

On failure, returns `{ "success": false, "provider": "...", "message_key": "admin.ai_tagger.error_external_unreachable", "error": "..." }`.

---

### Upload custom ONNX model

Requires `require_admin_mode`. Uploads and validates a custom ONNX model (`.onnx`), a label file (`.csv`, `.json`, or `.txt`), and optional `config.json` or external weight files (`.data`, `.onnx_data`, `.pb`, `.bin`, `.weights`).

```
POST /api/ai-tagger/custom-models
Content-Type: multipart/form-data
```

| Field | Type | Required | Description |
|---|---|---|---|
| `files` | file[] | Yes | Model, label, and optional config or weight files |
| `name` | string | No | Display name (defaults to the `.onnx` filename stem) |

**Response:** `{ "success": true, "model": ModelDescriptor, "warnings": string[] }` (`201 Created`)

---

### Test model

Requires `require_admin_mode`. Runs diagnostic inference against `no-thumbnail.png` using live, unsaved, clamped settings without modifying persisted config.

```
POST /api/ai-tagger/test
Content-Type: application/json

{
  "model_name": "wd-eva02-large-tagger-v3",
  "general_threshold": 0.35,
  "character_threshold": 0.85,
  "hide_rating_tags": true,
  "character_tags_first": true,
  "blacklisted_tags": [],
  "blacklisted_categories": [],
  "inference_config": { /* optional ModelInferenceConfig overrides */ },
  "external": { /* optional live ExternalSettingsPayload overrides */ }
}
```

**Response:** Returns `success`, `model_used`, `display_name`, `is_custom`, `inference_time_ms`, `provider`, `resolved_activation`, `model_info`, `effective_settings`, `raw_matched_count`, `tags`, `top_raw_tags`, and `warnings` (plus `is_external`, `external_provider`, and `detected_format` when testing an external provider).

---

### Get model download / load status

```
GET /api/ai-tagger/model-status/{model_name}
```

**Response:** `ModelStatusResponse`

```json
{
  "model_name": "wd-eva02-large-tagger-v3",
  "display_name": "wd-eva02-large-tagger-v3",
  "is_custom": false,
  "is_downloaded": true,
  "is_loaded": false,
  "is_downloading": false,
  "download_size_mb": 850,
  "optimal_batch_size": 2,
  "fixed_batch_one": false,
  "default_config": { /* ModelInferenceConfig */ },
  "effective_config": { /* ModelInferenceConfig */ }
}
```

---

### Download a model

Requires `require_admin_mode`. Initiates download and loading of the specified built-in model from HuggingFace Hub with real-time SSE progress streaming.

```
POST /api/ai-tagger/download/{model_name}
```

**Response:** `text/event-stream`. Each `data:` line is a JSON object.

The stream emits `progress` events during download and terminates with a `complete`, `cancelled`, or `error` event:

```json
{
  "type": "progress",
  "filename": "model.onnx",
  "file_index": 0,
  "file_downloaded_bytes": 10485760,
  "file_total_bytes": 850000000,
  "downloaded_bytes": 10485760,
  "total_bytes": 850000000,
  "percent": 1.2,
  "speed_bps": 5242880.0,
  "elapsed_seconds": 2.0
}
```

- `percent` can be `null` if total file size cannot be determined.

Terminal stream events:

```json
{
  "type": "complete",
  "model": "wd-eva02-large-tagger-v3",
  "optimal_batch_size": 2,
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

Requires `require_admin_mode`. Cancels an active download for a specific model.

```
POST /api/ai-tagger/download/{model_name}/cancel
```

**Response:** `{ "success": true }`

---

### Cancel all active downloads

Requires `require_admin_mode`. Cancels all in-progress model downloads.

```
POST /api/ai-tagger/cancel-download
```

**Response:** `{ "success": true }`

---

### Delete downloaded or custom model

Requires `require_admin_mode`. Deletes a downloaded built-in model from local cache (or uninstalls a custom model and its files) and unloads it from memory if currently loaded.

```
DELETE /api/ai-tagger/model/{model_name}
```

**Response:** `{ "success": true, "model_name": "wd-eva02-large-tagger-v3", "is_custom": false, "active_model": "wd-eva02-large-tagger-v3" }`

Returns `400` if the model name is unknown, `404` if not downloaded/found, `409` if currently downloading or used by an active background job (`admin.ai_tagger.error_model_in_use_by_job`), or `503` if tagger dependencies are not installed.

---

### Pre-load a model

```
POST /api/ai-tagger/load?model_name=wd-eva02-large-tagger-v3
```

Loads the model into memory without running inference. Useful for warming up before a bulk tagging session.

---

### Predict tags for a single media item

```
POST /api/ai-tagger/predict/{media_id}
Content-Type: application/json

{
  "general_threshold": 0.35,
  "character_threshold": 0.85,
  "hide_rating_tags": true,
  "character_tags_first": true,
  "model_name": "wd-eva02-large-tagger-v3"
}
```

All body fields are optional (defaults shown above).

**Response:** `PredictTagsResponse`

```json
{
  "media_id": 1,
  "tags": [
    { "name": "fox", "category": "general", "confidence": 0.92, "rating": "none" }
  ],
  "model_used": "wd-eva02-large-tagger-v3"
}
```

Tags in the saved blacklist are automatically filtered out of the results.

---

### Predict tags for multiple media items (batch)

```
POST /api/ai-tagger/predict-batch
Content-Type: application/json

{
  "media_ids": [1, 2, 3],
  "general_threshold": 0.35,
  "character_threshold": 0.85,
  "hide_rating_tags": true,
  "character_tags_first": true,
  "model_name": "wd-eva02-large-tagger-v3"
}
```

Maximum batch size: 200 items.

**Response:** `BatchPredictResponse`

```json
{
  "results": [ /* PredictTagsResponse[] */ ],
  "failed_ids": [99],
  "model_used": "wd-eva02-large-tagger-v3",
  "processing_time_ms": 1234.5
}
```

---

### Predict tags (streaming, Server-Sent Events)

Streams results one by one as they complete, without waiting for the whole batch. Emits a `session` event first whose `stream_id` can be promoted to a persistent background job via `POST /api/ai-tagger/jobs/promote/{stream_id}`.

```
POST /api/ai-tagger/predict-stream
Content-Type: application/json

{ "media_ids": [1, 2, 3], ... }
```

**Response:** `text/event-stream`. Each `data:` line is a JSON object:

```json
{ "type": "session", "stream_id": "a1b2c3d4e5f6..." }
{ "type": "frame_progress", "media_id": 2, "frames_done": 4, "frames_total": 12 }
{ "type": "result", "media_id": 1, "tags": [...], "progress": 1, "total": 3 }
{ "type": "error",  "media_id": 99, "error": "File not found" }
{ "type": "complete", "total": 2 }
```

---

### List background tagging jobs

Requires `require_admin_mode`. Background jobs run sequentially on a FIFO worker and persist under `data/ai_tagger_jobs/{job_id}/` (including per-video frame checkpoints so interrupted jobs resume cleanly after a server restart).

```
GET /api/ai-tagger/jobs
```

**Response:**

```json
{
  "jobs": [
    {
      "id": "a1b2c3d4e5f6...",
      "status": "running",
      "created_at": "2026-11-29T12:00:00+00:00",
      "started_at": "2026-11-29T12:00:01+00:00",
      "finished_at": null,
      "updated_at": "2026-11-29T12:00:05+00:00",
      "banner_dismissed": false,
      "settings_snapshot": {
        "model_name": "wd-eva02-large-tagger-v3",
        "model_display_name": "wd-eva02-large-tagger-v3",
        "general_threshold": 0.35,
        "character_threshold": 0.85,
        "hide_rating_tags": true,
        "character_tags_first": true,
        "blacklisted_tags": [],
        "blacklisted_categories": [],
        "inference_config": { /* ModelInferenceConfig */ },
        "multi_frame": {
          "enabled": true,
          "max_frames": 12,
          "consistency_percent": 30,
          "dedup_max_distance": 31
        }
      },
      "total": 120,
      "processed": 45,
      "tagged": 38,
      "skipped": 6,
      "failed": 1,
      "has_predictions": true,
      "current_media_id": 46,
      "current_filename": "clip.mp4",
      "frames_done": 4,
      "frames_total": 12,
      "error": null
    }
  ],
  "active_count": 1,
  "banner_jobs": [ /* completed or failed jobs with banner_dismissed: false */ ]
}
```

Possible `status` values: `queued`, `running`, `completed`, `cancelled`, `interrupted`, `failed`.

---

### Create background tagging job

Requires `require_admin_mode`. Creates and enqueues a new background job directly.

```
POST /api/ai-tagger/jobs
Content-Type: application/json

{
  "media_ids": [1, 2, 3],
  "general_threshold": 0.35,
  "character_threshold": 0.85,
  "hide_rating_tags": true,
  "character_tags_first": true,
  "model_name": "wd-eva02-large-tagger-v3",
  "completed_results": []
}
```

`completed_results` is optional and accepts already-predicted items when handing off from client-side batch fallback.

**Response:** `{ "success": true, "job": JobSummary }` (`201 Created`)

---

### Promote stream to background job

Requires `require_admin_mode`. Promotes an active `POST /api/ai-tagger/predict-stream` session into a persisted background job, preserving completed items and in-flight multi-frame checkpoints.

```
POST /api/ai-tagger/jobs/promote/{stream_id}
```

**Response:** `{ "success": true, "job": JobSummary }` (`201 Created`)

Returns `404` if the stream session does not exist or has already ended.

---

### Get background tagging job status

Requires `require_admin_mode`. Returns the `JobSummary` for a single background job.

```
GET /api/ai-tagger/jobs/{job_id}
```

**Response:** `JobSummary`

Returns `404` if the job is not found.

---

### Get background tagging job results

Requires `require_admin_mode`. Returns predicted tag names for reviewing in the bulk AI tagger modal.

```
GET /api/ai-tagger/jobs/{job_id}/results
```

**Response:**

```json
{
  "job": { /* JobSummary */ },
  "results": [
    { "media_id": 1, "tags": ["1girl", "blue_eyes"] }
  ],
  "failed_ids": [99]
}
```

Returns `404` if the job is not found.

---

### Cancel background tagging job

Requires `require_admin_mode`. Stops a `queued` or `running` job and marks it `cancelled`, preserving partial results and checkpoints so it can be reviewed, resumed, or deleted.

```
POST /api/ai-tagger/jobs/{job_id}/cancel
```

**Response:** `{ "success": true, "job": JobSummary }`

---

### Resume background tagging job

Requires `require_admin_mode`. Re-enqueues an `interrupted`, `cancelled`, or `failed` job from its remaining unprocessed items and any saved video frame checkpoints.

```
POST /api/ai-tagger/jobs/{job_id}/resume
```

**Response:** `{ "success": true, "job": JobSummary }`

Returns `400` if the job is not in a resumable status or its model is unavailable/not downloaded.

---

### Dismiss background job banner

Requires `require_admin_mode`. Marks `banner_dismissed: true` on a job without deleting it or its results.

```
POST /api/ai-tagger/jobs/{job_id}/dismiss-banner
```

**Response:** `{ "success": true, "job": JobSummary }`

---

### Delete background tagging job

Requires `require_admin_mode`. Deletes a non-active job and removes its directory from disk. Called automatically after applying tags from the review modal.

```
DELETE /api/ai-tagger/jobs/{job_id}
```

**Response:** `{ "success": true, "job_id": "a1b2c3d4e5f6..." }`

Returns `409` if the job is currently `queued` or `running`.
