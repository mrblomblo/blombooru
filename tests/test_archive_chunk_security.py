import io
import json
import stat
import tarfile
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import HTTPException, UploadFile

from backend.app.routes.media import chunked
from backend.app.utils.media_helpers.paths import sanitize_filename
from tests.test_base import AsyncBackupTestBase, make_dummy_jpeg


def _make_upload_file(content: bytes, filename: str = "chunk.bin") -> UploadFile:
    return UploadFile(filename=filename, file=io.BytesIO(content))


def _make_zip_bytes(entries: list[tuple]) -> bytes:
    """Create a ZIP archive in memory.

    Each entry is either (name, data) or (ZipInfo, data).
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for item, data in entries:
            zf.writestr(item, data)
    return buf.getvalue()


def _make_tar_gz_bytes(builder) -> bytes:
    """Create a .tar.gz archive in memory using builder(tarfile.TarFile)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        builder(tf)
    return buf.getvalue()


class TestArchiveChunkSecurity(AsyncBackupTestBase):
    def setUp(self):
        super().setUp()
        self.archive_chunks_dir = self.cache_dir / "archive-chunks"
        self.archive_chunks_dir.mkdir(parents=True, exist_ok=True)
        self.media_chunks_dir = self.cache_dir / "media-chunks"
        self.media_chunks_dir.mkdir(parents=True, exist_ok=True)
        self.mock_user = MagicMock()

        self._patch_archive_dir = patch.object(chunked, "ARCHIVE_CHUNKS_DIR", self.archive_chunks_dir)
        self._patch_media_dir = patch.object(chunked, "MEDIA_CHUNKS_DIR", self.media_chunks_dir)
        self._patch_archive_dir.start()
        self._patch_media_dir.start()

    def tearDown(self):
        self._patch_archive_dir.stop()
        self._patch_media_dir.stop()
        super().tearDown()

    async def test_upload_archive_chunk_rejects_malicious_filenames(self):
        """upload_archive_chunk must reject traversal, absolute paths, and unsupported archive names."""
        bad_filenames = [
            "../../../escaped.zip",
            "../../../escaped",
            "/tmp/escaped.zip",
            "/etc/passwd",
            "..\\..\\escaped.zip",
            "C:/escaped.zip",
            "C:escaped.zip",
            "sub/archive.zip",
            ".",
            "..",
            "archive.zip\x00.png",
            "not_an_archive.txt",
            "   ",
        ]

        for bad_name in bad_filenames:
            with self.subTest(filename=bad_name):
                with self.assertRaises(HTTPException) as ctx:
                    await chunked.upload_archive_chunk(
                        file=_make_upload_file(b"payload", bad_name),
                        upload_id=None,
                        chunk_index=0,
                        total_chunks=1,
                        filename=bad_name,
                        current_user=self.mock_user,
                    )
                self.assertEqual(ctx.exception.status_code, 400)

        # No chunk directories should have been created for rejected uploads
        self.assertEqual(list(self.archive_chunks_dir.iterdir()), [])

    async def test_upload_archive_chunk_rejects_newline_in_upload_id(self):
        """upload_id validation must reject trailing newlines that bypass regex $."""
        bad_id = f"{uuid.uuid4()}\n"
        with self.assertRaises(HTTPException) as ctx:
            await chunked.upload_archive_chunk(
                file=_make_upload_file(b"data", "valid.zip"),
                upload_id=bad_id,
                chunk_index=0,
                total_chunks=1,
                filename="valid.zip",
                current_user=self.mock_user,
            )
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_extract_archive_blocks_traversal_and_absolute_meta_filename(self):
        """Defense in depth: even if meta.json holds a traversal or absolute filename, extract_archive must not write or delete outside chunk_dir."""
        outside_sentinel = self.tmp_path / "sentinel_target.zip"
        outside_sentinel.write_bytes(b"ORIGINAL_SAFE_CONTENT")

        outside_new = self.tmp_path / "should_not_exist.txt"

        cases = [
            "../../../sentinel_target.zip",
            str(outside_sentinel),
            "../../../should_not_exist.txt",
            str(outside_new),
            "unsupported.txt",
        ]

        for meta_filename in cases:
            with self.subTest(meta_filename=meta_filename):
                upload_id = str(uuid.uuid4())
                chunk_dir = self.archive_chunks_dir / upload_id
                chunk_dir.mkdir(parents=True, exist_ok=True)
                (chunk_dir / "meta.json").write_text(json.dumps({
                    "filename": meta_filename,
                    "total_chunks": 1,
                }))
                (chunk_dir / "chunk_0").write_bytes(b"ATTACKER_CONTROLLED_BYTES")

                with self.assertRaises(HTTPException) as ctx:
                    await chunked.extract_archive(upload_id=upload_id, current_user=self.mock_user)
                self.assertEqual(ctx.exception.status_code, 400)

                # Neither overwritten nor deleted
                self.assertTrue(outside_sentinel.exists())
                self.assertEqual(outside_sentinel.read_bytes(), b"ORIGINAL_SAFE_CONTENT")
                self.assertFalse(outside_new.exists())
                # Failed chunk dir cleaned up
                self.assertFalse(chunk_dir.exists())

    async def test_valid_chunked_zip_upload_and_extraction(self):
        """Valid multi-chunk ZIP (including uppercase extension, nested dirs, sidecars, and '..' in filename) works."""
        jpeg_bytes = make_dummy_jpeg()
        zip_bytes = _make_zip_bytes([
            ("FolderA/photo..1.jpg", jpeg_bytes),
            ("FolderA/photo..1.json", json.dumps({"tags": "sample_tag"})),
        ])
        mid = len(zip_bytes) // 2

        resp0 = await chunked.upload_archive_chunk(
            file=_make_upload_file(zip_bytes[:mid], "MyArchive.ZIP"),
            upload_id=None,
            chunk_index=0,
            total_chunks=2,
            filename="MyArchive.ZIP",
            current_user=self.mock_user,
        )
        upload_id = resp0["upload_id"]

        await chunked.upload_archive_chunk(
            file=_make_upload_file(zip_bytes[mid:], "MyArchive.ZIP"),
            upload_id=upload_id,
            chunk_index=1,
            total_chunks=2,
            filename="MyArchive.ZIP",
            current_user=self.mock_user,
        )

        result = await chunked.extract_archive(upload_id=upload_id, current_user=self.mock_user)
        self.assertEqual(result["count"], 1)
        f0 = result["files"][0]
        self.assertEqual(f0["filename"], "photo..1.jpg")
        self.assertEqual(f0["path"], "FolderA/photo..1.jpg")
        self.assertEqual(f0["sidecar_filename"], "photo..1.json")

        # Assembled archive.bin should be deleted after extraction
        chunk_dir = self.archive_chunks_dir / upload_id
        self.assertFalse((chunk_dir / "archive.bin").exists())
        self.assertFalse((chunk_dir / "MyArchive.ZIP").exists())

        media_resp = await chunked.get_archive_file(upload_id=upload_id, file_id=str(f0["file_id"]), current_user=self.mock_user)
        self.assertEqual(Path(media_resp.path).read_bytes(), jpeg_bytes)

        sidecar_resp = await chunked.get_archive_file(upload_id=upload_id, file_id=f0["sidecar_file_id"], current_user=self.mock_user)
        self.assertIn("sample_tag", Path(sidecar_resp.path).read_text())

    async def test_valid_tar_gz_and_tgz_with_root_dot_entry(self):
        """Valid .tar.gz and .tgz archives (including './' root entries from `tar -czf out.tgz .`) extract cleanly."""
        jpeg_bytes = make_dummy_jpeg()

        def build_tar(tf: tarfile.TarFile):
            root_dir = tarfile.TarInfo(".")
            root_dir.type = tarfile.DIRTYPE
            tf.addfile(root_dir)

            sub_dir = tarfile.TarInfo("./gallery")
            sub_dir.type = tarfile.DIRTYPE
            tf.addfile(sub_dir)

            img_info = tarfile.TarInfo("./gallery/art..2.jpg")
            img_info.size = len(jpeg_bytes)
            tf.addfile(img_info, io.BytesIO(jpeg_bytes))

            sidecar_bytes = json.dumps({"tags": "tar_tag"}).encode("utf-8")
            sc_info = tarfile.TarInfo("./gallery/art..2.json")
            sc_info.size = len(sidecar_bytes)
            tf.addfile(sc_info, io.BytesIO(sidecar_bytes))

        tar_bytes = _make_tar_gz_bytes(build_tar)

        for archive_name in ("photos.tar.gz", "photos.TGZ"):
            with self.subTest(archive_name=archive_name):
                resp = await chunked.upload_archive_chunk(
                    file=_make_upload_file(tar_bytes, archive_name),
                    upload_id=None,
                    chunk_index=0,
                    total_chunks=1,
                    filename=archive_name,
                    current_user=self.mock_user,
                )
                upload_id = resp["upload_id"]
                result = await chunked.extract_archive(upload_id=upload_id, current_user=self.mock_user)
                self.assertEqual(result["count"], 1)
                self.assertEqual(result["files"][0]["filename"], "art..2.jpg")
                self.assertEqual(result["files"][0]["path"], "gallery/art..2.jpg")
                self.assertEqual(result["files"][0]["sidecar_filename"], "art..2.json")

    async def test_zip_rejects_traversal_and_symlinks(self):
        """ZIP extraction must reject traversal paths, backslashes, drive prefixes, and Unix symlinks."""
        escaped_path = self.tmp_path / "zip_escaped.jpg"

        symlink_info = zipfile.ZipInfo("link.jpg")
        symlink_info.external_attr = (stat.S_IFLNK | 0o777) << 16

        bad_archives = [
            ("dotdot", [("../zip_escaped.jpg", b"evil")]),
            ("nested_dotdot", [("a/b/../../../zip_escaped.jpg", b"evil")]),
            ("absolute", [(str(escaped_path), b"evil")]),
            ("backslash_dotdot", [("..\\..\\zip_escaped.jpg", b"evil")]),
            ("windows_drive", [("C:/zip_escaped.jpg", b"evil")]),
            ("symlink", [(symlink_info, "/etc/passwd")]),
        ]

        for label, entries in bad_archives:
            with self.subTest(case=label):
                zip_bytes = _make_zip_bytes(entries)
                resp = await chunked.upload_archive_chunk(
                    file=_make_upload_file(zip_bytes, "bad.zip"),
                    upload_id=None,
                    chunk_index=0,
                    total_chunks=1,
                    filename="bad.zip",
                    current_user=self.mock_user,
                )
                upload_id = resp["upload_id"]

                with self.assertRaises(HTTPException) as ctx:
                    await chunked.extract_archive(upload_id=upload_id, current_user=self.mock_user)
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertFalse(escaped_path.exists())
                self.assertFalse((self.archive_chunks_dir / upload_id).exists())

    async def test_tar_rejects_traversal_symlinks_hardlinks_and_special_files(self):
        """TAR extraction must reject path traversal, symlink directory escapes, symlink sidecars, hardlinks, and FIFOs."""
        outside_dir = self.tmp_path / "outside_target_dir"
        outside_dir.mkdir(parents=True, exist_ok=True)
        secret_file = self.tmp_path / "secret.txt"
        secret_file.write_text("TOP_SECRET_VALUE")
        jpeg_bytes = make_dummy_jpeg()

        def tar_dotdot(tf: tarfile.TarFile):
            info = tarfile.TarInfo("../tar_escaped.jpg")
            info.size = len(jpeg_bytes)
            tf.addfile(info, io.BytesIO(jpeg_bytes))

        def tar_symlink_dir_escape(tf: tarfile.TarFile):
            # Neither member name has '/' prefix or '..'; symlink points outside then writes through it
            link = tarfile.TarInfo("sub")
            link.type = tarfile.SYMTYPE
            link.linkname = str(outside_dir)
            tf.addfile(link)

            payload = tarfile.TarInfo("sub/pwned.txt")
            data = b"pwned"
            payload.size = len(data)
            tf.addfile(payload, io.BytesIO(data))

        def tar_symlink_sidecar_read(tf: tarfile.TarFile):
            img = tarfile.TarInfo("pic.jpg")
            img.size = len(jpeg_bytes)
            tf.addfile(img, io.BytesIO(jpeg_bytes))

            sc_link = tarfile.TarInfo("pic.json")
            sc_link.type = tarfile.SYMTYPE
            sc_link.linkname = str(secret_file)
            tf.addfile(sc_link)

        def tar_hardlink(tf: tarfile.TarFile):
            hl = tarfile.TarInfo("pic.jpg")
            hl.type = tarfile.LNKTYPE
            hl.linkname = str(secret_file)
            tf.addfile(hl)

        def tar_fifo(tf: tarfile.TarFile):
            fifo = tarfile.TarInfo("pipe")
            fifo.type = tarfile.FIFOTYPE
            tf.addfile(fifo)

        builders = [
            ("dotdot", tar_dotdot),
            ("symlink_dir_escape", tar_symlink_dir_escape),
            ("symlink_sidecar_read", tar_symlink_sidecar_read),
            ("hardlink", tar_hardlink),
            ("fifo", tar_fifo),
        ]

        for label, builder in builders:
            with self.subTest(case=label):
                tar_bytes = _make_tar_gz_bytes(builder)
                resp = await chunked.upload_archive_chunk(
                    file=_make_upload_file(tar_bytes, "bad.tar.gz"),
                    upload_id=None,
                    chunk_index=0,
                    total_chunks=1,
                    filename="bad.tar.gz",
                    current_user=self.mock_user,
                )
                upload_id = resp["upload_id"]

                with self.assertRaises(HTTPException) as ctx:
                    await chunked.extract_archive(upload_id=upload_id, current_user=self.mock_user)
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertFalse((outside_dir / "pwned.txt").exists())
                self.assertFalse((self.archive_chunks_dir / upload_id).exists())

    async def test_get_archive_file_blocks_symlinks_and_newline_ids(self):
        """get_archive_file must refuse to serve symlinks and reject newline-suffixed IDs."""
        upload_id = str(uuid.uuid4())
        extract_dir = self.archive_chunks_dir / upload_id / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        secret_file = self.tmp_path / "secret_read.json"
        secret_file.write_text('{"secret": true}')
        (extract_dir / "0_sidecar.json").symlink_to(secret_file)

        with self.assertRaises(HTTPException) as ctx:
            await chunked.get_archive_file(upload_id=upload_id, file_id="0_sidecar", current_user=self.mock_user)
        self.assertEqual(ctx.exception.status_code, 400)

        with self.assertRaises(HTTPException) as ctx2:
            await chunked.get_archive_file(upload_id=f"{upload_id}\n", file_id="0_sidecar", current_user=self.mock_user)
        self.assertEqual(ctx2.exception.status_code, 400)

        with self.assertRaises(HTTPException) as ctx3:
            await chunked.get_archive_file(upload_id=upload_id, file_id="0\n", current_user=self.mock_user)
        self.assertEqual(ctx3.exception.status_code, 400)

    async def test_upload_media_chunk_rejects_traversal_filenames(self):
        """upload_media_chunk must reject path traversal and absolute filenames."""
        for bad_name in ("../evil.png", "/etc/passwd", "..\\evil.png", "..", "."):
            with self.subTest(filename=bad_name):
                with self.assertRaises(HTTPException) as ctx:
                    await chunked.upload_media_chunk(
                        file=_make_upload_file(b"data", bad_name),
                        upload_id=None,
                        chunk_index=0,
                        total_chunks=1,
                        filename=bad_name,
                        current_user=self.mock_user,
                    )
                self.assertEqual(ctx.exception.status_code, 400)

    def test_sanitize_filename_blocks_dot_segments_and_separators(self):
        """sanitize_filename must never return '.', '..', or paths with separators."""
        self.assertEqual(sanitize_filename(".."), "file")
        self.assertEqual(sanitize_filename("."), "file")
        self.assertEqual(sanitize_filename("..."), "file")
        self.assertEqual(sanitize_filename("foo/.."), "file")
        self.assertEqual(sanitize_filename("..\\..\\evil.png"), "evil.png")
        self.assertEqual(sanitize_filename("../../../etc/passwd"), "passwd")
        self.assertEqual(sanitize_filename("my.photo.v2.jpg"), "my.photo.v2.jpg")


if __name__ == "__main__":
    unittest.main()
