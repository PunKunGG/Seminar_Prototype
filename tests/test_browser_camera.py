import pathlib
import sys
import unittest
import tempfile
import time
import types
from unittest.mock import patch

import cv2
import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "backend"))
from browser_camera import InvalidFrame, MAX_FRAME_BYTES, decode_frame


def jpeg(width, height):
    ok, data = cv2.imencode(".jpg", np.zeros((height, width, 3), dtype=np.uint8))
    assert ok
    return data.tobytes()


class BrowserCameraFrameTests(unittest.TestCase):
    def test_valid_frame(self):
        self.assertEqual(decode_frame(jpeg(1280, 720)).shape, (720, 1280, 3))

    def test_rejects_dimensions(self):
        for width, height in ((1281, 100), (1000, 1000)):
            with self.subTest(width=width, height=height):
                with self.assertRaises(InvalidFrame):
                    decode_frame(jpeg(width, height))

    def test_rejects_malformed_and_oversize(self):
        for data in (b"", b"not jpeg", jpeg(10, 10)[:-2], b"\xff\xd8" + b"x" * MAX_FRAME_BYTES):
            with self.subTest(length=len(data)):
                with self.assertRaises(InvalidFrame):
                    decode_frame(data)


class BrowserCameraApiTests(unittest.TestCase):
    def setUp(self):
        import app_config
        from local_auth import hash_password
        from session_database import SessionDatabase

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        original = app_config.CONFIG
        saved = {name: sys.modules.get(name) for name in ('server', 'behavior_analyzer')}

        def restore():
            app_config.CONFIG = original
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
        self.addCleanup(restore)
        app_config.CONFIG = app_config.load_config(self.tmp.name, {
            'CLASSMOOD_AUTH_MODE': 'local', 'CLASSMOOD_VIDEO_ONLY': 'true',
            'CLASSMOOD_BROWSER_CAMERA': 'true',
        })
        db = SessionDatabase(app_config.CONFIG.session_database_file)
        db.initialize_local_accounts()
        db.create_local_account('owner', 'teacher', hash_password('correct-password-123'))
        analyzer = types.ModuleType('behavior_analyzer')
        analyzer.PERSON_DETECTION_CONFIDENCE = 0.5
        analyzer.POSE_IMAGE_SIZE = 640
        analyzer.KP_CONF_THRESHOLD = 0.4
        analyzer.analyze_frame = lambda *a, **k: {}
        analyzer.detect_context_objects = lambda *a, **k: []
        analyzer.get_behavior_measurement_criteria = lambda *a: []
        analyzer.get_behavior_label_en = analyzer.get_behavior_label_th = lambda value: value
        sys.modules['behavior_analyzer'] = analyzer
        sys.modules.pop('server', None)
        import server
        self.server = server
        self.client = server.app.test_client()
        self.base = 'http://127.0.0.1:8088'
        self.origin = {'Origin': self.base}
        self.path = '/api/sources/round/1'
        def stop():
            with server.source_start_lock:
                server._stop_capture('round', 1)
        self.addCleanup(stop)
        response = self.client.post('/api/auth/login', base_url=self.base, headers=self.origin,
                                    json={'username': 'teacher', 'password': 'correct-password-123'})
        self.assertEqual(response.status_code, 200)

    def start(self):
        with patch.object(cv2, 'VideoCapture') as native:
            response = self.client.post(self.path, base_url=self.base, headers=self.origin,
                                        json={'capture_transport': 'browser'})
            native.assert_not_called()
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual((response.json['ok'], response.json['source_type'],
                          response.json['capture_transport'], response.json['frame_max_fps']),
                         (True, 'webcam', 'browser', 5))
        self.assertIsInstance(response.json['capture_id'], str)
        return response.json['capture_id']

    def frame(self, capture, sequence=1, data=None, origin=None, client=None):
        return (client or self.client).post(self.path + '/frames', base_url=self.base,
            headers={'Origin': origin or self.base, 'X-ClassMood-Capture': capture,
                     'X-ClassMood-Frame-Sequence': str(sequence)},
            content_type='image/jpeg', data=jpeg(32, 24) if data is None else data)

    def test_start_frame_replay_rate_and_stop(self):
        config = self.client.get('/api/config', base_url=self.base).json['sources']
        self.assertFalse(config['webcam_enabled'])
        self.assertTrue(config['browser_camera_enabled'])
        capture = self.start()
        self.assertEqual(self.frame(capture).status_code, 202)
        self.assertEqual(self.frame(capture).status_code, 409)
        self.assertEqual(self.frame(capture, 2).status_code, 429)
        response = self.client.delete(self.path, base_url=self.base, headers=self.origin)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.frame(capture, 2).status_code, 409)

    def test_validation_and_producer_boundary(self):
        capture = self.start()
        self.assertEqual(self.frame('wrong').status_code, 403)
        self.assertEqual(self.frame(capture, origin='http://evil.invalid').status_code, 403)
        self.assertEqual(self.frame(capture, client=self.server.app.test_client()).status_code, 401)
        self.assertEqual(self.frame(capture, sequence=0).status_code, 400)
        self.assertEqual(self.frame(capture, data=b'x' * (MAX_FRAME_BYTES + 1)).status_code, 413)
        self.assertEqual(self.frame(capture, data=b'not jpeg').status_code, 400)
        other = self.server.app.test_client()
        response = other.post('/api/auth/login', base_url=self.base, headers=self.origin,
                              json={'username': 'teacher', 'password': 'correct-password-123'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.frame(capture, client=other).status_code, 403)
        for endpoint in (self.path + '/status', '/api/sources'):
            response = self.client.get(endpoint, base_url=self.base)
            self.assertNotIn(capture, response.get_data(as_text=True))

    def test_timeout_uses_server_clock(self):
        capture = self.start()
        camera = self.server.frame_buffers[('round', 1)]['browser_camera']
        camera['last_received'] -= 10
        self.assertEqual(self.frame(capture).status_code, 409)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if self.server.session_database.get_session('round')['status'] == 'cancelled':
                break
            time.sleep(0.05)
        else:
            self.fail('Watchdog did not save the interrupted round')
        report = self.client.get('/api/export/round', base_url=self.base).json
        self.assertEqual(report['video_evidence'], {'available': False, 'reason': 'webcam'})
        state = self.client.get(self.path + '/status', base_url=self.base).json
        self.assertTrue(state['ended'])
        self.assertEqual(state['terminal_status'], 'cancelled')

    def test_camera_tracker_does_not_credit_an_observation_gap(self):
        tracker = self.server._new_session_tracker({
            'capture_transport': 'browser', 'report_policy': self.server.REPORT_POLICY,
        })
        detection = {'bbox': [10, 10, 110, 210], 'behavior': 'attentive', 'confidence': 90,
                     'position_anchor': [60, 110], 'position_scale': 100}
        for index in range(7):
            tracker.update([detection], timestamp=index / 2)
        phone = {**detection, 'behavior': 'phone_suspected'}
        pending = tracker.update([phone], timestamp=3.5)
        self.assertIsNotNone(pending['detections'][0]['track_id'])
        visible_before_gap = sum(item['visible_seconds'] for item in tracker.summaries())
        after_gap = tracker.update([phone], timestamp=7.0)
        self.assertEqual(after_gap['detections'][0]['behavior'], 'attentive')
        visible = sum(item['visible_seconds'] for item in tracker.summaries())
        self.assertAlmostEqual(visible, visible_before_gap)

    def test_ingress_limit_is_shared_across_rounds(self):
        capture = self.start()
        with self.server.browser_frame_ingress:
            self.assertEqual(self.frame(capture).status_code, 429)
        time.sleep(0.21)
        self.assertEqual(self.frame(capture).status_code, 202)

    def test_revoked_login_during_decode_cannot_publish_a_frame(self):
        capture = self.start()
        buf = self.server.frame_buffers[('round', 1)]
        login = buf['browser_camera']['login']

        def revoke_and_decode(data):
            self.server.session_database.revoke_login_session(*login, self.server._auth_clock())
            return decode_frame(data)

        with patch.object(self.server, 'decode_frame', revoke_and_decode):
            self.assertEqual(self.frame(capture).status_code, 401)
        self.assertEqual(buf['frame_token'], 0)
        self.assertFalse(self.server.browser_frame_ingress.locked())

    def test_save_failure_retains_stop_and_save_retry(self):
        self.start()
        with patch.object(self.server, 'save_stats', return_value=False):
            response = self.client.delete(self.path, base_url=self.base, headers=self.origin)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(self.server.session_database.get_session('round')['status'], 'active')
            self.assertIn(('round', 1), self.server.frame_buffers)
        response = self.client.delete(self.path, base_url=self.base, headers=self.origin)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.server.session_database.get_session('round')['status'], 'completed')


if __name__ == "__main__":
    unittest.main()
