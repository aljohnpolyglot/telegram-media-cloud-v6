import json
import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from telethon.errors import MediaInvalidError


class RuntimeConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.old_db = app.DB_PATH
        self.old_config = app.CONFIG_PATH
        self.old_spool = app.spool_root

    def tearDown(self):
        app.DB_PATH = self.old_db
        app.CONFIG_PATH = self.old_config
        app.spool_root = self.old_spool

    def _temporary_runtime(self, root: Path) -> None:
        app.DB_PATH = root / "queue.sqlite3"
        app.CONFIG_PATH = root / "config.json"
        (root / "spool").mkdir()
        app.spool_root = lambda: root / "spool"
        app.init_db()

    def test_safe_stop_then_new_generation_claims_safe_work(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._temporary_runtime(root)
            source = root / "restart.MOV"
            source.write_bytes(b"safe")
            qid = app.queue_insert(
                name=source.name, relative_path=source.name, size=4, modified=None,
                source_type="spool", source_path=str(source), delete_source=False,
                status="staged", stage_path=str(source),
            )
            row = app.queue_get(qid)
            manager = app.TransferManager()
            calls = []
            claimed = []

            def fake_run(run_id, stop_event):
                calls.append(run_id)
                if len(calls) == 1:
                    self.assertTrue(stop_event.wait(2))
                else:
                    claimed.append(app.queue_claim_upload_job([qid]))
                manager._patch_run(run_id, running=False, stop_requested=False, phase="Idle")

            with patch.object(app, "load_config", return_value={"upload_workers": 1}), \
                 patch.object(app, "tg_target_ready", return_value=True), \
                 patch.object(app.compressor_manager, "kick"), \
                 patch.object(manager, "_work_rows", return_value=[row]), \
                 patch.object(manager, "_run", side_effect=fake_run):
                manager.start()
                first_run = manager.snapshot()["run_id"]
                self.assertTrue(manager.stop(first_run))
                manager._thread.join(3)
                self.assertFalse(manager.snapshot()["running"])
                self.assertFalse(manager.snapshot()["stop_requested"])

                manager.start()
                second_run = manager.snapshot()["run_id"]
                manager._thread.join(3)

            self.assertNotEqual(first_run, second_run)
            self.assertEqual(claimed, [True])
            self.assertEqual(app.queue_get(qid)["status"], "uploading")

    def test_stale_stop_run_id_cannot_stop_new_generation(self):
        manager = app.TransferManager()
        manager._state = app.TransferState(run_id="run-b", running=True)
        manager._stop = threading.Event()
        self.assertFalse(manager.stop("run-a"))
        self.assertFalse(manager._stop.is_set())
        self.assertFalse(manager.snapshot()["stop_requested"])

    def test_stop_exits_with_staged_rows_waiting(self):
        manager = app.TransferManager()
        client = unittest.mock.Mock()
        client.connect = unittest.mock.AsyncMock()
        client.disconnect = unittest.mock.AsyncMock()
        client.is_user_authorized = unittest.mock.AsyncMock(return_value=True)
        stop = threading.Event()
        stop.set()
        with patch.object(app, "load_config", return_value={"target_peer_id": 1, "upload_workers": 1}), \
             patch.object(app, "tg_client", return_value=client), \
             patch.object(app, "tg_get_target_entity", new=unittest.mock.AsyncMock(return_value=object())), \
             patch.object(app, "tg_recent_marker_index_async", new=unittest.mock.AsyncMock(return_value={})), \
             patch.object(manager, "_work_rows", return_value=[{"id": "waiting", "status": "staged"}]), \
             patch.object(manager, "_classify_oversize"):
            asyncio.run(asyncio.wait_for(manager._run_async("run", stop), 1))
        client.disconnect.assert_awaited_once()

    def test_ready_uploads_outrank_active_compressor_wait(self):
        manager = app.TransferManager()
        ready = {"id": "small", "status": "staged", "stage_path": "small.MOV"}
        with patch.object(manager, "_eligible_upload_rows", return_value=[ready]), \
             patch.object(app.compressor_manager, "snapshot", return_value={"running": True}):
            self.assertEqual(manager._idle_action({"upload_workers": 1}, set()), "upload")

        with patch.object(manager, "_eligible_upload_rows", return_value=[]), \
             patch.object(app.compressor_manager, "snapshot", return_value={"running": True}):
            self.assertEqual(manager._idle_action({"upload_workers": 1}, set()), "compressor")

    def test_scheduler_groups_large_photo_queue_without_losing_video_order(self):
        manager = app.TransferManager()
        rows = [{"id": "video", "kind": "video"}] + [
            {"id": str(index), "kind": "photo"} for index in range(1001)
        ]
        with patch.object(manager, "_eligible_upload_rows", return_value=rows):
            jobs = manager._build_jobs({"photo_album_size": 10, "upload_mode": "media"}, set(), 200)
        self.assertEqual([row["id"] for row in jobs[0]], ["video"])
        self.assertEqual([len(job) for job in jobs[1:]], [10] * 100 + [1])
        self.assertEqual([row["id"] for job in jobs[1:] for row in job], [str(i) for i in range(1001)])

    def test_upload_progress_combines_concurrent_workers(self):
        manager = app.TransferManager()
        manager._set_worker_progress("a", "first.mp4", 20, 100)
        manager._set_worker_progress("b", "second.mp4", 50, 100)
        state = manager.snapshot()
        self.assertEqual((state["active_workers"], state["current_bytes"], state["current_total"], state["current_pct"]), (2, 70, 200, 35))

    def test_snapshot_estimates_total_progress_speed_and_eta(self):
        manager = app.TransferManager()
        manager._state = app.TransferState(running=True, bytes_uploaded=200, bytes_total=1000, current_bytes=100)
        manager._started_monotonic = 100.0
        with patch.object(app.time, "monotonic", return_value=110.0):
            state = manager.snapshot()
        self.assertEqual(state["overall_pct"], 30.0)
        self.assertEqual(state["bytes_per_second"], 30.0)
        self.assertAlmostEqual(state["eta_seconds"], 700 / 30)

    def test_concurrent_reads_claim_writes_and_settings_save_do_not_lock_or_duplicate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._temporary_runtime(root)
            first = root / "claim.MOV"
            second = root / "verify.MOV"
            first.write_bytes(b"one")
            second.write_bytes(b"two")
            first_id = app.queue_insert(
                name=first.name, relative_path=first.name, size=3, modified=None,
                source_type="spool", source_path=str(first), delete_source=False,
                status="staged", stage_path=str(first),
            )
            second_id = app.queue_insert(
                name=second.name, relative_path=second.name, size=3, modified=None,
                source_type="spool", source_path=str(second), delete_source=False,
                status="staged", stage_path=str(second),
            )
            barrier = threading.Barrier(5)
            errors = []
            claims = []

            def guarded(work):
                try:
                    barrier.wait(3)
                    work()
                except Exception as exc:  # pragma: no cover - assertion reports details
                    errors.append(exc)

            threads = [
                threading.Thread(target=guarded, args=(lambda: claims.append(app.queue_claim_upload_job([first_id])),)),
                threading.Thread(target=guarded, args=(lambda: claims.append(app.queue_claim_upload_job([first_id])),)),
                threading.Thread(target=guarded, args=(lambda: [app.queue_list(False) for _ in range(20)],)),
                threading.Thread(target=guarded, args=(lambda: [app.queue_update(second_id, last_error=f"verify-{i}") for i in range(20)],)),
                threading.Thread(target=guarded, args=(lambda: [app.update_config_values(compress_oversize_videos=True) for _ in range(5)],)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

            self.assertEqual(errors, [])
            self.assertEqual(sorted(claims), [False, True])
            self.assertTrue(app.load_config()["compress_oversize_videos"])

    def test_repeated_unchanged_250_file_scan_has_no_queue_updates(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._temporary_runtime(root)
            now = app.utc_now()
            rows = []
            for index in range(250):
                source = root / "spool" / f"known-{index:03d}.jpg"
                source.write_bytes(b"x")
                stat = source.stat()
                rows.append((
                    f"known-{index}", source.name, source.name, 1, None, "photo", "staged", now, now,
                    "spool", str(source), 0, 0, str(source), 1, None,
                    int(stat.st_mtime_ns), str(getattr(stat, "st_ino", "")), now,
                ))
            with app.db_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany(
                    """INSERT INTO queue(
                    id,relative_path,name,size,modified,kind,status,added_utc,updated_utc,
                    source_type,source_path,delete_source,source_deleted,stage_path,stage_size,stage_sha256,
                    stage_mtime_ns,stage_file_id,staged_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    rows,
                )
                conn.execute("COMMIT")

            with patch.object(app, "queue_add_spool", wraps=app.queue_add_spool) as add_spool:
                scans = [app.spool_clean_scan(settle_seconds=0) for _ in range(3)]
            self.assertTrue(all(scan["already_queued"] == 250 for scan in scans))
            self.assertTrue(all(scan["updated_existing"] == 0 for scan in scans))
            self.assertTrue(all(call.args[0] == [] for call in add_spool.call_args_list))

    def test_spool_accepts_unknown_file_as_exact_document_without_auto_retry_loop(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._temporary_runtime(root)
            source = root / "spool" / "notes.bin"
            source.write_bytes(b"arbitrary bytes")
            temporary = root / "spool" / "unfinished.crdownload"
            temporary.write_bytes(b"incomplete")
            first = app.spool_clean_scan(settle_seconds=0)
            self.assertEqual(first["added"], 1)
            self.assertIsNone(app.record_upload_path({"source_type": "spool", "name": temporary.name, "stage_path": str(temporary)}, {}))
            row = app.queue_list(False)[0]
            self.assertEqual(row["kind"], "other")
            self.assertEqual(row["stage_path"], str(source))
            self.assertTrue(app.telegram_upload_behavior(row, {"upload_mode": "media"})["force_document"])
            self.assertTrue(app.telegram_upload_behavior(row, {"upload_mode": "media"})["lossless_expected"])
            app.queue_update(row["id"], status="upload_error", last_error="Telegram rejected file")
            second = app.spool_clean_scan(settle_seconds=0)
            self.assertEqual(second["updated_existing"], 0)
            self.assertEqual(app.queue_get(row["id"])["status"], "upload_error")

    def test_spool_ignores_premiere_preview_directories(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._temporary_runtime(root)
            preview = root / "spool" / "project" / "Adobe Premiere Pro Video Previews" / "sequence.PRV"
            preview.mkdir(parents=True)
            (preview / "Rendered - cache.mpeg").write_bytes(b"cache")
            original = root / "spool" / "project" / "original.mp4"
            original.write_bytes(b"original")

            scan = app.spool_clean_scan(settle_seconds=0)

            self.assertEqual(scan["added"], 1)
            self.assertEqual(app.queue_list(False)[0]["name"], "original.mp4")

    def test_compression_setting_persists_across_reloads_and_restart_style_read(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app.CONFIG_PATH = root / "config.json"
            app.update_config_values(compress_oversize_videos=True)
            self.assertTrue(all(app.load_config()["compress_oversize_videos"] for _ in range(5)))
            on_disk = json.loads(app.CONFIG_PATH.read_text(encoding="utf-8"))
            self.assertTrue(on_disk["compress_oversize_videos"])

    def test_frontend_polling_preserves_controls_while_setting_save_is_pending(self):
        source = (Path(app.APP_ROOT) / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("const preserveLocalControls = state.settingsSaving", source)
        self.assertIn("if (!preserveLocalControls)", source)
        self.assertIn("await api('/api/settings/pipeline'", source)
        self.assertIn("const confirmed = await api('/api/settings/pipeline')", source)

    def test_retry_rearms_skipped_oversize_after_compression_enabled(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._temporary_runtime(root)
            source = root / "IMG_2750.MOV"
            source.write_bytes(b"oversize")
            qid = app.queue_insert(
                name=source.name, relative_path=source.name, size=8, modified=None,
                source_type="spool", source_path=str(source), delete_source=False,
                status="skipped_oversize", stage_path=str(source),
            )
            app.update_config_values(compress_oversize_videos=True)
            with patch.object(app.compressor_manager, "kick"), \
                 patch.object(app.transfer_manager, "start_if_idle", return_value=False):
                response = app.app.test_client().post(
                    "/api/queue/retry-upload", headers={"X-Bridge-Token": app.APP_TOKEN}, json={"ids": [qid]},
                )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(app.queue_get(qid)["status"], "staged")
            self.assertIsNone(app.queue_get(qid)["compression_status"])

    def test_space_compression_error_rearms_after_sweeper_recovers_enough_space(self):
        manager = app.CompressorManager()
        cfg = {"telegram_limit_mib": 2000}
        row = {
            "id": "oversize", "name": "oversize.mov", "kind": "video", "status": "compression_error",
            "stage_path": "D:/spool/oversize.mov", "stage_size": 3_000_000_000,
            "last_error": "Error submitting a packet to the muxer: No space left on device",
        }
        required = app.compression_working_space_bytes(cfg)
        with patch.object(app, "queue_list", return_value=[row]), \
             patch.object(app, "storage_info", return_value={"free": required - 1}), \
             patch.object(app, "queue_update") as update:
            self.assertIsNone(manager._next_candidate(cfg))
            update.assert_not_called()

        with patch.object(app, "queue_list", return_value=[row]), \
             patch.object(app, "storage_info", return_value={"free": required}), \
             patch.object(app, "queue_update") as update:
            candidate = manager._next_candidate(cfg)
        self.assertEqual(candidate["status"], "staged")
        update.assert_called_once_with("oversize", status="staged", compression_status=None, last_error=None)

    def test_non_space_compression_error_still_requires_manual_retry(self):
        manager = app.CompressorManager()
        cfg = {"telegram_limit_mib": 2000}
        row = {
            "id": "broken", "name": "broken.mov", "kind": "video", "status": "compression_error",
            "stage_path": "D:/spool/broken.mov", "stage_size": 3_000_000_000,
            "last_error": "Could not read video duration for compression.",
        }
        with patch.object(app, "queue_list", return_value=[row]), \
             patch.object(app, "storage_info", return_value={"free": 10_000_000_000}), \
             patch.object(app, "queue_update") as update:
            self.assertIsNone(manager._next_candidate(cfg))
            update.assert_not_called()

    def test_disconnected_upload_reconnects_and_refreshes_markers_before_retry(self):
        manager = app.TransferManager()
        client = unittest.mock.Mock()
        client.is_connected.side_effect = [False, False]
        client.connect = unittest.mock.AsyncMock()
        row = {"id": "recover-me", "name": "recover.MOV", "kind": "video"}
        sent = {"message_id": 42, "remote_size": 4, "remote_name": "recover.MOV", "upload_mode": "media"}

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "recover.MOV"
            path.write_bytes(b"safe")
            with patch.object(app, "load_config", return_value={}), \
                 patch.object(app, "queue_get", return_value=row), \
                 patch.object(app, "record_upload_path", return_value=path), \
                 patch.object(app, "queue_update"), \
                 patch.object(app, "tg_recent_marker_index_async", new=unittest.mock.AsyncMock(return_value={"recover-me": object()})) as markers, \
                 patch.object(app, "tg_send_records_async", new=unittest.mock.AsyncMock(side_effect=[ConnectionError("Cannot send requests while disconnected"), [sent]])) as send:
                verify_q = asyncio.Queue()
                asyncio.run(manager._upload_job(client, object(), [row], {}, verify_q, threading.Event(), None, asyncio.Lock()))

            client.connect.assert_awaited_once()
            markers.assert_awaited_once()
            self.assertEqual(send.await_count, 2)
            self.assertEqual(verify_q.qsize(), 1)

    def test_rejected_album_retries_photos_individually(self):
        manager = app.TransferManager()
        rows = [{"id": str(i), "name": f"photo-{i}.jpg", "kind": "photo", "status": "uploading"} for i in range(3)]
        client = unittest.mock.Mock()
        client.is_connected.return_value = True
        updates = []

        async def send(_client, _entity, batch, _paths, progress, _stop, _markers):
            if len(batch) > 1 or batch[0]["id"] == "1":
                raise MediaInvalidError(None)
            progress(4, 4)
            return [{"message_id": int(batch[0]["id"]) + 10, "remote_size": 4, "upload_mode": "media"}]

        with tempfile.TemporaryDirectory() as td:
            paths = []
            for row in rows:
                path = Path(td) / row["name"]
                path.write_bytes(b"safe")
                paths.append(path)
            with patch.object(app, "load_config", return_value={}), \
                 patch.object(app, "queue_get", side_effect=lambda qid: next(r for r in rows if r["id"] == qid)), \
                 patch.object(app, "record_upload_path", side_effect=lambda row, cfg: paths[int(row["id"])]), \
                 patch.object(app, "queue_update", side_effect=lambda qid, **fields: updates.append((qid, fields))), \
                 patch.object(app, "tg_recent_marker_index_async", new=unittest.mock.AsyncMock(return_value={})), \
                 patch.object(app, "tg_send_records_async", side_effect=send):
                verify_q = asyncio.Queue()
                asyncio.run(manager._upload_job(client, object(), rows, {}, verify_q, threading.Event(), None, asyncio.Lock()))

        self.assertEqual([verify_q.get_nowait() for _ in range(verify_q.qsize())], ["0", "2"])
        self.assertEqual([(qid, fields["status"]) for qid, fields in updates],
                         [("0", "uploaded_pending_verify"), ("1", "upload_error"), ("2", "uploaded_pending_verify")])


if __name__ == "__main__":
    unittest.main()
