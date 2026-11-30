import asyncio
import base64
from concurrent.futures import Future
from io import BytesIO
import json
import time
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
import numpy as np
from PIL import Image
import requests

from backend.app.auth import require_admin_mode
from backend.app.config import settings
from backend.app.enums import FileTypeEnum, RatingEnum
from backend.app.models import Media, Tag, TagAlias, User
from backend.app.routes.admin.settings import get_settings as admin_get_settings
from backend.app.routes.ai_tagger import (
    BatchPredictRequest,
    ExternalSettingsPayload,
    PredictTagsRequest,
    TestModelRequest,
    WDTaggerSettingsRequest,
    get_settings as ai_get_settings,
    predict_tags,
    predict_tags_batch,
    predict_tags_stream,
    router as ai_tagger_router,
    test_external_tagger_connection,
    test_model,
    update_settings as ai_update_settings,
)
from backend.app.routes.ai_tagger_jobs import (
    CreateBackgroundJobRequest,
    create_background_job,
    resume_background_job,
)
from backend.app.services.wd_tagger import (
    AITaggerJobManager,
    BlombooruTaggerClient,
    DanbooruAutotaggerClient,
    ExternalTaggerConfigError,
    ExternalTaggerResponseError,
    ExternalTaggerUnreachableError,
    GenericHTTPClient,
    ModelInferenceConfig,
    PROVIDER_BLOMBOORU_TAGGER,
    PROVIDER_DANBOORU_AUTOTAGGER,
    PROVIDER_GENERIC,
    WDTagger,
    aggregate_external_frame_tags,
    encode_pil_frame_png,
    filter_frame_tags,
    parse_external_response,
    probe_external_server,
    resolve_missing_categories,
    validate_external_url,
)
from tests.test_base import AsyncBackupTestBase, make_dummy_jpeg

class _MockHTTPResponse:
    def __init__(self, status_code=200, json_data=None, text="", content_type="application/json"):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
        self.content = self.text.encode("utf-8")
        self.headers = {"content-type": content_type}

    def json(self):
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)

    def close(self):
        pass

class TestExternalParserAndCategories(AsyncBackupTestBase):
    def test_parse_all_supported_formats(self):
        # 1. Plain tag list
        items, has_scores, fmt = parse_external_response(["1girl", "blue eyes"])
        self.assertEqual(fmt, "tag_list")
        self.assertFalse(has_scores)
        self.assertEqual([i["name"] for i in items], ["1girl", "blue_eyes"])
        self.assertIsNone(items[0]["category"])

        # 2. Delimited string (comma and whitespace)
        items, has_scores, fmt = parse_external_response("1girl, blue eyes, rating:safe")
        self.assertEqual(fmt, "delimited_string")
        self.assertFalse(has_scores)
        self.assertEqual([i["name"] for i in items], ["1girl", "blue_eyes", "rating:safe"])
        self.assertEqual(items[2]["category"], "rating")

        items_ws, _, fmt_ws = parse_external_response("1girl solo")
        self.assertEqual(fmt_ws, "delimited_string")
        self.assertEqual([i["name"] for i in items_ws], ["1girl", "solo"])

        # 3. Object list with aliases
        items, has_scores, fmt = parse_external_response({
            "tags": [
                {"name": "1girl", "category": "general", "confidence": 0.95},
                {"tag": "hatsune_miku", "cat": 4, "score": 0.88},
                {"label": "vocaloid", "type": "copyright", "prob": 0.72},
            ]
        })
        self.assertEqual(fmt, "object_list")
        self.assertTrue(has_scores)
        self.assertEqual(
            [(i["name"], i["category"], i["confidence"]) for i in items],
            [("1girl", "general", 0.95), ("hatsune_miku", "character", 0.88), ("vocaloid", "copyright", 0.72)],
        )

        # 4. Flat score map (including tag named "data" so it is not unwrapped)
        items, has_scores, fmt = parse_external_response({"1girl": 0.92, "data": 0.4, "rating:sensitive": 0.8})
        self.assertEqual(fmt, "score_map")
        self.assertTrue(has_scores)
        by_name = {i["name"]: i for i in items}
        self.assertEqual(by_name["rating:sensitive"]["category"], "rating")
        self.assertIsNone(by_name["1girl"]["category"])
        self.assertAlmostEqual(by_name["data"]["confidence"], 0.4)

        # 5. Categorized lists
        items, has_scores, fmt = parse_external_response({
            "general": ["1girl", "smile"],
            "character": ["hatsune_miku"],
        })
        self.assertEqual(fmt, "categorized_lists")
        self.assertFalse(has_scores)
        self.assertEqual({(i["name"], i["category"]) for i in items}, {("1girl", "general"), ("smile", "general"), ("hatsune_miku", "character")})

        # 6. Categorized scores
        items, has_scores, fmt = parse_external_response({
            "general": {"1girl": 0.95},
            "character": {"hatsune_miku": 0.9},
        })
        self.assertEqual(fmt, "categorized_scores")
        self.assertTrue(has_scores)
        self.assertEqual(len(items), 2)

        # 7. Danbooru Autotagger file-result array wrapper
        items, has_scores, fmt = parse_external_response([
            {"filename": "frame.png", "tags": {"1girl": 0.96, "hatsune_miku": 0.50}}
        ])
        self.assertEqual(fmt, "score_map")
        self.assertTrue(has_scores)
        self.assertEqual({i["name"] for i in items}, {"1girl", "hatsune_miku"})

    def test_db_category_resolution_runs_before_thresholding(self):
        t_gen = Tag(name="1girl", category="general")
        t_char = Tag(name="hatsune_miku", category="character")
        self.db.add_all([t_gen, t_char])
        self.db.flush()
        self.db.add(TagAlias(alias_name="miku", target_tag_id=t_char.id))
        self.db.commit()

        raw_items, has_scores, _ = parse_external_response({
            "1girl": 0.50,
            "hatsune_miku": 0.50,
            "miku": 0.60,
            "brand_new_tag": 0.50,
        })
        resolved = resolve_missing_categories(raw_items, self.db)
        by_name = {i["name"]: i["category"] for i in resolved}
        self.assertEqual(by_name["1girl"], "general")
        self.assertEqual(by_name["hatsune_miku"], "character")
        self.assertEqual(by_name["miku"], "character")
        self.assertEqual(by_name["brand_new_tag"], "general")

        filtered = filter_frame_tags(resolved, has_scores, general_threshold=0.35, character_threshold=0.85)
        kept = {t["name"] for t in filtered}
        self.assertIn("1girl", kept)
        self.assertIn("brand_new_tag", kept)
        self.assertNotIn("hatsune_miku", kept)
        self.assertNotIn("miku", kept)

class TestExternalMultiFrameAggregation(unittest.TestCase):
    def test_consistency_character_and_rating_rules(self):
        frames = [
            [
                {"name": "1girl", "category": "general", "confidence": 0.9},
                {"name": "hatsune_miku", "category": "character", "confidence": 0.92},
                {"name": "one_off_bg", "category": "general", "confidence": 0.7},
                {"name": "rating:safe", "category": "rating", "confidence": 0.9},
            ],
            [
                {"name": "1girl", "category": "general", "confidence": 0.8},
                {"name": "rating:explicit", "category": "rating", "confidence": 0.7},
            ],
            [
                {"name": "1girl", "category": "general", "confidence": 0.7},
                {"name": "rating:sensitive", "category": "rating", "confidence": 0.8},
            ],
            [
                {"name": "1girl", "category": "general", "confidence": 0.6},
            ],
        ]
        # 4 frames, 50% consistency -> non-character needs 2 hits; character needs 1 hit
        out_with_rating = aggregate_external_frame_tags(
            frames,
            general_threshold=0.35,
            character_threshold=0.85,
            consistency=0.50,
            hide_rating_tags=False,
            character_tags_first=True,
        )
        names = [t["name"] for t in out_with_rating]
        self.assertIn("hatsune_miku", names)
        self.assertIn("1girl", names)
        self.assertNotIn("one_off_bg", names)
        self.assertIn("rating:explicit", names)
        self.assertNotIn("rating:safe", names)
        self.assertEqual(names[0], "hatsune_miku")

        out_hidden = aggregate_external_frame_tags(
            frames,
            general_threshold=0.35,
            character_threshold=0.85,
            consistency=0.50,
            hide_rating_tags=True,
            character_tags_first=True,
        )
        self.assertFalse(any(t["category"] == "rating" for t in out_hidden))

    def test_scoreless_multiframe_aggregation(self):
        frames = [
            [
                {"name": "hatsune_miku", "category": "character", "confidence": 1.0},
                {"name": "1girl", "category": "general", "confidence": 1.0},
                {"name": "noise", "category": "general", "confidence": 1.0},
            ],
            [
                {"name": "1girl", "category": "general", "confidence": 1.0},
            ],
            [
                {"name": "1girl", "category": "general", "confidence": 1.0},
            ],
        ]
        out = aggregate_external_frame_tags(frames, 0.35, 0.85, 0.50, True, True)
        kept = {t["name"] for t in out}
        self.assertEqual(kept, {"hatsune_miku", "1girl"})

class TestExternalClientAndSecurity(unittest.TestCase):
    def test_url_validation_policy(self):
        self.assertEqual(validate_external_url("http://192.168.1.50:8080/"), "http://192.168.1.50:8080")
        self.assertEqual(validate_external_url("http://localhost:5000"), "http://localhost:5000")
        self.assertEqual(validate_external_url("http://127.0.0.1:8080"), "http://127.0.0.1:8080")
        self.assertEqual(validate_external_url("http://100.100.10.5:8080"), "http://100.100.10.5:8080")
        self.assertEqual(validate_external_url("https://tagger.example.com/v1"), "https://tagger.example.com/v1")

        for bad in (
            "",
            "file:///etc/passwd",
            "ftp://192.168.1.50/model",
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://0.0.0.0:8080",
        ):
            with self.assertRaises(ExternalTaggerConfigError, msg=f"Should reject {bad}"):
                validate_external_url(bad)

    def test_encode_pil_frame_png_flattens_alpha_and_caps_size(self):
        rgba = Image.new("RGBA", (1200, 600), (255, 0, 0, 0))
        png_bytes = encode_pil_frame_png(rgba, max_side=768)
        with Image.open(BytesIO(png_bytes)) as out:
            self.assertEqual(out.format, "PNG")
            self.assertEqual(out.mode, "RGB")
            self.assertEqual(out.size, (768, 384))
            self.assertEqual(out.getpixel((0, 0)), (255, 255, 255))

    def test_redirect_blocked(self):
        client = GenericHTTPClient("http://192.168.1.50:9000/tag")
        with patch.object(requests.Session, "post", return_value=_MockHTTPResponse(status_code=302)) as mock_post:
            with self.assertRaises(ExternalTaggerResponseError):
                client.predict_frame(b"png")
            self.assertIs(mock_post.call_args.kwargs["allow_redirects"], False)

    def test_blombooru_danbooru_and_generic_clients(self):
        # BlombooruTaggerClient batched frames
        b_client = BlombooruTaggerClient("http://192.168.1.50:8080/v1", api_key="secret-token")
        self.assertEqual(b_client.base_url, "http://192.168.1.50:8080")
        resp = _MockHTTPResponse(
            json_data={"frames": [{"tags": [{"name": "1girl", "category": "general", "confidence": 0.9}]}]}
        )
        with patch.object(requests.Session, "request", return_value=resp) as mock_req:
            frames_out, _ = b_client.predict_frames([b"png1"], "wd-eva02-large-tagger-v3", 0.35, 0.85, False, True)
            self.assertEqual(frames_out[0][0]["name"], "1girl")
            self.assertEqual(mock_req.call_args.kwargs["headers"]["Authorization"], "Bearer secret-token")
            self.assertIs(mock_req.call_args.kwargs["allow_redirects"], False)

        # DanbooruAutotaggerClient
        d_client = DanbooruAutotaggerClient("http://192.168.1.50:5000")
        self.assertEqual(d_client.endpoint_url, "http://192.168.1.50:5000/evaluate")
        d_resp = _MockHTTPResponse(json_data=[{"filename": "frame.png", "tags": {"1girl": 0.95}}])
        with patch.object(requests.Session, "post", return_value=d_resp) as mock_post:
            raw = d_client.predict_frame(b"png1")
            self.assertEqual(raw[0]["tags"]["1girl"], 0.95)
            self.assertEqual(mock_post.call_args.kwargs["data"], {"format": "json"})

        # GenericHTTPClient json_base64 with custom header and data URI
        g_client = GenericHTTPClient(
            "http://192.168.1.50:9000/predict",
            api_key="mykey",
            auth_header="X-API-Key",
            auth_prefix="",
            request_format="json_base64",
            image_field="img_b64",
            base64_data_uri=True,
        )
        g_resp = _MockHTTPResponse(text="1girl, smile", content_type="text/plain")
        with patch.object(requests.Session, "post", return_value=g_resp) as mock_post:
            raw = g_client.predict_frame(b"abc")
            self.assertEqual(raw, "1girl, smile")
            self.assertEqual(mock_post.call_args.kwargs["headers"]["X-API-Key"], "mykey")
            expected_b64 = "data:image/png;base64," + base64.b64encode(b"abc").decode("ascii")
            self.assertEqual(mock_post.call_args.kwargs["json"], {"img_b64": expected_b64})

class TestExternalRoutesAndMasking(AsyncBackupTestBase):
    def setUp(self):
        super().setUp()
        self._orig_settings = json.loads(json.dumps(settings.settings))
        self._orig_file_settings = json.loads(json.dumps(settings.file_settings))
        self._orig_settings_file = settings.SETTINGS_FILE
        settings.SETTINGS_FILE = self.tmp_path / "settings.json"
        self.admin_user = User(username="admin", password_hash="x")
        self.db.add(self.admin_user)
        self.db.commit()

    def tearDown(self):
        settings.settings = self._orig_settings
        settings.file_settings = self._orig_file_settings
        settings.SETTINGS_FILE = self._orig_settings_file
        super().tearDown()

    def test_test_connection_route_requires_admin(self):
        matched = [r for r in ai_tagger_router.routes if getattr(r, "path", "") == "/api/ai-tagger/external/test-connection"]
        self.assertEqual(len(matched), 1)
        deps = [d.call for d in matched[0].dependant.dependencies]
        self.assertIn(require_admin_mode, deps)

    async def test_separate_model_persistence_secret_masking_and_offline_degradation(self):
        # Save local model first
        await ai_update_settings(
            WDTaggerSettingsRequest(model_name="wd-vit-tagger-v3"),
            current_user=self.admin_user,
        )
        # Enable external Blombooru Tagger with secret key and different model name while offline
        with patch.object(
            BlombooruTaggerClient,
            "list_models",
            side_effect=ExternalTaggerUnreachableError("offline"),
        ):
            save_res = await ai_update_settings(
                WDTaggerSettingsRequest(
                    external=ExternalSettingsPayload(
                        enabled=True,
                        provider=PROVIDER_BLOMBOORU_TAGGER,
                        url="http://192.168.1.50:8080",
                        api_key="super-secret-token",
                        model_name="remote-custom-model",
                    )
                ),
                current_user=self.admin_user,
            )
            self.assertTrue(save_res["success"])
            self.assertEqual(save_res["model_name"], "wd-vit-tagger-v3")
            self.assertEqual(save_res["external"]["model_name"], "remote-custom-model")
            self.assertEqual(save_res["external"]["api_key"], "***")
            self.assertTrue(save_res["external"]["has_api_key"])
            self.assertTrue(save_res["external_offline"])
            self.assertEqual(save_res["external_error"], "admin.ai_tagger.error_external_unreachable")

            # Admin settings endpoint also masks api_key
            admin_res = await admin_get_settings(current_user=self.admin_user)
            self.assertEqual(admin_res["wd_tagger"]["external"]["api_key"], "***")

            # Sending "***" preserves stored secret
            await ai_update_settings(
                WDTaggerSettingsRequest(
                    external=ExternalSettingsPayload(api_key="***", timeout_seconds=90)
                ),
                current_user=self.admin_user,
            )
            self.assertEqual(settings.WD_TAGGER_SETTINGS["external"]["api_key"], "super-secret-token")

            # GET /settings degrades gracefully while offline
            get_res = await ai_get_settings(current_user=self.admin_user)
            self.assertEqual(get_res["model_name"], "wd-vit-tagger-v3")
            self.assertEqual(get_res["external"]["api_key"], "***")
            self.assertTrue(get_res["external_offline"])

        # test-connection resolves "***" to stored secret
        captured = {}
        def fake_test(ext_cfg, img_bytes=None):
            captured["api_key"] = ext_cfg["api_key"]
            return {"success": True, "provider": PROVIDER_BLOMBOORU_TAGGER, "latency_ms": 5.0, "remote_models": [], "worker_info": {}, "message_key": "common.connection_successful"}

        with patch("backend.app.routes.ai_tagger.test_external_connection", side_effect=fake_test):
            tc_res = await test_external_tagger_connection(
                ExternalSettingsPayload(provider=PROVIDER_BLOMBOORU_TAGGER, url="http://192.168.1.50:8080", api_key="***"),
                current_user=self.admin_user,
            )
            self.assertTrue(tc_res["success"])
            self.assertEqual(captured["api_key"], "super-secret-token")

    async def test_third_party_test_model_returns_truthful_metadata(self):
        with patch.object(
            DanbooruAutotaggerClient,
            "predict_frame",
            return_value=[{"filename": "no-thumbnail.png", "tags": {"1girl": 0.92, "solo": 0.20}}],
        ):
            res = await test_model(
                TestModelRequest(
                    general_threshold=0.35,
                    character_threshold=0.85,
                    external=ExternalSettingsPayload(
                        enabled=True,
                        provider=PROVIDER_DANBOORU_AUTOTAGGER,
                        url="http://192.168.1.50:5000",
                    ),
                ),
                current_user=self.admin_user,
                db=self.db,
            )
        self.assertTrue(res["success"])
        self.assertTrue(res["is_external"])
        self.assertEqual(res["external_provider"], PROVIDER_DANBOORU_AUTOTAGGER)
        self.assertEqual(res["detected_format"], "score_map")
        self.assertIsNone(res["model_info"])
        self.assertNotIn("inference_config", res["effective_settings"])
        self.assertEqual([t.name for t in res["tags"]], ["1girl"])

    async def test_predict_unreachable_and_local_fallback(self):
        img_path = self.original_dir / "sample.jpg"
        img_path.write_bytes(make_dummy_jpeg())
        media = Media(
            filename="sample.jpg",
            path="sample.jpg",
            file_type=FileTypeEnum.image,
            file_size=img_path.stat().st_size,
            mime_type="image/jpeg",
            hash="h1",
            rating=RatingEnum.safe,
        )
        self.db.add(media)
        self.db.commit()

        # Configure local model first, then enable external processing
        await ai_update_settings(
            WDTaggerSettingsRequest(model_name="wd-vit-tagger-v3"),
            current_user=self.admin_user,
        )
        await ai_update_settings(
            WDTaggerSettingsRequest(
                external=ExternalSettingsPayload(
                    enabled=True,
                    provider=PROVIDER_GENERIC,
                    url="http://192.168.1.50:9000/tag",
                    fallback_to_local=False,
                ),
            ),
            current_user=self.admin_user,
        )

        # Fallback disabled -> HTTP 502 with translated i18n key
        with patch.object(GenericHTTPClient, "predict_frame", side_effect=ExternalTaggerUnreachableError("down")):
            with self.assertRaises(HTTPException) as ctx:
                await predict_tags(media.id, PredictTagsRequest(), current_user=self.admin_user, db=self.db)
            self.assertEqual(ctx.exception.status_code, 502)
            self.assertEqual(ctx.exception.detail, "admin.ai_tagger.error_external_unreachable")

        # Remote HTTP 404 with non-i18n English body -> mapped to i18n key rather than raw English
        with patch.object(requests.Session, "post", return_value=_MockHTTPResponse(status_code=404, text="Not Found", content_type="text/plain")):
            with self.assertRaises(HTTPException) as ctx404:
                await predict_tags(media.id, PredictTagsRequest(), current_user=self.admin_user, db=self.db)
            self.assertEqual(ctx404.exception.status_code, 404)
            self.assertEqual(ctx404.exception.detail, "admin.ai_tagger.error_external_invalid_response")

        # Fallback enabled -> falls back to local saved model_name (wd-vit-tagger-v3)
        await ai_update_settings(
            WDTaggerSettingsRequest(external=ExternalSettingsPayload(fallback_to_local=True)),
            current_user=self.admin_user,
        )
        fake_local = MagicMock()
        fake_local.predict_from_file.return_value = [{"name": "local_tag", "category": "general", "confidence": 0.9}]
        with patch.object(GenericHTTPClient, "predict_frame", side_effect=ExternalTaggerUnreachableError("down")), \
             patch.object(WDTagger, "is_model_downloaded", return_value=True), \
             patch("backend.app.routes.ai_tagger.get_wd_tagger", return_value=fake_local):
            resp = await predict_tags(media.id, PredictTagsRequest(), current_user=self.admin_user, db=self.db)
        self.assertEqual(resp.model_used, "wd-vit-tagger-v3")
        self.assertEqual([t.name for t in resp.tags], ["local_tag"])

class TestExternalBackgroundJobs(AsyncBackupTestBase):
    def setUp(self):
        super().setUp()
        self._orig_settings = json.loads(json.dumps(settings.settings))
        self._orig_file_settings = json.loads(json.dumps(settings.file_settings))
        self._orig_settings_file = settings.SETTINGS_FILE
        self._orig_jobs_dir = settings.AI_TAGGER_JOBS_DIR
        settings.SETTINGS_FILE = self.tmp_path / "settings.json"
        settings.AI_TAGGER_JOBS_DIR = self.tmp_path / "ai_tagger_jobs"
        settings.AI_TAGGER_JOBS_DIR.mkdir(parents=True, exist_ok=True)
        self.admin_user = User(username="admin", password_hash="x")
        self.db.add(self.admin_user)
        self.db.commit()
        self.manager = AITaggerJobManager()

    def tearDown(self):
        self.manager.shutdown(timeout=3.0)
        settings.settings = self._orig_settings
        settings.file_settings = self._orig_file_settings
        settings.SETTINGS_FILE = self._orig_settings_file
        settings.AI_TAGGER_JOBS_DIR = self._orig_jobs_dir
        super().tearDown()

    def _wait_for_status(self, job_id, target_statuses, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.manager.get_job(job_id)
            if job and job["status"] in target_statuses:
                return job
            time.sleep(0.02)
        return self.manager.get_job(job_id)

    async def test_external_job_checkpoints_interrupts_and_resumes_without_persisting_secret(self):
        media_path = self.original_dir / "clip.mp4"
        media_path.write_bytes(b"fake-video")
        media = Media(
            filename="clip.mp4",
            path="clip.mp4",
            file_type=FileTypeEnum.video,
            file_size=10,
            mime_type="video/mp4",
            hash="vid1",
            rating=RatingEnum.safe,
            duration=10.0,
        )
        self.db.add(media)
        self.db.commit()

        await ai_update_settings(
            WDTaggerSettingsRequest(
                external=ExternalSettingsPayload(
                    enabled=True,
                    provider=PROVIDER_GENERIC,
                    url="http://192.168.1.50:9000/tag",
                    api_key="top-secret-key",
                    fallback_to_local=False,
                )
            ),
            current_user=self.admin_user,
        )

        call_count = {"n": 0}
        resumed_timestamps_seen = []

        def fake_prep_initial(fp, mf, max_side=768, is_cancelled=None, duration=None):
            return [b"f1", b"f2", b"f3"], [1.0, 5.0, 9.0]

        def fake_prep_resumed(fp, timestamps, max_side=768, is_cancelled=None, duration=None):
            resumed_timestamps_seen.append(list(timestamps))
            return [b"f2", b"f3"][:len(timestamps)]

        def fake_predict_frame(png_bytes):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return {"1girl": 0.95}
            if call_count["n"] <= 5:
                # Fail initial attempt + 3 retries so job interrupts after frame 1
                raise ExternalTaggerUnreachableError("pc went to sleep")
            return {"1girl": 0.90}

        with patch("backend.app.routes.ai_tagger_jobs.ai_tagger_job_manager", self.manager), \
             patch("backend.app.services.wd_tagger.job_manager.EXTERNAL_RETRY_DELAYS", (0.01, 0.01, 0.01)), \
             patch("backend.app.services.wd_tagger.job_manager.prepare_external_frames_with_timestamps", side_effect=fake_prep_initial), \
             patch("backend.app.services.wd_tagger.job_manager.prepare_external_frames_for_timestamps", side_effect=fake_prep_resumed), \
             patch.object(GenericHTTPClient, "predict_frame", side_effect=fake_predict_frame):
            created = await create_background_job(
                CreateBackgroundJobRequest(media_ids=[media.id], model_name="generic"),
                current_user=self.admin_user,
            )
            job_id = created["job"]["id"]

            # Ensure secret is NEVER written to meta.json
            meta_raw = (settings.AI_TAGGER_JOBS_DIR / job_id / "meta.json").read_text(encoding="utf-8")
            self.assertNotIn("top-secret-key", meta_raw)

            interrupted = self._wait_for_status(job_id, ("interrupted", "failed", "completed"))
            self.assertEqual(interrupted["status"], "interrupted")
            self.assertEqual(interrupted["error"], "admin.ai_tagger.error_external_unreachable")

            # Verify JSON frame checkpoint saved frame 1
            ckpt_path = settings.AI_TAGGER_JOBS_DIR / job_id / "checkpoints" / f"{media.id}.json"
            self.assertTrue(ckpt_path.is_file())
            ckpt_data = json.loads(ckpt_path.read_text(encoding="utf-8"))
            self.assertEqual(ckpt_data["timestamps"], [1.0, 5.0, 9.0])
            self.assertEqual(len(ckpt_data["frame_tags"]), 1)

            # Now remote PC is back online -> resume completes from remaining timestamps [5.0, 9.0]
            await resume_background_job(job_id, current_user=self.admin_user)
            completed = self._wait_for_status(job_id, ("completed", "failed", "interrupted"))
            self.assertEqual(completed["status"], "completed")
            self.assertEqual(resumed_timestamps_seen, [[5.0, 9.0]])
            self.assertFalse(ckpt_path.exists())

            results = self.manager.get_job_results(job_id)
            self.assertEqual(results["results"], [{"media_id": media.id, "tags": ["1girl"]}])

    async def test_probe_external_server_health_and_tcp(self):
        ext_blombooru = {
            "provider": PROVIDER_BLOMBOORU_TAGGER,
            "url": "http://192.168.1.50:8080",
            "api_key": "k",
        }
        with patch.object(requests.Session, "request", return_value=_MockHTTPResponse(json_data={"status": "ok"})):
            self.assertTrue(probe_external_server(ext_blombooru))
        with patch.object(requests.Session, "request", return_value=_MockHTTPResponse(status_code=401, json_data={"detail": "denied"})):
            self.assertFalse(probe_external_server(ext_blombooru))
        with patch.object(requests.Session, "request", side_effect=requests.ConnectionError("refused")):
            self.assertFalse(probe_external_server(ext_blombooru))

        ext_generic = {"provider": PROVIDER_GENERIC, "url": "http://192.168.1.50:9000/tag"}
        mock_sock = MagicMock()
        mock_sock.__enter__.return_value = mock_sock
        with patch("backend.app.services.wd_tagger.external_client.socket.create_connection", return_value=mock_sock):
            self.assertTrue(probe_external_server(ext_generic))
        with patch("backend.app.services.wd_tagger.external_client.socket.create_connection", side_effect=OSError("refused")):
            self.assertFalse(probe_external_server(ext_generic))

    async def test_background_job_falls_back_locally_and_recovers_to_external(self):
        medias = []
        for idx in range(4):
            fname = f"img_{idx}.jpg"
            p = self.original_dir / fname
            p.write_bytes(make_dummy_jpeg())
            m = Media(
                filename=fname,
                path=fname,
                file_type=FileTypeEnum.image,
                file_size=p.stat().st_size,
                mime_type="image/jpeg",
                hash=f"h_rec_{idx}",
                rating=RatingEnum.safe,
            )
            self.db.add(m)
            medias.append(m)
        self.db.commit()

        await ai_update_settings(
            WDTaggerSettingsRequest(model_name="wd-vit-tagger-v3"),
            current_user=self.admin_user,
        )
        await ai_update_settings(
            WDTaggerSettingsRequest(
                external=ExternalSettingsPayload(
                    enabled=True,
                    provider=PROVIDER_BLOMBOORU_TAGGER,
                    url="http://192.168.1.50:8080",
                    model_name="wd-eva02-large-tagger-v3",
                    fallback_to_local=True,
                ),
            ),
            current_user=self.admin_user,
        )

        # Item 0 succeeds externally, item 1 fails externally (triggers local fallback),
        # item 1 runs locally, probe sees server back online, items 2 & 3 run externally again.
        state = {"ext_online": True, "ext_calls": 0, "local_calls": 0}

        def fake_predict_frames(png_frames, **kwargs):
            state["ext_calls"] += 1
            if state["ext_calls"] == 1:
                return [[{"name": "external_tag", "category": "general", "confidence": 0.95}]], {}
            if not state["ext_online"] or state["ext_calls"] <= 5:
                state["ext_online"] = False
                raise ExternalTaggerUnreachableError("gpu pc rebooting")
            return [[{"name": "external_tag", "category": "general", "confidence": 0.92}] for _ in png_frames], {}

        def fake_probe(cfg, timeout_seconds=3.0):
            state["ext_online"] = True
            return True

        fake_tagger = MagicMock()
        fake_tagger._fixed_batch_one = False
        fake_tagger._num_preprocess_workers = 1
        fake_tagger._resolve_loaded_config.return_value = ModelInferenceConfig(batch_size=1)
        fake_tagger.next_batch_size.return_value = 1

        def fake_submit_prep(fp, cfg, mf, is_cancelled, duration):
            fut = Future()
            fut.set_result((fp, [np.zeros((1,), dtype=np.float32)], None))
            return fut

        def fake_infer_batch(frames, config=None, model_name=None):
            state["local_calls"] += len(frames)
            return np.full((len(frames), 1), 0.9, dtype=np.float32)

        fake_tagger.submit_prepare_frames_with_timestamps.side_effect = fake_submit_prep
        fake_tagger.infer_frame_batch.side_effect = fake_infer_batch
        fake_tagger.aggregate_scores.return_value = [{"name": "local_tag", "category": "general", "confidence": 0.9}]

        with patch("backend.app.routes.ai_tagger_jobs.ai_tagger_job_manager", self.manager), \
             patch("backend.app.services.wd_tagger.job_manager.EXTERNAL_RETRY_DELAYS", (0.005, 0.005, 0.005)), \
             patch("backend.app.services.wd_tagger.job_manager.EXTERNAL_RECOVERY_PROBE_INTERVAL", 0.0), \
             patch("backend.app.services.wd_tagger.job_manager.probe_external_server", side_effect=fake_probe), \
             patch("backend.app.services.wd_tagger.job_manager.get_wd_tagger", return_value=fake_tagger), \
             patch.object(WDTagger, "is_model_downloaded", return_value=True), \
             patch.object(BlombooruTaggerClient, "predict_frames", side_effect=fake_predict_frames):
            created = await create_background_job(
                CreateBackgroundJobRequest(media_ids=[m.id for m in medias], model_name="wd-eva02-large-tagger-v3"),
                current_user=self.admin_user,
            )
            job_id = created["job"]["id"]
            completed = self._wait_for_status(job_id, ("completed", "failed", "interrupted"), timeout=5.0)
            self.assertEqual(completed["status"], "completed")
            self.assertEqual(completed["processed"], 4)

            results_map = {r["media_id"]: r["tags"] for r in self.manager.get_job_results(job_id)["results"]}
            self.assertEqual(results_map[medias[0].id], ["external_tag"])
            self.assertEqual(results_map[medias[1].id], ["local_tag"])
            self.assertEqual(results_map[medias[2].id], ["external_tag"])
            self.assertEqual(results_map[medias[3].id], ["external_tag"])
            self.assertEqual(state["local_calls"], 1)

    async def test_stream_and_batch_fallback_recover_to_external(self):
        medias = []
        for idx in range(3):
            fname = f"stream_{idx}.jpg"
            p = self.original_dir / fname
            p.write_bytes(make_dummy_jpeg())
            m = Media(
                filename=fname,
                path=fname,
                file_type=FileTypeEnum.image,
                file_size=p.stat().st_size,
                mime_type="image/jpeg",
                hash=f"h_stream_{idx}",
                rating=RatingEnum.safe,
            )
            self.db.add(m)
            medias.append(m)
        self.db.commit()

        await ai_update_settings(
            WDTaggerSettingsRequest(model_name="wd-vit-tagger-v3"),
            current_user=self.admin_user,
        )
        await ai_update_settings(
            WDTaggerSettingsRequest(
                external=ExternalSettingsPayload(
                    enabled=True,
                    provider=PROVIDER_BLOMBOORU_TAGGER,
                    url="http://192.168.1.50:8080",
                    model_name="wd-eva02-large-tagger-v3",
                    fallback_to_local=True,
                ),
            ),
            current_user=self.admin_user,
        )

        # 1) Foreground SSE stream: item 0 external -> item 1 fails & runs locally -> probe recovers -> item 2 external
        stream_state = {"ext_calls": 0, "local_calls": 0}

        def fake_stream_predict(png_frames, **kwargs):
            stream_state["ext_calls"] += 1
            if stream_state["ext_calls"] == 2:
                raise ExternalTaggerUnreachableError("temporarily offline")
            return [[{"name": "external_tag", "category": "general", "confidence": 0.94}] for _ in png_frames], {}

        fake_tagger = MagicMock()
        fake_tagger._num_preprocess_workers = 1
        fake_tagger._resolve_loaded_config.return_value = ModelInferenceConfig(batch_size=1)
        fake_tagger.get_optimal_batch_size.return_value = 1
        fake_tagger.next_batch_size.return_value = 1

        def fake_submit_prep(fp, cfg, mf, is_cancelled, duration):
            fut = Future()
            fut.set_result((fp, [np.zeros((1,), dtype=np.float32)], None))
            return fut

        def fake_infer_batch(frames, config=None, model_name=None):
            stream_state["local_calls"] += len(frames)
            return np.full((len(frames), 1), 0.9, dtype=np.float32)

        fake_tagger.submit_prepare_frames_with_timestamps.side_effect = fake_submit_prep
        fake_tagger.infer_frame_batch.side_effect = fake_infer_batch
        fake_tagger.aggregate_scores.return_value = [{"name": "local_tag", "category": "general", "confidence": 0.9}]

        class _DummyRequest:
            async def is_disconnected(self):
                return False

            async def receive(self):
                await asyncio.sleep(30)
                return {"type": "http.request"}

        with patch("backend.app.routes.ai_tagger.EXTERNAL_RECOVERY_PROBE_INTERVAL", 0.0), \
             patch("backend.app.routes.ai_tagger.probe_external_server", return_value=True), \
             patch("backend.app.routes.ai_tagger.get_wd_tagger", return_value=fake_tagger), \
             patch.object(WDTagger, "is_model_downloaded", return_value=True), \
             patch.object(BlombooruTaggerClient, "predict_frames", side_effect=fake_stream_predict):
            resp = await predict_tags_stream(
                request=_DummyRequest(),
                batch_request=BatchPredictRequest(media_ids=[m.id for m in medias], model_name="wd-eva02-large-tagger-v3"),
                current_user=self.admin_user,
                db=self.db,
            )
            events = []
            async for chunk in resp.body_iterator:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                for line in text.splitlines():
                    if line.startswith("data: "):
                        events.append(json.loads(line[6:]))

        result_events = {e["media_id"]: [t["name"] for t in e["tags"]] for e in events if e.get("type") == "result"}
        self.assertEqual(result_events[medias[0].id], ["external_tag"])
        self.assertEqual(result_events[medias[1].id], ["local_tag"])
        self.assertEqual(result_events[medias[2].id], ["external_tag"])
        self.assertEqual(stream_state["local_calls"], 1)
        self.assertTrue(any(e.get("type") == "complete" and e.get("total") == 3 for e in events))

        # 2) Synchronous batch endpoint also recovers back to external between local chunks
        batch_state = {"ext_calls": 0}

        def fake_batch_ext(png_frames, **kwargs):
            batch_state["ext_calls"] += 1
            if batch_state["ext_calls"] == 2:
                raise ExternalTaggerUnreachableError("temporarily offline")
            return [[{"name": "external_tag", "category": "general", "confidence": 0.94}] for _ in png_frames], {}

        fake_tagger.predict_from_files_batch.side_effect = lambda fps, **kw: [
            (fp, [{"name": "local_tag", "category": "general", "confidence": 0.9}]) for fp in fps
        ]

        with patch("backend.app.routes.ai_tagger.EXTERNAL_RECOVERY_PROBE_INTERVAL", 0.0), \
             patch("backend.app.routes.ai_tagger.probe_external_server", return_value=True), \
             patch("backend.app.routes.ai_tagger.get_wd_tagger", return_value=fake_tagger), \
             patch.object(WDTagger, "is_model_downloaded", return_value=True), \
             patch.object(BlombooruTaggerClient, "predict_frames", side_effect=fake_batch_ext):
            batch_resp = await predict_tags_batch(
                request=BatchPredictRequest(media_ids=[m.id for m in medias], model_name="wd-eva02-large-tagger-v3"),
                current_user=self.admin_user,
                db=self.db,
            )

        by_id = {r.media_id: (r.model_used, [t.name for t in r.tags]) for r in batch_resp.results}
        self.assertEqual(by_id[medias[0].id], ("wd-eva02-large-tagger-v3", ["external_tag"]))
        self.assertEqual(by_id[medias[1].id], ("wd-vit-tagger-v3", ["local_tag"]))
        self.assertEqual(by_id[medias[2].id], ("wd-eva02-large-tagger-v3", ["external_tag"]))
