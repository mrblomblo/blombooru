from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException
import numpy as np

from backend.app.auth import require_admin_mode
from backend.app.config import settings
from backend.app.enums import FileTypeEnum, RatingEnum
from backend.app.models import Media, Tag, User
from backend.app.routes.ai_tagger import delete_model
from backend.app.routes.ai_tagger_jobs import (
    CreateBackgroundJobRequest,
    cancel_background_job,
    create_background_job,
    delete_background_job,
    dismiss_background_job_banner,
    get_background_job_results,
    list_background_jobs,
    promote_stream_to_background,
    resume_background_job,
    router as jobs_router,
)
from backend.app.services.wd_tagger import (
    AITaggerJobManager,
    ModelInferenceConfig,
    WDTagger,
    ai_tagger_job_manager,
)
from tests.test_base import AsyncBackupTestBase, make_dummy_jpeg

class _FakeTagger:
    """Deterministic fake WDTagger for testing background jobs, FIFO queueing, and video checkpoints."""

    def __init__(self, frame_map=None, per_batch_delay=0.0, interrupt_after_batches=None):
        self.frame_map = frame_map or {}
        self.per_batch_delay = per_batch_delay
        self.interrupt_after_batches = interrupt_after_batches
        self.infer_calls = []
        self.prepared_timestamp_calls = []
        self._fixed_batch_one = False
        self._num_preprocess_workers = 1
        self._preprocess_executor = ThreadPoolExecutor(max_workers=2)
        self.execution_log = []
        self.batch_count = 0
        self.block_event = None
        self.entered_infer_event = None

    def ensure_loaded(self, model_name, is_cancelled=None, progress_callback=None):
        self.current_model = model_name

    def _resolve_loaded_config(self, config_override=None):
        return config_override or ModelInferenceConfig(batch_size=1)

    def next_batch_size(self, current_size, max_batch):
        return min(current_size, max_batch)

    def _reset_idle_timer(self):
        pass

    def _make_frame_array(self, val):
        return np.full((1, 1, 3), float(val), dtype=np.float32)

    def submit_prepare_frames_with_timestamps(self, file_path, config=None, multi_frame=None, is_cancelled=None, duration=None):
        def _prep():
            spec = self.frame_map.get(str(file_path))
            if spec is not None:
                timestamps, vals = spec
                return str(file_path), [self._make_frame_array(v) for v in vals], list(timestamps)
            return str(file_path), [self._make_frame_array(1.0)], None
        return self._preprocess_executor.submit(_prep)

    def submit_prepare_frames_for_timestamps(self, file_path, timestamps, config=None, is_cancelled=None, duration=None):
        def _prep():
            self.prepared_timestamp_calls.append((str(file_path), list(timestamps)))
            spec = self.frame_map.get(str(file_path))
            if spec is not None:
                all_ts, all_vals = spec
                ts_to_val = dict(zip(all_ts, all_vals))
                frames = [self._make_frame_array(ts_to_val.get(t, 1.0)) for t in timestamps]
                return str(file_path), frames
            return str(file_path), [self._make_frame_array(1.0) for _ in timestamps]
        return self._preprocess_executor.submit(_prep)

    def infer_frame_batch(self, frames, config=None, model_name=None):
        if self.entered_infer_event is not None:
            self.entered_infer_event.set()
        if self.block_event is not None:
            self.block_event.wait(timeout=5.0)
        if self.per_batch_delay:
            time.sleep(self.per_batch_delay)
        self.batch_count += 1
        vals = [float(f[0, 0, 0]) for f in frames]
        self.infer_calls.append(vals)
        self.execution_log.append(vals)
        # Produce a 3-tag probability vector derived from frame value
        rows = []
        for v in vals:
            rows.append(np.array([0.9 if v >= 1.0 else 0.1, 0.8 if v >= 2.0 else 0.1, 0.95 if v >= 3.0 else 0.1], dtype=np.float32))
        return np.stack(rows, axis=0)

    def aggregate_scores(self, scores, general_threshold, character_threshold, hide_rating_tags, character_tags_first, multi_frame=None):
        # Average across frames so missing/duplicated frames would change output
        mean_scores = scores.mean(axis=0)
        names = ["tag_a", "tag_b", "tag_c"]
        out = []
        for idx, name in enumerate(names):
            if float(mean_scores[idx]) >= general_threshold:
                out.append({"name": name, "category": "general", "confidence": float(mean_scores[idx])})
        return out

    def shutdown_executor(self):
        self._preprocess_executor.shutdown(wait=False)

class TestAITaggerBackgroundJobs(AsyncBackupTestBase):

    def setUp(self):
        super().setUp()
        self.admin_user = User(username="admin", password_hash="x")
        self.db.add(self.admin_user)
        self.db.commit()
        self.db.refresh(self.admin_user)
        self._reset_manager(ai_tagger_job_manager)

    def tearDown(self):
        self._reset_manager(ai_tagger_job_manager)
        super().tearDown()

    def _reset_manager(self, manager: AITaggerJobManager):
        manager.shutdown(timeout=3.0)
        with manager._lock:
            manager._jobs.clear()
            manager._queue.clear()
            manager._cancel_events.clear()
            manager._streams.clear()
            manager._worker_thread = None
            manager._shutdown_event.clear()

    def _add_media(self, filename: str, existing_tags=None, file_type=FileTypeEnum.image) -> Media:
        path = self.original_dir / filename
        path.write_bytes(make_dummy_jpeg())
        media = Media(
            filename=filename,
            path=str(path),
            hash=f"hash_{filename}",
            file_type=file_type,
            mime_type="image/jpeg",
            file_size=100,
            width=32,
            height=32,
            rating=RatingEnum.safe,
        )
        self.db.add(media)
        if existing_tags:
            for tname in existing_tags:
                tag = self.db.query(Tag).filter(Tag.name == tname).first()
                if not tag:
                    tag = Tag(name=tname)
                    self.db.add(tag)
                media.tags.append(tag)
        self.db.commit()
        self.db.refresh(media)
        return media

    def _wait_for_status(self, job_id: str, expected_statuses, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = ai_tagger_job_manager.get_job(job_id)
            if job and job.get("status") in expected_statuses:
                return job
            time.sleep(0.02)
        return ai_tagger_job_manager.get_job(job_id)

    async def test_fifo_queue_persistence_and_results(self):
        m1 = self._add_media("a.jpg")
        m2 = self._add_media("b.jpg", existing_tags=["tag_a"])
        m3 = self._add_media("c.jpg")
        missing_id = 99999

        fake = _FakeTagger(per_batch_delay=0.03)
        try:
            with patch.object(WDTagger, "is_valid_model", return_value=True), \
                 patch.object(WDTagger, "is_model_downloaded", return_value=True), \
                 patch("backend.app.services.wd_tagger.job_manager.get_wd_tagger", return_value=fake), \
                 patch.object(WDTagger, "get_default_config", return_value=ModelInferenceConfig(batch_size=1)), \
                 patch.object(WDTagger, "get_effective_config", return_value=ModelInferenceConfig(batch_size=1)):
                r1 = await create_background_job(
                    CreateBackgroundJobRequest(media_ids=[m1.id, m2.id, missing_id], model_name="wd-eva02-large-tagger-v3"),
                    current_user=self.admin_user,
                )
                r2 = await create_background_job(
                    CreateBackgroundJobRequest(media_ids=[m3.id], model_name="wd-eva02-large-tagger-v3"),
                    current_user=self.admin_user,
                )

                j1 = self._wait_for_status(r1["job"]["id"], ("completed",))
                j2 = self._wait_for_status(r2["job"]["id"], ("completed",))

                self.assertEqual(j1["status"], "completed")
                self.assertEqual(j1["total"], 3)
                self.assertEqual(j1["processed"], 3)
                self.assertEqual(j1["tagged"], 1)   # m1 got tag_a; m2 already had tag_a
                self.assertEqual(j1["skipped"], 1)  # m2 unaffected
                self.assertEqual(j1["failed"], 1)   # missing_id
                self.assertEqual(j2["status"], "completed")
                self.assertLessEqual(j1["finished_at"], j2["finished_at"])

                res_data = await get_background_job_results(j1["id"], current_user=self.admin_user)
                self.assertEqual(res_data["failed_ids"], [missing_id])
                res_by_id = {item["media_id"]: item["tags"] for item in res_data["results"]}
                self.assertIn("tag_a", res_by_id[m1.id])

                # Dismiss banner without deleting job
                await dismiss_background_job_banner(j1["id"], current_user=self.admin_user)
                listing = await list_background_jobs(current_user=self.admin_user)
                banner_ids = [b["id"] for b in listing["banner_jobs"]]
                self.assertNotIn(j1["id"], banner_ids)
                self.assertIn(j2["id"], banner_ids)

                # Delete job removes disk directory
                job_dir = settings.AI_TAGGER_JOBS_DIR / j1["id"]
                self.assertTrue(job_dir.is_dir())
                await delete_background_job(j1["id"], current_user=self.admin_user)
                self.assertFalse(job_dir.exists())
        finally:
            fake.shutdown_executor()

    async def test_multiframe_checkpoint_interruption_and_flawless_resume(self):
        v1 = self._add_media("clip.mp4", file_type=FileTypeEnum.video)
        v1_path = str(self.original_dir / "clip.mp4")
        # 4 frames: frames 0,1 score high on tag_a; frames 2,3 score high on tag_a+tag_b+tag_c
        frame_map = {
            v1_path: ([1.0, 2.0, 3.0, 4.0], [1.0, 1.0, 3.0, 3.0]),
        }

        # Run 1: pause after 2 frames, cancel, verify checkpoint saved with 2 frames
        fake1 = _FakeTagger(frame_map=frame_map)
        orig_infer = fake1.infer_frame_batch

        def infer_and_cancel_after_2(frames, config=None, model_name=None):
            out = orig_infer(frames, config=config, model_name=model_name)
            if fake1.batch_count == 2:
                # Simulate mid-video server shutdown right after frame 2
                ai_tagger_job_manager._shutdown_event.set()
            return out

        fake1.infer_frame_batch = infer_and_cancel_after_2

        try:
            with patch.object(WDTagger, "is_valid_model", return_value=True), \
                 patch.object(WDTagger, "is_model_downloaded", return_value=True), \
                 patch("backend.app.services.wd_tagger.job_manager.get_wd_tagger", return_value=fake1), \
                 patch.object(WDTagger, "get_default_config", return_value=ModelInferenceConfig(batch_size=1)), \
                 patch.object(WDTagger, "get_effective_config", return_value=ModelInferenceConfig(batch_size=1)):
                created = await create_background_job(
                    CreateBackgroundJobRequest(media_ids=[v1.id], model_name="wd-eva02-large-tagger-v3"),
                    current_user=self.admin_user,
                )
                job_id = created["job"]["id"]
                stopped = self._wait_for_status(job_id, ("interrupted",))
                self.assertEqual(stopped["status"], "interrupted")
                self.assertEqual(stopped["processed"], 0)
                self.assertEqual(len(fake1.infer_calls), 2)

                ckpt_path = settings.AI_TAGGER_JOBS_DIR / job_id / "checkpoints" / f"{v1.id}.npz"
                self.assertTrue(ckpt_path.is_file())
                with np.load(ckpt_path) as data:
                    self.assertEqual(data["timestamps"].tolist(), [1.0, 2.0, 3.0, 4.0])
                    self.assertEqual(data["scores"].shape[0], 2)

            # Simulate fresh startup recovery
            ai_tagger_job_manager.shutdown(timeout=2.0)
            ai_tagger_job_manager._shutdown_event.clear()
            ai_tagger_job_manager._worker_thread = None
            ai_tagger_job_manager.initialize_on_startup()
            recovered = ai_tagger_job_manager.get_job(job_id)
            self.assertEqual(recovered["status"], "interrupted")

            # Run 2: resume and verify ONLY frames [3.0, 4.0] are decoded & inferred, and final tags match all 4 frames
            fake2 = _FakeTagger(frame_map=frame_map)
            try:
                with patch.object(WDTagger, "is_valid_model", return_value=True), \
                     patch.object(WDTagger, "is_model_downloaded", return_value=True), \
                     patch("backend.app.services.wd_tagger.job_manager.get_wd_tagger", return_value=fake2), \
                     patch.object(WDTagger, "get_default_config", return_value=ModelInferenceConfig(batch_size=1)), \
                     patch.object(WDTagger, "get_effective_config", return_value=ModelInferenceConfig(batch_size=1)):
                    await resume_background_job(job_id, current_user=self.admin_user)
                    finished = self._wait_for_status(job_id, ("completed",))
                    self.assertEqual(finished["status"], "completed")
                    self.assertEqual(finished["processed"], 1)
                    self.assertEqual(finished["tagged"], 1)

                    # Only remaining 2 timestamps were requested and inferred
                    self.assertEqual(fake2.prepared_timestamp_calls, [(v1_path, [3.0, 4.0])])
                    self.assertEqual(len(fake2.infer_calls), 2)

                    # Checkpoint cleaned up after completion
                    self.assertFalse(ckpt_path.exists())

                    # Aggregated tags reflect all 4 frames (mean of [0.9,0.1,0.1]*2 + [0.9,0.8,0.95]*2 = [0.9, 0.45, 0.525])
                    res_data = await get_background_job_results(job_id, current_user=self.admin_user)
                    tags = res_data["results"][0]["tags"]
                    self.assertEqual(sorted(tags), ["tag_a", "tag_b", "tag_c"])
            finally:
                fake2.shutdown_executor()
        finally:
            fake1.shutdown_executor()

    async def test_promote_foreground_stream_preserves_completed_items(self):
        m1 = self._add_media("p1.jpg")
        m2 = self._add_media("p2.jpg")
        m3 = self._add_media("p3.jpg")

        fake = _FakeTagger()
        try:
            with patch.object(WDTagger, "is_valid_model", return_value=True), \
                 patch.object(WDTagger, "is_model_downloaded", return_value=True), \
                 patch("backend.app.services.wd_tagger.job_manager.get_wd_tagger", return_value=fake), \
                 patch.object(WDTagger, "get_default_config", return_value=ModelInferenceConfig(batch_size=1)), \
                 patch.object(WDTagger, "get_effective_config", return_value=ModelInferenceConfig(batch_size=1)):
                snap = ai_tagger_job_manager.build_settings_snapshot("wd-eva02-large-tagger-v3")
                session = ai_tagger_job_manager.register_foreground_stream([m1.id, m2.id, m3.id], snap)
                session.record_result(m1.id, [{"name": "already_done_tag", "category": "general", "confidence": 0.9}], has_new_tags=True)

                resp = await promote_stream_to_background(session.stream_id, current_user=self.admin_user)
                self.assertTrue(session.promoted_event.is_set())
                job_id = resp["job"]["id"]

                done = self._wait_for_status(job_id, ("completed",))
                self.assertEqual(done["status"], "completed")
                self.assertEqual(done["processed"], 3)
                # Only m2 and m3 were inferred by background worker (m1 was preserved)
                self.assertEqual(len(fake.infer_calls), 2)

                res_data = await get_background_job_results(job_id, current_user=self.admin_user)
                by_id = {r["media_id"]: r["tags"] for r in res_data["results"]}
                self.assertEqual(by_id[m1.id], ["already_done_tag"])
                self.assertIn("tag_a", by_id[m2.id])
                self.assertIn("tag_a", by_id[m3.id])
        finally:
            fake.shutdown_executor()

    async def test_cancel_preserves_partial_results_and_model_delete_guard(self):
        m1 = self._add_media("c1.jpg")
        m2 = self._add_media("c2.jpg")

        fake = _FakeTagger()
        fake.block_event = threading.Event()
        fake.entered_infer_event = threading.Event()

        try:
            with patch.object(WDTagger, "is_valid_model", return_value=True), \
                 patch.object(WDTagger, "is_model_downloaded", return_value=True), \
                 patch("backend.app.services.wd_tagger.job_manager.get_wd_tagger", return_value=fake), \
                 patch.object(WDTagger, "get_default_config", return_value=ModelInferenceConfig(batch_size=1)), \
                 patch.object(WDTagger, "get_effective_config", return_value=ModelInferenceConfig(batch_size=1)):
                created = await create_background_job(
                    CreateBackgroundJobRequest(media_ids=[m1.id, m2.id], model_name="wd-eva02-large-tagger-v3"),
                    current_user=self.admin_user,
                )
                job_id = created["job"]["id"]
                self.assertTrue(fake.entered_infer_event.wait(timeout=3.0))

                # Deleting the model while job is active returns 409
                with self.assertRaises(HTTPException) as ctx:
                    await delete_model("wd-eva02-large-tagger-v3", current_user=self.admin_user)
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertEqual(ctx.exception.detail, "admin.ai_tagger.error_model_in_use_by_job")

                # Deleting active job returns 409
                with self.assertRaises(HTTPException) as ctx2:
                    await delete_background_job(job_id, current_user=self.admin_user)
                self.assertEqual(ctx2.exception.status_code, 409)
                self.assertEqual(ctx2.exception.detail, "admin.ai_tagger.error_job_delete_active")

                # Cancel running job and unblock current batch
                await cancel_background_job(job_id, current_user=self.admin_user)
                fake.block_event.set()

                cancelled = self._wait_for_status(job_id, ("cancelled",))
                self.assertEqual(cancelled["status"], "cancelled")
                self.assertEqual(cancelled["processed"], 1)

                # Partial results are reviewable
                partial = await get_background_job_results(job_id, current_user=self.admin_user)
                self.assertEqual(len(partial["results"]), 1)
                self.assertEqual(partial["results"][0]["media_id"], m1.id)

                # Resume finishes remaining item
                fake.block_event = None
                fake.entered_infer_event = None
                await resume_background_job(job_id, current_user=self.admin_user)
                completed = self._wait_for_status(job_id, ("completed",))
                self.assertEqual(completed["status"], "completed")
                self.assertEqual(completed["processed"], 2)
        finally:
            if fake.block_event is not None:
                fake.block_event.set()
            fake.shutdown_executor()

    def test_auth_required_for_all_job_endpoints(self):
        self.assertGreater(len(jobs_router.routes), 0)
        for route in jobs_router.routes:
            dep_calls = [d.call for d in route.dependant.dependencies]
            self.assertIn(
                require_admin_mode,
                dep_calls,
                f"Route {route.path} is missing require_admin_mode dependency",
            )

if __name__ == "__main__":
    unittest.main()
