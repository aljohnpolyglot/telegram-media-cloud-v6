import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class VideoMetadataTests(unittest.TestCase):
    def test_photo_caption_uses_local_timestamp_instead_of_filename(self):
        record = {
            "id": "5e547958-f8dd-4ffc-9a52-72f818d71561",
            "name": "IMG_6473.JPG",
            "kind": "photo",
            "modified": "2026-04-28T02:23:55+00:00",
        }
        caption = app.telegram_photo_caption(record, {"include_recording_datetime_caption": True})
        self.assertIn("Taken: April 28, 2026", caption)
        self.assertNotIn("IMG_6473.JPG", caption)
        self.assertIn("media-cloud:5e547958-f8dd-4ffc-9a52-72f818d71561", caption)

    def test_telethon_receives_filename_attribute_without_renaming_path(self):
        class FakeFile:
            size = 5
            name = "2026-08-20 19-42-31 - IMG_5776.MOV"

        class FakeMessage:
            id = 123
            media = object()
            file = FakeFile()

        class FakeClient:
            def __init__(self):
                self.kwargs = None

            async def send_file(self, _entity, _file, **kwargs):
                self.kwargs = kwargs
                return FakeMessage()

        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "IMG_5776.MOV"
            source.write_bytes(b"video")
            record = {
                "id": "e" * 32,
                "name": source.name,
                "kind": "video",
                "stage_path": str(source),
                "recorded_at": "2026-08-20T19:42:31+08:00",
                "recorded_at_is_fallback": 0,
            }
            client = FakeClient()
            cfg = {"upload_mode": "media", "human_readable_video_filenames": True, "include_recording_datetime_caption": True}
            with patch.object(app, "load_config", return_value=cfg):
                result = asyncio.run(app.tg_send_records_async(client, object(), [record], [source], lambda *_: None, lambda: False, {}))
            self.assertEqual(source.name, "IMG_5776.MOV")
            self.assertEqual(client.kwargs["attributes"][0].file_name, "2026-08-20 19-42-31 - IMG_5776.MOV")
            self.assertIn("Original: IMG_5776.MOV", client.kwargs["caption"])
            self.assertEqual(result[0]["message_id"], 123)

    def test_quicktime_creation_date_has_priority_and_preserves_offset(self):
        payload = {
            "format": {
                "duration": "12.5",
                "tags": {
                    "creation_time": "2020-01-01T01:02:03Z",
                    "com.apple.quicktime.creationdate": "2026-08-20T19:42:31+08:00",
                },
            },
            "streams": [{"codec_type": "video", "width": 1920, "height": 1080, "codec_name": "h264", "duration": "12.5", "tags": {}}],
        }
        completed = type("Completed", (), {"returncode": 0, "stdout": __import__("json").dumps(payload), "stderr": ""})()
        with patch.object(app, "_ffprobe_exe", return_value="ffprobe"), patch.object(app.subprocess, "run", return_value=completed):
            result = app._probe_video_metadata(Path("IMG_5776.MOV"))
        self.assertEqual(result["recorded_at"], "2026-08-20T19:42:31+08:00")
        self.assertEqual(result["recorded_at_source"], "com.apple.quicktime.creationdate")
        self.assertFalse(result["recorded_at_is_fallback"])
        self.assertEqual(result["duration_seconds"], 12.5)

    def test_mp4_creation_time_generates_safe_name_and_caption(self):
        record = {
            "id": "a" * 32,
            "name": "video_2025-12-09_19-12-37.mp4",
            "kind": "video",
            "recorded_at": "2025-12-09T03:14:08+08:00",
            "recorded_at_source": "creation_time",
            "recorded_at_is_fallback": 0,
        }
        cfg = {"human_readable_video_filenames": True, "include_recording_datetime_caption": True}
        name = app.telegram_display_filename(record, cfg=cfg)
        caption = app.telegram_video_caption(record, name, cfg)
        self.assertEqual(name, "2025-12-09 03-14-08 - video_2025-12-09_19-12-37.mp4")
        self.assertIn("Recorded: December 9, 2025 · 3:14:08 AM", caption)
        self.assertIn("Timezone: +08:00", caption)
        self.assertIn("Original: video_2025-12-09_19-12-37.mp4", caption)

    def test_filesystem_fallback_is_explicit(self):
        record = {
            "id": "b" * 32,
            "name": "IMG_5776.MOV",
            "kind": "video",
            "recorded_at": "2026-08-20T19:42:31+08:00",
            "recorded_at_source": "filesystem.mtime",
            "recorded_at_is_fallback": 1,
        }
        cfg = {"human_readable_video_filenames": True, "include_recording_datetime_caption": True}
        name = app.telegram_display_filename(record, cfg=cfg)
        caption = app.telegram_video_caption(record, name, cfg)
        self.assertIn("Date: August 20, 2026 · 7:42:31 PM", caption)
        self.assertIn("Source: filesystem date — embedded recording time unavailable", caption)
        self.assertIn("Original: IMG_5776.MOV", caption)

    def test_compressed_derivative_keeps_original_identity_but_uses_mp4_extension(self):
        record = {
            "id": "c" * 32,
            "name": "IMG_2750.MOV",
            "kind": "video",
            "recorded_at": "2026-08-20T19:42:31+08:00",
            "recorded_at_is_fallback": 0,
            "compressed_path": "C:/Work/compressed/abc123.mp4",
        }
        compressed = Path("C:/Work/compressed/abc123.mp4")
        cfg = {"human_readable_video_filenames": True, "include_recording_datetime_caption": True}
        name = app.telegram_display_filename(record, path=compressed, cfg=cfg)
        caption = app.telegram_video_caption(record, name, cfg, compressed)
        self.assertEqual(name, "2026-08-20 19-42-31 - IMG_2750.mp4")
        self.assertIn("Original: IMG_2750.MOV", caption)
        self.assertIn("Compressed for Telegram", caption)

    def test_existing_queue_row_is_lazy_cached_once(self):
        old_db = app.DB_PATH
        try:
            with tempfile.TemporaryDirectory() as td:
                app.DB_PATH = Path(td) / "queue.sqlite3"
                app.init_db()
                source = Path(td) / "IMG_5776.MOV"
                source.write_bytes(b"video")
                qid = app.queue_insert(
                    name=source.name, relative_path=source.name, size=source.stat().st_size,
                    modified="2026-08-20T19:42:31+08:00", source_type="spool", source_path=str(source),
                    delete_source=False, status="staged", stage_path=str(source),
                )
                self.assertIsNotNone(qid)
                fake_probe = {
                    "recorded_at": "2026-08-20T19:42:31+08:00",
                    "recorded_at_source": "com.apple.quicktime.creationdate",
                    "recorded_at_is_fallback": False,
                    "duration_seconds": 8.0,
                    "width": 1920,
                    "height": 1080,
                    "codec": "h264",
                }
                with patch.object(app, "_probe_video_metadata", return_value=fake_probe) as probe:
                    first = app.ensure_video_metadata(qid, app.queue_get(qid), source)
                    second = app.ensure_video_metadata(qid, first, source)
                    source.write_bytes(b"video2")
                    app.ensure_video_metadata(qid, app.queue_get(qid), source)
                self.assertEqual(probe.call_count, 2)
                self.assertEqual(second["recorded_at_source"], "com.apple.quicktime.creationdate")
                self.assertEqual(second["telegram_display_name"], "2026-08-20 19-42-31 - IMG_5776.MOV")
        finally:
            app.DB_PATH = old_db

    def test_upload_path_never_changes_source_name(self):
        record = {
            "id": "d" * 32,
            "name": "IMG_5776.MOV",
            "kind": "video",
            "stage_path": r"D:\TelegramMediaCloud\Spool\foo\IMG_5776.MOV",
            "stage_size": 1,
        }
        self.assertEqual(app.telegram_display_filename(record | {"recorded_at": "2026-08-20T19:42:31+08:00"}), "2026-08-20 19-42-31 - IMG_5776.MOV")
        self.assertEqual(Path(record["stage_path"]).name, "IMG_5776.MOV")

    def test_spool_rescan_starts_pipeline_for_existing_eligible_queue(self):
        scan = {"media_seen": 63, "bytes_seen": 7_600_000_000, "added": 0, "already_queued": 63, "already_uploaded": 0, "folders": 1, "elapsed_ms": 2}
        with patch.object(app, "spool_clean_scan", return_value=scan), \
             patch.object(app, "queue_upload_eligible_count", return_value=63), \
             patch.object(app.compressor_manager, "kick"), \
             patch.object(app.transfer_manager, "snapshot", return_value={"running": False}), \
             patch.object(app.transfer_manager, "start_if_idle", return_value=True) as start:
            response = app.app.test_client().post(
                "/api/spool/clean", headers={"X-Bridge-Token": app.APP_TOKEN}, json={"start_upload": True}
            )
        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["eligible_queued"], 63)
        self.assertTrue(payload["transfer_started"])
        self.assertIn("63 files are already queued", payload["transfer_note"])
        start.assert_called_once()

    def test_spool_scan_only_reports_existing_queue_without_starting(self):
        scan = {"media_seen": 63, "bytes_seen": 7_600_000_000, "added": 0, "already_queued": 63, "already_uploaded": 0, "folders": 1, "elapsed_ms": 2}
        with patch.object(app, "spool_clean_scan", return_value=scan), \
             patch.object(app, "queue_upload_eligible_count", return_value=63), \
             patch.object(app.transfer_manager, "snapshot", return_value={"running": False}), \
             patch.object(app.transfer_manager, "start_if_idle", return_value=True) as start:
            response = app.app.test_client().post(
                "/api/spool/clean", headers={"X-Bridge-Token": app.APP_TOKEN}, json={"start_upload": False}
            )
        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["transfer_note"], "No new media discovered. 63 files are waiting for Telegram.")
        start.assert_not_called()

    def test_stable_spool_file_reconciles_same_row_after_size_mismatch(self):
        old_db = app.DB_PATH
        old_spool = app.spool_root
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                app.DB_PATH = root / "queue.sqlite3"
                (root / "spool").mkdir()
                app.spool_root = lambda: root / "spool"
                app.init_db()
                source = root / "spool" / "IMG_2442.MOV"
                source.write_bytes(b"final-size")
                qid = app.queue_insert(
                    name=source.name, relative_path=source.name, size=3,
                    modified="2026-08-20T19:42:31+08:00", source_type="spool", source_path=str(source),
                    delete_source=False, status="upload_error", stage_path=str(source),
                )
                app.queue_update(qid, stage_size=3)
                with patch.object(app, "ensure_video_metadata"):
                    result = app.spool_clean_scan(settle_seconds=0)
                row = app.queue_get(qid)
                self.assertEqual(result["added"], 0)
                self.assertEqual(result["updated_existing"], 1)
                self.assertEqual(row["id"], qid)
                self.assertEqual(row["status"], "staged")
                self.assertEqual(row["size"], len(b"final-size"))
                self.assertIn(qid, {str(x["id"]) for x in app.queue_list(False) if app.record_upload_path(x)})
        finally:
            app.DB_PATH = old_db
            app.spool_root = old_spool

    def test_old_attempted_id_cannot_suppress_current_safe_row(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "IMG_2443.MOV"
            source.write_bytes(b"safe")
            row = {"id": "attempted", "status": "staged", "kind": "video", "stage_path": str(source), "stage_size": 4}
            manager = app.TransferManager()
            cfg = {"telegram_limit_mib": 2000, "compress_oversize_videos": False}
            # The method reads the durable queue, so supply the current row state directly.
            with patch.object(app, "queue_list", return_value=[row]):
                rows = manager._eligible_upload_rows(cfg, {"attempted"})
            self.assertEqual([x["id"] for x in rows], ["attempted"])

    def test_new_transfer_manager_reads_safe_rows_after_restart(self):
        old_db = app.DB_PATH
        try:
            with tempfile.TemporaryDirectory() as td:
                app.DB_PATH = Path(td) / "queue.sqlite3"
                app.init_db()
                source = Path(td) / "IMG_2444.MOV"
                source.write_bytes(b"safe")
                qid = app.queue_insert(
                    name=source.name, relative_path=source.name, size=4,
                    modified=None, source_type="spool", source_path=str(source),
                    delete_source=False, status="staged", stage_path=str(source),
                )
                self.assertEqual([x["id"] for x in app.TransferManager()._work_rows()], [qid])
        finally:
            app.DB_PATH = old_db

    def test_oversize_video_is_skipped_without_poisoning_smaller_candidates(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            big = root / "IMG_2750.MOV"
            small1 = root / "small-1.MOV"
            small2 = root / "small-2.MOV"
            big.write_bytes(b"x" * 327)
            small1.write_bytes(b"x" * 100)
            small2.write_bytes(b"x" * 25)
            rows = [
                {"id": "big", "status": "staged", "kind": "video", "stage_path": str(big), "stage_size": 327},
                {"id": "small1", "status": "staged", "kind": "video", "stage_path": str(small1), "stage_size": 100},
                {"id": "small2", "status": "staged", "kind": "video", "stage_path": str(small2), "stage_size": 25},
            ]
            updated = []
            manager = app.TransferManager()
            cfg = {"telegram_limit_mib": 2000, "compress_oversize_videos": False}
            with patch.object(app, "queue_list", return_value=rows), \
                 patch.object(app, "telegram_limit_bytes", return_value=200), \
                 patch.object(app, "queue_update", side_effect=lambda qid, **fields: updated.append((qid, fields))):
                manager._classify_oversize(cfg)
                eligible = manager._eligible_upload_rows(cfg, set())
            self.assertEqual([x[0] for x in updated], ["big"])
            self.assertEqual(updated[0][1]["status"], "skipped_oversize")
            self.assertEqual({x["id"] for x in eligible}, {"small1", "small2"})


if __name__ == "__main__":
    unittest.main()
