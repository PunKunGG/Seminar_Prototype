import os
import io
import sys
import tempfile
import types
import threading
import uuid
from contextlib import closing
import unittest
from datetime import datetime, timezone
from dataclasses import replace
from unittest.mock import patch


PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_DIR = os.path.join(PROJECT_ROOT, "backend")
SITE_PACKAGES = os.path.join(PROJECT_ROOT, "venv", "Lib", "site-packages")
for directory in (SITE_PACKAGES, BACKEND_DIR):
    if directory not in sys.path:
        sys.path.insert(0, directory)


class SessionApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        import app_config

        original_config = app_config.CONFIG
        original_modules = {
            name: sys.modules.get(name)
            for name in ("server", "behavior_analyzer", "cv2")
        }

        def restore_module_state():
            app_config.CONFIG = original_config
            for name, module in original_modules.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module

        cls.addClassCleanup(restore_module_state)
        # The API fixture needs its own server, even if another test imported it.
        sys.modules.pop("server", None)
        app_config.CONFIG = app_config.load_config(cls.directory.name, {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "sb_secret_ignored_in_local_mode",
            "CLASSMOOD_DATABASE_PATH": os.path.join(cls.directory.name, "data", "db.sqlite"),
        })
        analyzer = types.ModuleType("behavior_analyzer")
        analyzer.PERSON_DETECTION_CONFIDENCE = 0.5
        analyzer.POSE_IMAGE_SIZE = 640
        analyzer.KP_CONF_THRESHOLD = 0.4
        analyzer.analyze_frame = lambda *args, **kwargs: {}
        analyzer.detect_context_objects = lambda *args, **kwargs: []
        analyzer.get_behavior_measurement_criteria = lambda *args: []
        analyzer.get_behavior_label_en = lambda value: value
        analyzer.get_behavior_label_th = lambda value: value
        sys.modules["behavior_analyzer"] = analyzer
        sys.modules["cv2"] = types.ModuleType("cv2")
        import server

        cls.server = server
        cls.client = server.app.test_client()
        for session_id, owner_id in (("owned", "teacher-a"), ("foreign", "teacher-b")):
            server.session_database.upsert_session(
                session_id,
                name=session_id,
                owner_id=owner_id,
                room_name="Lab 9226",
                course_name="AI",
                source_type="video",
                source_label="clip.mp4",
                recording_started_at="2026-09-20T10:34:00+07:00",
            )
            server.session_database.finish_session(session_id, duration_seconds=600)

    def setUp(self):
        self._seed_browser_login(self.client, "teacher-a")

    def _seed_browser_login(self, client, owner):
        login_id = str(uuid.uuid4())
        self.server.session_database.update_login_session(
            login_id, owner, self.server._auth_clock(), allow_create=True,
        )
        with client.session_transaction() as browser_session:
            browser_session["auth_user"] = {"id": owner, "email": "teacher@example.com"}
            browser_session["login_session_id"] = login_id

    def test_history_lists_only_owned_rounds(self):
        response = self.client.get("/api/sessions")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.json["sessions"]],
            ["owned"],
        )

    def test_idle_login_boundary_activity_cookie_exchange_and_restart(self):
        from session_database import LOGIN_IDLE_SECONDS, SessionDatabase

        server = self.server
        browser = server.app.test_client()
        second = server.app.test_client()
        a, b, fresh = (str(uuid.uuid4()) for _ in range(3))
        start = 2_000_000_000
        owner = {"id": "teacher-a", "email": "teacher@example.com"}
        proof = {"a": (owner, a, start), "b": (owner, b, start), "fresh": (owner, fresh, start + LOGIN_IDLE_SECONDS)}
        workers = {("owned", 1): {"active": True}}

        def exchange(client, token):
            return client.post("/api/auth/session", headers={"Authorization": f"Bearer {token}"})

        with (patch.object(server, "_auth_clock", return_value=start) as clock,
              patch.object(server.supabase_auth, "verify_login_session", side_effect=proof.__getitem__),
              patch.object(server, "source_states", workers),
              patch.object(server, "_stop_capture") as stop):
            self.assertEqual(exchange(browser, "a").status_code, 200)
            self.assertEqual(exchange(second, "b").status_code, 200)
            clock.return_value = start + 59
            for origin in (None, "null", "http://other.invalid", "http://localhost:1234"):
                headers = {} if origin is None else {"Origin": origin}
                self.assertEqual(second.post("/api/auth/activity", headers=headers).status_code, 403)
            headers = {"Origin": "http://localhost"}
            self.assertEqual(browser.post("/api/auth/activity", headers=headers).json["idle_expires_at"], start + LOGIN_IDLE_SECONDS)
            clock.return_value = start + 60
            self.assertEqual(browser.post("/api/auth/activity", headers=headers).json["idle_expires_at"], start + LOGIN_IDLE_SECONDS + 60)

            clock.return_value = start + 56 * 60
            self.assertEqual(browser.get("/api/auth/me", headers={"X-ClassMood-Login": b}).status_code, 401)
            browser.delete_cookie("classmood_session")
            self.assertEqual(browser.get("/api/auth/me").json["code"], "AUTH_REQUIRED")
            self.assertEqual(exchange(browser, "a").status_code, 200)

            clock.return_value = start + LOGIN_IDLE_SECONDS - 1
            self.assertEqual(second.get("/api/sessions").status_code, 200)
            self.assertEqual(exchange(second, "b").status_code, 200)
            clock.return_value += 1
            # Reopening SQLite simulates the persistence side of a Flask restart.
            with patch.object(server, "session_database", SessionDatabase(server.session_database.path)):
                for path in ("/api/auth/me", "/api/export/owned", "/api/sessions/owned/video",
                             "/api/evidence/owned/image.jpg", "/api/stream/owned/1"):
                    denied = second.get(path)
                    self.assertEqual((denied.status_code, denied.json["code"]), (401, "AUTH_IDLE_EXPIRED"))
                self.assertEqual(second.post("/api/auth/activity", headers=headers).json["code"], "AUTH_IDLE_EXPIRED")
                self.assertEqual(exchange(second, "b").json["code"], "AUTH_IDLE_EXPIRED")
                self.assertEqual(browser.get("/api/export/owned").status_code, 200)
                self.assertEqual(exchange(second, "fresh").status_code, 200)
                self.assertEqual(second.get("/api/export/owned").status_code, 200)
                self.assertEqual(second.get("/api/export/foreign").status_code, 404)
            stop.assert_not_called()
            self.assertTrue(workers[("owned", 1)]["active"])

    def test_fresh_password_and_revoked_identity_cannot_be_replayed(self):
        from auth_service import AuthServiceUnavailable

        server = self.server
        start = 2_000_000_000
        owner = {"id": "teacher-a"}
        proof = {str(age): (owner, str(uuid.uuid4()), None if age is None else start - age)
                 for age in (-1, 0, 299, 300, 301, None)}

        def verify(token):
            if token == "offline":
                raise AuthServiceUnavailable()
            return proof[token]

        def exchange(client, token):
            return client.post("/api/auth/session", headers={"Authorization": f"Bearer {token}"})

        with (patch.object(server, "_auth_clock", return_value=start),
              patch.object(server.supabase_auth, "verify_login_session", side_effect=verify)):
            for token, expected in (("-1", 401), ("301", 401), ("None", 401), ("299", 200), ("300", 200), ("offline", 503)):
                with self.subTest(token=token):
                    self.assertEqual(exchange(server.app.test_client(), token).status_code, expected)
            browser = server.app.test_client()
            self.assertEqual(exchange(browser, "0").status_code, 200)
            cookie = browser.get_cookie("classmood_session").value
            self.assertEqual(browser.post("/api/auth/logout", headers={"Origin": "http://other.invalid"}).status_code, 403)
            self.assertEqual(browser.get("/api/auth/me").status_code, 200)
            self.assertEqual(browser.post("/api/auth/logout").status_code, 200)
            browser.set_cookie("classmood_session", cookie)
            self.assertEqual(browser.get("/api/sessions").json["code"], "AUTH_REAUTH_REQUIRED")
            self.assertEqual(exchange(browser, "0").json["code"], "AUTH_REAUTH_REQUIRED")

    def test_legacy_cookie_cannot_skip_login_session_check(self):
        browser = self.server.app.test_client()
        with browser.session_transaction() as cookie:
            cookie["auth_user"] = {"id": "teacher-a"}
        self.assertEqual(browser.get("/api/sessions").status_code, 401)

    def test_open_mjpeg_stops_sending_frames_after_idle_expiry_without_stopping_capture(self):
        from session_database import LOGIN_IDLE_SECONDS

        server = self.server
        browser = server.app.test_client()
        start = 2_000_000_000
        closed = []

        def frames(*_args):
            try:
                yield b"before expiry"
                yield b"after expiry"
            finally:
                closed.append(True)

        with (patch.object(server, "_auth_clock", return_value=start) as clock,
              patch.object(server.time, "monotonic", side_effect=(100, 106)),
              patch.object(server, "_gen_mjpeg", side_effect=frames),
              patch.object(server, "_stop_capture") as stop):
            self._seed_browser_login(browser, "teacher-a")
            clock.return_value = start + LOGIN_IDLE_SECONDS - 1
            response = browser.get("/api/stream/owned/1", buffered=False)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(next(response.response), b"before expiry")
            clock.return_value += 1
            self.assertEqual(list(response.response), [])
            response.close()
            self.assertEqual(closed, [True])
            stop.assert_not_called()

    def test_report_is_available_without_downloading_and_foreign_report_is_hidden(self):
        own = self.client.get("/api/export/owned")
        foreign = self.client.get("/api/export/foreign")

        self.assertEqual(own.status_code, 200)
        self.assertEqual(own.json["tracking"]["session"]["name"], "owned")
        self.assertEqual(foreign.status_code, 404)

    def test_report_export_time_preserves_the_generation_instant(self):
        generated_at = datetime(2026, 10, 7, 3, 0, 0, tzinfo=timezone.utc)
        with patch.object(self.server, "datetime") as clock:
            clock.now.return_value = generated_at
            response = self.client.get("/api/export/owned")

        self.assertEqual(response.status_code, 200)
        exported_at = datetime.fromisoformat(response.json["export_time"])
        self.assertIsNotNone(exported_at.tzinfo)
        self.assertEqual(exported_at, generated_at)
        clock.now.assert_called_once_with(timezone.utc)

    def test_new_report_and_history_use_qualified_time_but_keep_raw_people(self):
        from person_tracking import SessionTracker
        from report_qualification import REPORT_POLICY

        database = self.server.session_database
        session_id = "new-policy-test"
        database.upsert_session(session_id, name="Qualified", owner_id="teacher-a",
                                room_name="Lab", course_name="AI", source_type="video",
                                source_label="clip.mp4", report_policy=REPORT_POLICY)
        self.addCleanup(lambda: self._delete_test_session(session_id))
        tracker = SessionTracker(record_observed_segments=True, observation_step_seconds=1,
                                 max_observation_gap_seconds=2)
        for timestamp in range(61):
            tracker.update([{"bbox": [0, 0, 100, 200], "behavior": "attentive"}], timestamp=timestamp)
        tracker.update([], timestamp=61)
        for timestamp in range(62, 72):
            tracker.update([{"bbox": [0, 0, 100, 200], "behavior": "attentive"}], timestamp=timestamp)
        database.sync_tracking(session_id, tracker.persistence_snapshot())
        history = [{"total_people": 11, "attention_rate": 70}, {"total_people": 3, "attention_rate": 30}]
        with patch.dict(self.server.stats_history, {session_id: history}):
            report = self.client.get(f"/api/export/{session_id}").json
            with (
                patch.object(database, "tracking_report", side_effect=AssertionError("History must not build full reports")),
                patch.object(database, "qualified_attention_rates", wraps=database.qualified_attention_rates) as aggregate,
            ):
                response = self.client.get("/api/sessions")
            self.assertEqual(response.status_code, 200)
            aggregate.assert_called_once_with("teacher-a")
            item = next(item for item in response.json["sessions"] if item["id"] == session_id)
        self.assertEqual(report["report_policy"], REPORT_POLICY)
        self.assertEqual(report["raw_summary"]["avg_attention_rate"], 50)
        self.assertEqual(report["summary"]["report_total_people"], 11)
        self.assertEqual(report["qualified_analysis"]["summary"]["qualified_seconds"], 60)
        self.assertEqual(report["summary"]["avg_attention_rate"], 100)
        self.assertEqual(item["avg_attention_rate"], 100)
        self.assertEqual(len(report["tracking"]["events"]), 2)
        self.assertEqual(len(report["qualified_analysis"]["events"]), 1)
        self.assertNotIn("report_policy", self.client.get("/api/export/owned").json)

    def _delete_test_session(self, session_id):
        with self.server.session_database._connection() as connection:
            connection.execute("DELETE FROM class_sessions WHERE id = ?", (session_id,))

    def test_history_fetches_qualified_rates_once_for_multiple_rounds(self):
        from report_qualification import REPORT_POLICY

        database = self.server.session_database
        histories = {}
        for index in range(3):
            session_id = f"batch-policy-{index}"
            database.upsert_session(session_id, name=session_id, owner_id="teacher-a",
                                    room_name="Lab", course_name="AI", source_type="video",
                                    source_label="clip.mp4", report_policy=REPORT_POLICY)
            self.addCleanup(self._delete_test_session, session_id)
            histories[session_id] = [{"total_people": 1, "attention_rate": 70}]
        with (
            patch.dict(self.server.stats_history, histories),
            patch.object(database, "tracking_report", side_effect=AssertionError("History must not build full reports")),
            patch.object(database, "qualified_attention_rates", wraps=database.qualified_attention_rates) as aggregate,
        ):
            response = self.client.get("/api/sessions")
        self.assertEqual(response.status_code, 200)
        aggregate.assert_called_once_with("teacher-a")
        returned = {item["id"]: item for item in response.json["sessions"]}
        for session_id in histories:
            self.assertIsNone(returned[session_id]["avg_attention_rate"])
            self.assertEqual(returned[session_id]["report_total_people"], 1)

    def test_history_keeps_persisted_qualified_rates_without_in_memory_observations(self):
        from person_tracking import SessionTracker
        from report_qualification import REPORT_POLICY
        from session_database import SessionDatabase

        database = self.server.session_database
        expected = {}
        for behavior, seconds, rate in (("attentive", 20, None), ("attentive", 30, 100), ("standing", 30, 0)):
            session_id = f"persisted-{behavior}-{seconds}"
            database.upsert_session(session_id, name=session_id, owner_id="teacher-a",
                                    room_name="Lab", course_name="AI", source_type="video",
                                    source_label="clip.mp4", report_policy=REPORT_POLICY)
            self.addCleanup(self._delete_test_session, session_id)
            tracker = SessionTracker(record_observed_segments=True, observation_step_seconds=1,
                                     max_observation_gap_seconds=2)
            for timestamp in range(seconds + 1):
                tracker.update([{"bbox": [0, 0, 100, 200], "behavior": behavior}], timestamp=timestamp)
            database.sync_tracking(session_id, tracker.persistence_snapshot())
            database.finish_session(session_id, duration_seconds=seconds)
            expected[session_id] = rate

        restarted_database = SessionDatabase(database.path)
        unavailable_archive = types.SimpleNamespace(list_sessions=lambda owner: (
            (_ for _ in ()).throw(self.server.ArchiveError("offline"))
        ))
        for archive in (None, unavailable_archive):
            with (
                self.subTest(archive_enabled=archive is not None),
                patch.object(self.server, "session_database", restarted_database),
                patch.object(self.server, "supabase_archive", archive),
                patch.dict(self.server.stats_history, {}, clear=True),
                patch.object(restarted_database, "tracking_report", side_effect=AssertionError("History must not build full reports")),
                patch.object(restarted_database, "qualified_attention_rates", wraps=restarted_database.qualified_attention_rates) as aggregate,
            ):
                response = self.client.get("/api/sessions")
                self.assertEqual(response.status_code, 200)
                aggregate.assert_called_once_with("teacher-a")
                returned = {item["id"]: item for item in response.json["sessions"]}
                for session_id, rate in expected.items():
                    self.assertEqual(returned[session_id]["avg_attention_rate"], rate)
                    self.assertIsNone(returned[session_id]["report_total_people"])
                self.assertIsNone(returned["owned"]["avg_attention_rate"])
                self.assertNotIn("foreign", returned)

    def test_tracker_factory_enables_new_policy_only_for_new_rounds(self):
        from report_qualification import REPORT_POLICY

        for processing_mode in ("realtime", "sampled"):
            for new_policy in (False, True):
                with self.subTest(mode=processing_mode, new_policy=new_policy):
                    metadata = {"processing_mode": processing_mode, "report_policy": REPORT_POLICY if new_policy else None}
                    tracker = self.server._new_session_tracker(metadata)
                    self.assertEqual(tracker.persistent_positions, new_policy)
                    self.assertEqual(tracker.record_observed_segments, new_policy)

    def test_history_metrics_use_whole_round_not_final_frame(self):
        history = [
            {"total_people": 11, "attention_rate": 80},
            {"total_people": 3, "attention_rate": 60},
        ]
        with patch.dict(self.server.stats_history, {"owned": history}):
            item = self.client.get("/api/sessions").json["sessions"][0]
        self.assertEqual(item["report_total_people"], 11)
        self.assertEqual(item["avg_attention_rate"], 70)

    def test_history_without_observations_has_no_measurements(self):
        with patch.dict(self.server.stats_history, {"owned": []}):
            item = self.client.get("/api/sessions").json["sessions"][0]
        self.assertIsNone(item["report_total_people"])
        self.assertIsNone(item["avg_attention_rate"])

    def test_history_prefers_archived_metrics_for_existing_local_round(self):
        archive = types.SimpleNamespace(list_sessions=lambda owner: [{
            "id": "owned", "report_total_people": 11, "avg_attention_rate": 72.5,
        }])
        with patch.object(self.server, "supabase_archive", archive):
            item = self.client.get("/api/sessions").json["sessions"][0]
        self.assertEqual(item["storage"], "supabase")
        self.assertEqual(item["report_total_people"], 11)
        self.assertEqual(item["avg_attention_rate"], 72.5)

    def test_completed_report_prefers_cloud_copy_and_falls_back_to_local(self):
        archive = types.SimpleNamespace(get_report=lambda owner, session_id: {
            "lab_id": session_id,
            "archive_marker": owner,
        })
        with patch.object(self.server, "supabase_archive", archive):
            cloud = self.client.get("/api/export/owned")
        self.assertEqual(cloud.json["archive_marker"], "teacher-a")

        archive.get_report = lambda owner, session_id: (
            (_ for _ in ()).throw(self.server.ArchiveError("offline"))
        )
        with patch.object(self.server, "supabase_archive", archive):
            local = self.client.get("/api/export/owned")
        self.assertEqual(local.status_code, 200)
        self.assertEqual(local.json["tracking"]["session"]["name"], "owned")

    def test_evidence_route_rejects_foreign_session(self):
        response = self.client.get("/api/evidence/foreign/photo.jpg")

        self.assertEqual(response.status_code, 404)

    def test_public_storage_config_reports_local_without_disclosing_keys(self):
        config = replace(self.server.CONFIG, archive_enabled=False,
                         supabase_server_key="synthetic-server-secret")
        with patch.object(self.server, "CONFIG", config):
            response = self.client.get("/api/config")
        self.assertEqual(response.json["storage"], {
            "archive_enabled": False, "analysis_storage": "local", "automatic_deletion": False,
        })
        self.assertNotIn("synthetic-server-secret", response.get_data(as_text=True))

    def test_local_profile_does_not_construct_or_schedule_a_cloud_archive(self):
        self.assertFalse(self.server.CONFIG.archive_enabled)
        self.assertTrue(self.server.CONFIG.supabase_server_key)
        self.assertIsNone(self.server.supabase_archive)
        with patch.object(self.server.threading, "Thread") as worker:
            self.server._schedule_archive("owned")
            response = self.client.get("/api/sessions")
            report = self.client.get("/api/export/owned")
            worker.assert_not_called()
        self.assertFalse(response.json["archive_enabled"])
        self.assertEqual(report.status_code, 200)

    def test_no_auth_local_mode_never_exposes_api_to_remote_clients(self):
        config = replace(self.server.CONFIG, supabase_auth_enabled=False,
                         allow_remote_source_control=True)
        with patch.object(self.server, "CONFIG", config):
            for route in ("/api/sessions", "/api/export/owned", "/api/stats/owned", "/api/alerts"):
                response = self.client.get(route, environ_overrides={"REMOTE_ADDR": "203.0.113.10"})
                self.assertEqual(response.status_code, 403)

    def test_local_images_require_a_known_owner_and_disable_browser_storage(self):
        folder = self.server.evidence_store.session_directory("owned")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "photo.jpg")
        with open(path, "wb") as output:
            output.write(b"synthetic-image")
        self.addCleanup(os.remove, path)
        with self.client.get("/api/evidence/owned/photo.jpg") as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        orphan_folder = self.server.evidence_store.session_directory("orphan-photo-test")
        os.makedirs(orphan_folder, exist_ok=True)
        orphan_path = os.path.join(orphan_folder, "photo.jpg")
        with open(orphan_path, "wb") as output:
            output.write(b"unowned-image")
        self.addCleanup(os.remove, orphan_path)
        self.assertEqual(self.client.get("/api/evidence/orphan-photo-test/photo.jpg").status_code, 404)

    def _upload_video(self, content=b"synthetic-video-only"):
        response = self.client.post("/api/videos", data={
            "video": (io.BytesIO(content), "test-video.mp4"),
        }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 200)
        path = response.json["source"]

        def cleanup():
            with self.server.session_database._connection() as connection:
                connection.execute("DELETE FROM video_uploads WHERE upload_id = ?", (response.json["upload_id"],))
            if os.path.exists(path):
                os.remove(path)
        self.addCleanup(cleanup)
        return response.json

    def test_video_upload_cannot_be_started_by_another_account_even_with_its_path_and_id(self):
        uploaded = self._upload_video()
        self._seed_browser_login(self.client, "teacher-b")
        with (
            patch.object(sys.modules["cv2"], "VideoCapture", create=True) as capture,
            patch.object(self.server, "_start_capture") as start,
        ):
            for extra in ({}, {"upload_id": uploaded["upload_id"]}):
                response = self.client.post("/api/sources/foreign-file-test/1", json={
                    "source": uploaded["source"], "recording_start": "2026-12-02T09:00:00+07:00", **extra,
                })
                self.assertEqual(response.status_code, 404)
            capture.assert_not_called()
            start.assert_not_called()
        self.assertIsNone(self.server.session_database.get_session("foreign-file-test"))

    def test_owned_upload_starts_and_binding_survives_database_reopen(self):
        from session_database import SessionDatabase

        uploaded = self._upload_video()
        cv2 = sys.modules["cv2"]
        with (
            patch.object(cv2, "VideoCapture", create=True) as capture,
            patch.object(self.server, "_probe_source", return_value={}),
            patch.object(self.server, "_stop_capture"),
            patch.object(self.server, "_start_capture", return_value={}),
        ):
            capture.return_value.isOpened.return_value = True
            response = self.client.post("/api/sources/owned-upload-test/1", json={
                "source": uploaded["source"], "upload_id": uploaded["upload_id"],
                "recording_start": "2026-12-02T09:00:00+07:00",
            })
        self.addCleanup(self._delete_test_session, "owned-upload-test")
        self.assertEqual(response.status_code, 200)
        database = SessionDatabase(self.server.session_database.path)
        self.assertEqual(database.video_upload(upload_id=uploaded["upload_id"])["owner_id"], "teacher-a")
        self.assertEqual(database.video_source_binding("owned-upload-test"),
                         database.video_upload(path=uploaded["source"])["binding"])
        with self.client.get("/api/sessions/owned-upload-test/video", headers={"Range": "bytes=0-8"}) as video:
            self.assertEqual(video.status_code, 206)
            self.assertEqual(video.data, b"synthetic")

    def test_unregistered_or_changed_upload_is_rejected_before_capture(self):
        uploaded = self._upload_video()
        unregistered = os.path.join(self.server.CONFIG.video_upload_dir, "unregistered.mp4")
        with open(unregistered, "wb") as output:
            output.write(b"legacy-source")
        self.addCleanup(os.remove, unregistered)
        with open(uploaded["source"], "wb") as output:
            output.write(b"replaced-source-is-different")
        with patch.object(sys.modules["cv2"], "VideoCapture", create=True) as capture:
            for source in (unregistered, uploaded["source"]):
                response = self.client.post("/api/sources/unavailable-upload-test/1", json={
                    "source": source, "recording_start": "2026-12-02T09:00:00+07:00",
                })
                self.assertEqual(response.status_code, 404)
            capture.assert_not_called()
        self.assertIsNone(self.server.session_database.get_session("unavailable-upload-test"))

    def test_upload_collision_does_not_overwrite_or_delete_existing_file(self):
        path = os.path.join(self.directory.name, "collision.mp4")
        with open(path, "wb") as output:
            output.write(b"original")
        self.addCleanup(os.remove, path)
        with patch.object(self.server, "_build_upload_path", return_value=(path, None)):
            response = self.client.post("/api/videos", data={
                "video": (io.BytesIO(b"replacement"), "collision.mp4"),
            }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 500)
        with open(path, "rb") as stored:
            self.assertEqual(stored.read(), b"original")

    def test_failed_upload_registration_removes_only_its_new_file(self):
        path = os.path.join(self.directory.name, "failed-upload.mp4")
        with (
            patch.object(self.server, "_build_upload_path", return_value=(path, None)),
            patch.object(self.server.session_database, "register_video_upload", side_effect=OSError("synthetic failure")),
        ):
            response = self.client.post("/api/videos", data={
                "video": (io.BytesIO(b"synthetic"), "test.mp4"),
            }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 500)
        self.assertFalse(os.path.exists(path))

    def test_owned_upload_supports_source_only_clients_but_not_unknown_upload_ids(self):
        uploaded = self._upload_video()
        with (
            patch.object(sys.modules["cv2"], "VideoCapture", create=True) as capture,
            patch.object(self.server, "_probe_source", return_value={}),
            patch.object(self.server, "_stop_capture"),
            patch.object(self.server, "_start_capture", return_value={}),
        ):
            capture.return_value.isOpened.return_value = True
            for extra in ({"upload_id": "f" * 32}, {"upload_id": []}, {"upload_id": "bad"}):
                response = self.client.post("/api/sources/invalid-upload-test/1", json={
                    "source": uploaded["source"], "recording_start": "2026-12-02T09:00:00+07:00", **extra,
                })
                self.assertEqual(response.status_code, 404)
            capture.assert_not_called()
            response = self.client.post("/api/sources/legacy-client-test/1", json={
                "source": uploaded["source"], "recording_start": "2026-12-02T09:00:00+07:00",
            })
        self.addCleanup(self._delete_test_session, "legacy-client-test")
        self.assertEqual(response.status_code, 200)

    def test_noncanonical_session_ids_cannot_bypass_owner_check(self):
        for session_id in (" owned", "owned ", "owned" + "x" * 160):
            response = self.client.post(f"/api/sources/{session_id}/1", json={"source": 0})
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.server.session_database.get_session("owned")["owner_id"], "teacher-a")

    def test_delete_rechecks_owner_after_waiting_for_a_competing_source_start(self):
        from concurrent.futures import ThreadPoolExecutor

        session_id = "delete-owner-race"
        database = self.server.session_database
        admitted = threading.Event()
        lookup = database.get_session
        other = self.server.app.test_client()
        self._seed_browser_login(other, "teacher-b")

        def before_start(value):
            result = lookup(value)
            if value == session_id and result is None:
                admitted.set()
            return result

        key = (session_id, 1)
        with (
            patch.object(database, "get_session", side_effect=before_start),
            patch.object(self.server, "_stop_capture") as stop,
            patch.dict(self.server.video_sources, {key: "owned-source"}),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            with self.server.source_start_lock:
                pending = pool.submit(other.delete, f"/api/sources/{session_id}/1")
                self.assertTrue(admitted.wait(timeout=5))
                database.upsert_session(session_id, name="Concurrent", owner_id="teacher-a",
                                        room_name="Lab", course_name="AI", source_type="video", source_label="test.mp4")
                self.addCleanup(self._delete_test_session, session_id)
            response = pending.result(timeout=5)
            self.assertEqual(response.status_code, 404)
            self.assertEqual(self.server.video_sources[key], "owned-source")
            stop.assert_not_called()
        self.assertEqual(lookup(session_id)["owner_id"], "teacher-a")

    def test_owner_can_retry_stop_but_unknown_rounds_are_not_stoppable(self):
        with patch.object(self.server, "_stop_capture") as stop:
            self.assertEqual(self.client.delete("/api/sources/owned/1").status_code, 200)
            self.assertEqual(self.client.delete("/api/sources/owned/1").status_code, 200)
            self.assertEqual(self.client.delete("/api/sources/unknown-stop/1").status_code, 404)
            self.assertEqual(self.client.delete("/api/sources/foreign/1").status_code, 404)
            self.assertEqual(stop.call_count, 2)

    def _deletion_round(self, session_id, owner="teacher-a"):
        database = self.server.session_database
        database.upsert_session(session_id, name=session_id, owner_id=owner,
                                room_name="Lab", course_name="AI", source_type="video", source_label="shared.mp4")
        self.addCleanup(self._delete_test_session, session_id)
        return database

    def test_manual_delete_api_upgrades_a_database_with_the_retention_draft_table(self):
        import sqlite3
        from session_database import SessionDatabase

        path = os.path.join(self.directory.name, "retention-draft-upgrade.db")
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("""CREATE TABLE session_deletions (
                session_key TEXT PRIMARY KEY, session_id TEXT UNIQUE, owner_id TEXT, created_at TEXT,
                expires_at TEXT, retention_eligible INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'pending', requested_at TEXT NOT NULL, verified_at TEXT
            )""")
        database = SessionDatabase(path)
        database.upsert_session("upgrade-delete-test", name="Upgrade test", owner_id="teacher-a", room_name="Lab",
                                course_name="AI", source_type="video", source_label="test.mp4")
        with patch.object(self.server, "session_database", database):
            self._seed_browser_login(self.client, "teacher-a")
            response = self.client.delete("/api/sessions/upgrade-delete-test")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.client.get("/api/export/upgrade-delete-test").status_code, 404)
        self.assertEqual(database.deletion_record("upgrade-delete-test")["state"], "complete")
        with closing(sqlite3.connect(path)) as connection, connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM session_deletions").fetchone()[0], 0)

    def test_deleting_round_removes_local_results_and_images_but_keeps_source_video(self):
        from video_evidence import bind_video_source
        from session_database import deletion_key

        session_id = "manual-delete-complete"
        database = self._deletion_round(session_id)
        source = os.path.join(self.directory.name, "retained-source.mp4")
        with open(source, "wb") as output:
            output.write(b"retained-source")
        self.addCleanup(os.remove, source)
        database.upsert_session(session_id, name=session_id, owner_id="teacher-a", room_name="Lab", course_name="AI",
                                source_type="video", source_label="shared.mp4", video_source_binding=bind_video_source(source))
        folder = self.server.evidence_store.session_directory(session_id)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "portrait.jpg"), "wb") as output:
            output.write(b"synthetic-image")
        database.sync_tracking(session_id, [{"track_id": 1, "first_seen_seconds": 0, "last_seen_seconds": 1,
                                            "visible_seconds": 1, "attention_rate": 100, "current_behavior": "attentive",
                                            "behavior_seconds": {}, "event_counts": {}, "active": False,
                                            "events": [{"event_index": 1, "behavior": "attentive", "start_seconds": 0,
                                                        "end_seconds": 1, "duration_seconds": 1, "avg_confidence": 90,
                                                        "observed_segments": [[0, 1, 1]]}],
                                            "buckets": [{"bucket_start_seconds": 0, "visible_seconds": 1,
                                                         "behavior_seconds": {}, "event_counts": {}}]}])
        database.add_evidence(session_id, track_id=1, evidence_key="reference", event_index=None, kind="reference",
                              behavior="attentive", captured_seconds=0, filename="portrait.jpg", width=1, height=1, file_size=15)
        database.finish_session(session_id)
        self.server.stats_history[session_id] = [{"time": "09:00", "attention_rate": 100, "total_people": 1, "summary": {}}]
        self.server.activity_log[session_id] = [{"message": "synthetic"}]
        self.server.session_names[session_id] = "Synthetic delete test"
        response = self.client.delete(f"/api/sessions/{session_id}")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(database.get_session(session_id))
        self.assertFalse(os.path.exists(folder))
        self.assertTrue(os.path.exists(source))
        self.assertNotIn(session_id, self.server.stats_history)
        with database._connection() as connection:
            for table in ("session_tracks", "behavior_events", "track_time_buckets", "evidence_images"):
                self.assertEqual(connection.execute(f"SELECT COUNT(*) FROM {table} WHERE session_id = ?", (session_id,)).fetchone()[0], 0)
        for route in (f"/api/export/{session_id}", f"/api/stats/{session_id}", f"/api/sessions/{session_id}/tracks",
                      f"/api/evidence/{session_id}/portrait.jpg", f"/api/sessions/{session_id}/video"):
            self.assertEqual(self.client.get(route).status_code, 404)
        self.assertEqual(self.client.post(f"/api/sources/{session_id}/1", json={"source": 0}).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 200)
        record = database.deletion_record(session_id)
        self.assertEqual(record["state"], "complete")
        self.assertEqual(record["session_key"], deletion_key(session_id))
        self.assertNotIn(session_id, str(record))
        self.assertEqual(database.get_session("foreign")["owner_id"], "teacher-b")

    def test_delete_rejects_foreign_unknown_and_live_or_detached_workers(self):
        session_id = "manual-delete-running"
        self._deletion_round(session_id)
        self.assertEqual(self.client.delete("/api/sessions/foreign").status_code, 404)
        self.assertEqual(self.client.delete("/api/sessions/missing-delete").status_code, 404)
        with patch.dict(self.server.frame_buffers, {(session_id, 1): {"running": True}}):
            self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 409)
            listing = self.client.get("/api/sessions").json["sessions"]
            self.assertFalse(next(item for item in listing if item["id"] == session_id)["can_delete"])
        worker = types.SimpleNamespace(is_alive=lambda: True)
        with patch.dict(self.server.stopping_workers, {(session_id, 1): [worker]}):
            self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 409)
        # An SQLite active flag without an actual worker must remain removable.
        self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 200)

    def test_failed_cleanup_is_denied_and_retryable_without_affecting_other_rounds(self):
        session_id = "manual-delete-retry"
        database = self._deletion_round(session_id)
        with patch.object(self.server.evidence_store, "clear_session", side_effect=OSError("synthetic file lock")):
            response = self.client.delete(f"/api/sessions/{session_id}")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(database.deletion_record(session_id)["state"], "pending")
        self.assertEqual(self.client.get(f"/api/export/{session_id}").status_code, 404)
        item = next(item for item in self.client.get("/api/sessions").json["sessions"] if item["id"] == session_id)
        self.assertTrue(item["deletion_pending"])
        self.assertTrue(item["can_delete"])
        self._seed_browser_login(self.client, "teacher-b")
        self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 404)
        self.setUp()
        self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 200)

    def test_delete_requires_successful_stats_persistence_and_blocks_cloud_archive(self):
        session_id = "manual-delete-save"
        database = self._deletion_round(session_id)
        with patch.object(self.server, "save_stats", return_value=False):
            self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 500)
        self.assertEqual(database.deletion_record(session_id)["state"], "pending")
        self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 200)
        other = "manual-delete-cloud"
        self._deletion_round(other)
        with patch.object(self.server, "CONFIG", replace(self.server.CONFIG, archive_enabled=True)):
            self.assertEqual(self.client.delete(f"/api/sessions/{other}").status_code, 409)
        self.assertIsNone(database.deletion_record(other))

    def test_deleted_round_cannot_reappear_from_stale_stats_or_reused_id(self):
        import json

        session_id = "manual-delete-restart"
        database = self._deletion_round(session_id)
        self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 200)
        with self.assertRaises(ValueError):
            database.upsert_session(session_id, name="reuse", owner_id="teacher-a", room_name="Lab", course_name="AI",
                                    source_type="webcam", source_label="Webcam 0")
        self.server.stats_history[session_id] = [{"time": "stale"}]
        self.server.save_stats()
        with open(self.server.CONFIG.stats_file, encoding="utf-8") as source:
            self.assertNotIn(session_id, json.load(source)["stats_history"])
        with open(self.server.CONFIG.stats_file, "w", encoding="utf-8") as output:
            json.dump({"stats_history": {session_id: [{"time": "stale"}]}}, output)
        self.server.stats_history.pop(session_id, None)
        self.server.load_stats()
        self.assertNotIn(session_id, self.server.stats_history)

    def test_delete_reserves_state_before_a_new_inference_lock_can_start(self):
        from concurrent.futures import ThreadPoolExecutor

        session_id = "manual-delete-inference-race"
        database = self._deletion_round(session_id)
        attempting = threading.Event()
        begin = database.begin_session_deletion
        requests = []

        def analyze():
            with self.server.app.test_request_context():
                return self.server._get_or_analyze(session_id, 1, frame=object())

        with ThreadPoolExecutor(max_workers=1) as pool:
            def claim(*args):
                requests.append(pool.submit(analyze))
                self.assertTrue(attempting.wait(timeout=5))
                return begin(*args)

            with (
                patch.object(database, "begin_session_deletion", side_effect=claim),
                patch.object(self.server, "_get_cached", side_effect=lambda *args: attempting.set()),
                patch.object(self.server, "_analyze_frame_with_context") as inference,
            ):
                response = self.client.delete(f"/api/sessions/{session_id}")
                self.assertEqual(response.status_code, 200)
                result = requests[0].result(timeout=5)
                self.assertEqual(result[2][1], 404)
                inference.assert_not_called()
        self.assertNotIn((session_id, 1), self.server.analysis_cache)

    def test_stop_cannot_detach_a_live_request_inference_lock_before_delete(self):
        from concurrent.futures import ThreadPoolExecutor

        session_id = "manual-delete-live-inference"
        self._deletion_round(session_id)
        entered, release = threading.Event(), threading.Event()

        def inference(*args):
            entered.set()
            if not release.wait(timeout=5):
                raise TimeoutError("Test inference was not released")
            return {"summary": {}, "total_people": 0, "attention_rate": 0}

        def analyze():
            with self.server.app.test_request_context():
                return self.server._get_or_analyze(session_id, 1, frame=object())

        with (
            patch.object(self.server, "_get_cached", return_value=None),
            patch.object(self.server, "_analyze_frame_with_context", side_effect=inference),
            patch.object(self.server, "_apply_tracking", side_effect=lambda lab, cam, analysis, *args: analysis),
            patch.object(self.server, "_maybe_record_realtime_stats"),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            task = pool.submit(analyze)
            try:
                self.assertTrue(entered.wait(timeout=5))
                self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 409)
                self.assertEqual(self.client.delete(f"/api/sources/{session_id}/1").status_code, 200)
                self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 409)
            finally:
                release.set()
            self.assertIsNone(task.result(timeout=5)[2])
        self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 200)
        self.server._set_cached(session_id, 1, {"stale": True})
        self.assertNotIn((session_id, 1), self.server.analysis_cache)

    def test_workers_surviving_stop_timeout_remain_protected_until_they_exit(self):
        session_id = "manual-delete-stop-timeout"
        self._deletion_round(session_id)
        alive = [True]
        worker = types.SimpleNamespace(is_alive=lambda: alive[0], join=lambda timeout: None)
        key = (session_id, 1)
        with (
            patch.dict(self.server.frame_buffers, {key: {"running": True, "thread": worker}}),
            patch.dict(self.server.video_sources, {key: "synthetic.mp4"}),
            patch.object(self.server, "_finalize_tracking"),
        ):
            self.server._stop_capture(session_id, 1)
            self.assertNotIn(key, self.server.frame_buffers)
            self.assertIn(worker, self.server.stopping_workers[key])
            self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 409)
            alive[0] = False
            self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 200)

    def test_stop_keeps_an_unlocked_inference_lock_with_a_waiter(self):
        from concurrent.futures import ThreadPoolExecutor

        session_id = "manual-delete-waiter"
        self._deletion_round(session_id)
        waiting, enter_wait, entered, finish = (threading.Event() for _ in range(4))
        underlying = threading.Lock()
        underlying.acquire()

        class WaitingLock:
            def acquire(self, blocking=True):
                if blocking:
                    waiting.set()
                    if not enter_wait.wait(timeout=5):
                        raise TimeoutError("Test waiter not released")
                return underlying.acquire(blocking=blocking)

            def release(self):
                underlying.release()

            def locked(self):
                return underlying.locked()

        lock = WaitingLock()
        key = (session_id, 1)

        def inference(*args):
            entered.set()
            if not finish.wait(timeout=5):
                raise TimeoutError("Test inference not released")
            return {"summary": {}, "total_people": 0, "attention_rate": 0}

        def analyze():
            with self.server.app.test_request_context():
                return self.server._get_or_analyze(session_id, 1, frame=object())

        with (
            patch.dict(self.server.analysis_locks, {key: lock}),
            patch.object(self.server, "_get_cached", return_value=None),
            patch.object(self.server, "_analyze_frame_with_context", side_effect=inference),
            patch.object(self.server, "_apply_tracking", side_effect=lambda lab, cam, analysis, *args: analysis),
            patch.object(self.server, "_maybe_record_realtime_stats"),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            task = pool.submit(analyze)
            try:
                self.assertTrue(waiting.wait(timeout=5))
                underlying.release()
                self.assertEqual(self.client.delete(f"/api/sources/{session_id}/1").status_code, 200)
                self.assertIs(self.server.analysis_locks[key], lock)
                enter_wait.set()
                self.assertTrue(entered.wait(timeout=5))
                self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 409)
            finally:
                enter_wait.set()
                finish.set()
            self.assertIsNone(task.result(timeout=5)[2])

    def test_evidence_alias_is_never_followed_during_manual_deletion(self):
        session_id = "manual-delete-alias"
        self._deletion_round(session_id)
        folder = self.server.evidence_store.session_directory(session_id)
        realpath = os.path.realpath
        with patch("evidence_store.os.path.realpath", side_effect=lambda path: os.path.join(self.directory.name, "outside")
                   if path == folder else realpath(path)):
            self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 500)
        self.assertEqual(self.server.session_database.deletion_record(session_id)["state"], "pending")
        self.assertEqual(self.client.delete(f"/api/sessions/{session_id}").status_code, 200)

    def test_video_range_authorization_and_report_availability(self):
        from video_evidence import bind_video_source

        path = os.path.join(self.directory.name, "test-video.mp4")
        with open(path, "wb") as output:
            output.write(b"0123456789abcdef")
        database = self.server.session_database
        database.upsert_session("bound-video", name="Bound", owner_id="teacher-a",
                                room_name="Lab", course_name="AI", source_type="video", source_label="test-video.mp4",
                                video_source_binding=bind_video_source(path))
        self.addCleanup(self._delete_test_session, "bound-video")
        config = replace(self.server.CONFIG, video_source_dirs=(self.directory.name,))
        with patch.object(self.server, "CONFIG", config):
            for byte_range, expected in (("bytes=0-3", b"0123"), ("bytes=-4", b"cdef")):
                with self.client.get("/api/sessions/bound-video/video", headers={"Range": byte_range}) as response:
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(response.data, expected)
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
            with self.client.get("/api/sessions/bound-video/video", headers={"Range": "bytes=100-200"}) as response:
                self.assertEqual(response.status_code, 416)
            report = self.client.get("/api/export/bound-video").json
            self.assertTrue(report["video_evidence"]["available"])
            self.assertNotIn("video_source_json", str(report))
            self.assertNotIn(path, str(report))
            self.assertEqual(self.client.get("/api/sessions/foreign/video").status_code, 404)
            with self.client.session_transaction() as browser_session:
                browser_session.clear()
            self.assertEqual(self.client.get("/api/sessions/bound-video/video").status_code, 401)
            self.setUp()
            with open(path, "wb") as output:
                output.write(b"changed")
            self.assertEqual(self.client.get("/api/export/bound-video").json["video_evidence"]["reason"], "changed")
            self.assertEqual(self.client.get("/api/sessions/bound-video/video").status_code, 404)
            os.remove(path)
            self.assertEqual(self.client.get("/api/export/bound-video").json["video_evidence"]["reason"], "missing")

    def test_open_video_range_stops_when_the_login_is_revoked(self):
        from video_evidence import bind_video_source

        server = self.server
        path = os.path.join(self.directory.name, "login-bound-range.mp4")
        with open(path, "wb") as output:
            output.write(b"a" * 32768)
        server.session_database.upsert_session("login-bound-range", name="Bound", owner_id="teacher-a",
                                               room_name="Lab", course_name="AI", source_type="video",
                                               source_label="login-bound-range.mp4", video_source_binding=bind_video_source(path))
        self.addCleanup(self._delete_test_session, "login-bound-range")
        config = replace(server.CONFIG, video_source_dirs=(self.directory.name,))
        browser = server.app.test_client()
        self._seed_browser_login(browser, "teacher-a")
        with (patch.object(server, "CONFIG", config), patch.object(server.time, "monotonic", side_effect=(100, 106))):
            response = browser.get("/api/sessions/login-bound-range/video", headers={"Range": "bytes=0-20000"}, buffered=False)
            try:
                self.assertEqual(response.status_code, 206)
                first_chunk = next(response.response)
                self.assertTrue(0 < len(first_chunk) < 20001)
                self.assertEqual(browser.post("/api/auth/logout").status_code, 200)
                self.assertEqual(list(response.response), [])
            finally:
                response.close()

    def test_video_availability_is_recomputed_for_archived_reports_and_unbound_sources(self):
        archive = types.SimpleNamespace(get_report=lambda owner, session_id: {"lab_id": session_id, "video_evidence": {"available": True}})
        with patch.object(self.server, "supabase_archive", archive):
            self.assertEqual(self.client.get("/api/export/owned").json["video_evidence"], {"available": False, "reason": "unbound"})
            self.assertFalse(self.client.get("/api/export/cloud-only").json["video_evidence"]["available"])
        no_auth = replace(self.server.CONFIG, supabase_auth_enabled=False, allow_remote_source_control=False)
        with patch.object(self.server, "CONFIG", no_auth):
            response = self.client.get("/api/sessions/owned/video", environ_overrides={"REMOTE_ADDR": "203.0.113.10"})
        self.assertEqual(response.status_code, 403)

    def test_cloud_only_video_reasons_use_archived_source_context(self):
        for metadata, expected_reason in (
            ({"tracking": {"session": {"source_type": "video"}}}, "cloud_only"),
            ({"tracking": {"session": {"source_type": "webcam"}}}, "webcam"),
            ({"source_type": "webcam"}, "webcam"),
            ({}, "cloud_only"),
        ):
            with self.subTest(metadata=metadata):
                report = {"lab_id": "archived-only", **metadata,
                          "video_evidence": {"available": True, "url": "/stale/video"}}
                archive = types.SimpleNamespace(get_report=lambda owner, session_id: report)
                with (
                    patch.object(self.server, "supabase_archive", archive),
                    patch.object(self.server.session_database, "video_source_binding", side_effect=AssertionError("No local row has no source binding")),
                ):
                    response = self.client.get("/api/export/archived-only")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json["video_evidence"], {"available": False, "reason": expected_reason})

    def test_unrestricted_video_sources_are_available_only_when_enabled(self):
        from video_evidence import bind_video_source

        path = os.path.join(self.directory.name, "outside.mp4")
        with open(path, "wb") as output:
            output.write(b"original-video")
        database = self.server.session_database
        database.upsert_session("outside-video", name="Outside", owner_id="teacher-a",
                                room_name="Lab", course_name="AI", source_type="video", source_label="outside.mp4",
                                video_source_binding=bind_video_source(path))
        self.addCleanup(self._delete_test_session, "outside-video")
        for enabled in (False, True):
            config = replace(self.server.CONFIG, video_source_dirs=(os.path.join(self.directory.name, "allowed"),),
                             allow_any_video_path=enabled)
            with patch.object(self.server, "CONFIG", config):
                report = self.client.get("/api/export/outside-video").json
                self.assertEqual(report["video_evidence"]["available"], enabled)
                with self.client.get("/api/sessions/outside-video/video", headers={"Range": "bytes=0-3"}) as response:
                    self.assertEqual(response.status_code, 206 if enabled else 404)
                    if enabled:
                        self.assertEqual(response.data, b"orig")
                    else:
                        self.assertEqual(response.json["reason"], "invalid_source")
                self.assertEqual(self.client.get("/api/sessions/foreign/video").status_code, 404)
        with open(path, "wb") as output:
            output.write(b"changed-source")
        with patch.object(self.server, "CONFIG", config):
            self.assertEqual(self.client.get("/api/export/outside-video").json["video_evidence"]["reason"], "changed")
            self.assertEqual(self.client.get("/api/sessions/outside-video/video").status_code, 404)

    def test_report_explains_confirmation_summary_and_qualification_separately(self):
        from report_qualification import REPORT_POLICY, REPORT_POLICY_V2

        for policy in (REPORT_POLICY_V2, REPORT_POLICY):
            for interval in (15, 30, 60):
                session_id = f"criteria-{policy['version']}-{interval}"
                self.server.session_database.upsert_session(
                    session_id, name=session_id, owner_id="teacher-a", room_name="Lab", course_name="AI",
                    source_type="video", source_label="clip.mp4", analysis_interval_seconds=interval, report_policy=policy,
                )
                self.addCleanup(self._delete_test_session, session_id)
                with patch.object(self.server, "get_behavior_measurement_criteria", return_value=[{"behavior": "sleeping", "confirmation_seconds": 8}]):
                    report = self.client.get(f"/api/export/{session_id}").json
                methodology = report["analysis_methodology"]
                self.assertEqual(methodology["realtime_summary_interval_seconds"], interval)
                self.assertEqual(methodology["criteria"][0]["confirmation_seconds"], 8)
                self.assertEqual(methodology["criteria"][0]["report_minimum_seconds"], 120 if policy["version"] == 3 else 30)

    def test_analysis_interval_rejects_values_outside_bounds(self):
        for interval in (14, 301):
            with self.subTest(interval=interval):
                response = self.client.post(
                    "/api/sources/new-interval/1",
                    json={"source": 0, "analysis_interval_seconds": interval},
                )
                self.assertEqual(response.status_code, 400)

    def test_escaped_source_link_is_rejected_before_capture_or_round_creation(self):
        from video_source_policy import VideoSourcePolicy

        allowed = os.path.join(self.directory.name, "allowed-videos")
        os.makedirs(allowed, exist_ok=True)
        target = os.path.join(self.directory.name, "escaped.mp4")
        open(target, "wb").close()
        alias = os.path.join(allowed, "link.mp4")
        open(alias, "wb").close()
        policy = VideoSourcePolicy(max_webcam_index=3, video_extensions={".mp4"},
                                   source_directories=[allowed], upload_directory=allowed,
                                   filename_sanitizer=lambda value: value)
        realpath = os.path.realpath
        with (
            patch.object(self.server, "CONFIG", replace(self.server.CONFIG, allow_any_video_path=False)),
            patch.object(self.server, "video_source_policy", policy),
            patch("video_source_policy.os.path.realpath", side_effect=lambda path: realpath(target if path == alias else path)),
            patch.object(sys.modules["cv2"], "VideoCapture", create=True) as capture,
            patch.object(self.server.session_database, "upsert_session") as create_round,
            patch.object(self.server, "_start_capture") as start,
        ):
            response = self.client.post("/api/sources/escaped-link/1", json={
                "source": alias, "recording_start": "2026-10-14T10:00:00+07:00",
            })
        self.assertEqual(response.status_code, 400)
        self.assertIn("allowed directories", response.json["error"])
        capture.assert_not_called()
        create_round.assert_not_called()
        start.assert_not_called()

    def test_video_requires_recording_clock_and_saves_selected_interval(self):
        class Capture:
            def isOpened(self):
                return True

            def get(self, property_id):
                return 30 if property_id == 1 else 18000

            def release(self):
                pass

        cv2 = sys.modules["cv2"]
        with (
            patch.object(self.server, "_normalize_video_source", return_value=("clip.mp4", None)),
            patch.object(self.server, "bind_video_source", return_value={"path": "clip.mp4", "identity": {}}),
            patch.object(self.server, "_authorized_video_source", return_value=({"path": "clip.mp4", "identity": {}}, None)),
            patch.object(self.server, "_stop_capture"),
            patch.object(self.server, "_start_capture", return_value={}),
            patch.object(cv2, "VideoCapture", return_value=Capture(), create=True),
            patch.object(cv2, "CAP_PROP_FPS", 1, create=True),
            patch.object(cv2, "CAP_PROP_FRAME_COUNT", 2, create=True),
        ):
            missing = self.client.post(
                "/api/sources/new-video/1",
                json={"source": "clip.mp4", "analysis_interval_seconds": 30},
            )
            valid = self.client.post(
                "/api/sources/new-video/1",
                json={
                    "source": "clip.mp4",
                    "session_name": "Morning",
                    "recording_start": "2026-09-20T10:34:00+07:00",
                    "analysis_interval_seconds": 30,
                },
            )

        self.assertEqual(missing.status_code, 400)
        self.assertEqual(valid.status_code, 200)
        metadata = self.server.session_database.get_session("new-video")
        self.assertEqual(metadata["owner_id"], "teacher-a")
        self.assertEqual(metadata["analysis_interval_seconds"], 30)
        self.assertEqual(metadata["recording_started_at"], "2026-09-20T10:34:00+07:00")


if __name__ == "__main__":
    unittest.main()
