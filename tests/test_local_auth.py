from contextlib import contextmanager
import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
for path in (os.path.join(ROOT, 'venv', 'Lib', 'site-packages'), os.path.join(ROOT, 'backend')):
    if path not in sys.path:
        sys.path.insert(0, path)

BASE = 'http://127.0.0.1:8088'
ORIGIN = {'Origin': BASE}
PASSWORD = 'correct-password-123'

# Acceptance map: PRD local account/config -> test_config_and_startup;
# PRD credentials and inactivity -> test_login_and_rate_limit, test_activity_expiry;
# PRD reset revocation -> test_reset_and_logout_replay; local-only request boundary ->
# test_request_boundary; PRD owner/local reports -> test_owned_video_report.
# Unsupported or unspecified policies are deliberately not asserted.


class LocalAuthAcceptance(unittest.TestCase):
    def setUp(self):
        import app_config
        from local_auth import hash_password
        from session_database import SessionDatabase

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        original = app_config.CONFIG
        saved = {name: sys.modules.get(name) for name in ('server', 'cv2', 'behavior_analyzer')}
        def restore():
            app_config.CONFIG = original
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
        self.addCleanup(restore)
        app_config.CONFIG = app_config.load_config(self.tmp.name, {
            'CLASSMOOD_AUTH_MODE': 'local', 'SUPABASE_URL': 'https://example.invalid',
            'SUPABASE_PUBLISHABLE_KEY': 'sb_publishable_test',
            'CLASSMOOD_DATABASE_PATH': os.path.join(self.tmp.name, 'ignored.db'),
            'CLASSMOOD_ARCHIVE_ENABLED': 'true',
        })
        self.config = app_config.CONFIG
        sys.modules.pop('server', None)
        analyzer = types.ModuleType('behavior_analyzer')
        analyzer.PERSON_DETECTION_CONFIDENCE = 0.5
        analyzer.POSE_IMAGE_SIZE = 640
        analyzer.KP_CONF_THRESHOLD = 0.4
        analyzer.analyze_frame = lambda *a, **k: {}
        analyzer.detect_context_objects = lambda *a, **k: []
        analyzer.get_behavior_measurement_criteria = lambda *a: []
        analyzer.get_behavior_label_en = analyzer.get_behavior_label_th = lambda value: value
        sys.modules['behavior_analyzer'] = analyzer
        sys.modules['cv2'] = types.ModuleType('cv2')
        with self.assertRaisesRegex(SystemExit, 'No local account'):
            __import__('server')
        db = SessionDatabase(self.config.session_database_file)
        db.initialize_local_accounts()
        self.assertTrue(db.create_local_account('owner', 'teacher', hash_password(PASSWORD)))
        import server
        self.server = server
        self.client = server.app.test_client()

    def get(self, path, **kwargs):
        return self.client.get(path, base_url=BASE, **kwargs)

    def post(self, path, **kwargs):
        return self.client.post(path, base_url=BASE, headers=ORIGIN, **kwargs)

    def login(self, username='Teacher', password=PASSWORD):
        return self.post('/api/auth/login', json={'username': username, 'password': password})

    def test_config_and_startup(self):
        self.assertEqual(os.path.normcase(self.config.session_database_file), os.path.normcase(os.path.join(self.tmp.name, 'local_data', 'classmood.db')))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, 'ignored.db')))
        self.assertIsNone(self.server.supabase_auth)
        self.assertIsNone(self.server.supabase_archive)
        response = self.get('/api/config')
        self.assertEqual(response.json['auth'], {'enabled': True, 'mode': 'local'})
        self.assertEqual(response.json['storage']['analysis_storage'], 'local')
        self.assertFalse(response.json['storage']['archive_enabled'])

    def test_login_and_rate_limit(self):
        with patch.object(self.server, '_auth_clock', return_value=2000000000):
            for username, password in [('wrong', PASSWORD), ('teacher', 'wrong')]:
                response = self.login(username, password)
                self.assertEqual((response.status_code, response.json['code']), (401, 'INVALID_CREDENTIALS'))
            for _ in range(3):
                self.assertEqual(self.login('teacher', 'wrong').status_code, 401)
            response = self.login()
            self.assertEqual((response.status_code, response.json['code']), (429, 'LOGIN_RATE_LIMITED'))
            self.assertEqual(response.headers['Retry-After'], '60')
        with patch.object(self.server, '_auth_clock', return_value=2000000060):
            response = self.login()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['user'], {'id': 'owner', 'username': 'teacher'})
            self.assertEqual(self.get('/api/auth/me').json['user'], response.json['user'])

    def test_activity_expiry(self):
        from session_database import LOGIN_IDLE_SECONDS
        start = 2000000000
        with patch.object(self.server, '_auth_clock', return_value=start) as clock:
            self.assertEqual(self.login().status_code, 200)
            clock.return_value = start + 60
            self.assertEqual(self.post('/api/auth/activity').json['idle_expires_at'], start + 60 + LOGIN_IDLE_SECONDS)
            clock.return_value = start + 60 + LOGIN_IDLE_SECONDS - 1
            self.assertEqual(self.get('/api/auth/me').status_code, 200)
            clock.return_value += 1
            response = self.get('/api/auth/me')
            self.assertEqual((response.status_code, response.json['code']), (401, 'AUTH_IDLE_EXPIRED'))

    def test_reset_and_logout_replay(self):
        from local_auth import hash_password
        self.assertEqual(self.login().status_code, 200)
        cookie = self.client.get_cookie('classmood_local_session', domain='127.0.0.1').value
        self.assertTrue(self.server.session_database.reset_local_password(hash_password('replacement-password-123')))
        self.assertEqual(self.get('/api/auth/me').json['code'], 'AUTH_REAUTH_REQUIRED')
        self.client.set_cookie('classmood_local_session', cookie, domain='127.0.0.1')
        self.assertEqual(self.get('/api/auth/me').status_code, 401)
        self.assertEqual(self.login(password='replacement-password-123').status_code, 200)
        cookie = self.client.get_cookie('classmood_local_session', domain='127.0.0.1').value
        self.assertEqual(self.post('/api/auth/logout').status_code, 200)
        self.client.set_cookie('classmood_local_session', cookie, domain='127.0.0.1')
        self.assertEqual(self.get('/api/auth/me').json['code'], 'AUTH_REAUTH_REQUIRED')

    def test_request_boundary(self):
        for origin in (None, 'null', 'http://evil.invalid', 'http://localhost:8088'):
            headers = {} if origin is None else {'Origin': origin}
            self.assertEqual(self.client.post('/api/auth/login', base_url=BASE, headers=headers, json={}).status_code, 403)
        self.assertEqual(self.client.get('/api/config', base_url='http://evil.invalid:8088').status_code, 403)
        self.assertEqual(self.client.get('/api/config', base_url=BASE, environ_overrides={'REMOTE_ADDR': '192.0.2.1'}).status_code, 403)
        self.assertEqual(self.get('/api/config').status_code, 200)

    def test_owned_video_report(self):
        self.assertEqual(self.login().status_code, 200)
        db = self.server.session_database
        for ident, owner in [('own', 'owner'), ('foreign', 'other')]:
            db.upsert_session(ident, name=ident, owner_id=owner, room_name='Lab', course_name='AI', source_type='video', source_label='clip.mp4')
            db.finish_session(ident, duration_seconds=10)
        self.assertEqual([row['id'] for row in self.get('/api/sessions').json['sessions']], ['own'])
        self.assertEqual(self.get('/api/export/own').json['tracking']['session']['name'], 'own')
        self.assertEqual(self.get('/api/export/foreign').status_code, 404)

    def test_waiting_write_checks_the_session_after_password_reset(self):
        from local_auth import hash_password, local_mutation_guard
        from session_database import SessionDatabase

        self.assertEqual(self.login().status_code, 200)
        database = SessionDatabase(self.config.session_database_file)
        new_hash = hash_password('replacement-password-123')

        @contextmanager
        def guard_after_reset(directory):
            with local_mutation_guard(directory):
                self.assertTrue(database.reset_local_password(new_hash))
                yield

        with (patch.object(self.server, 'local_mutation_guard', side_effect=guard_after_reset),
              patch.object(self.server, '_set_source_for_owner') as start):
            response = self.post('/api/sources/pending/1', json={'source': 0})
        self.assertEqual((response.status_code, response.json['code']), (401, 'AUTH_REAUTH_REQUIRED'))
        start.assert_not_called()
        self.assertIsNone(database.get_session('pending'))

    def test_mutation_guard_is_shared_across_processes(self):
        from local_auth import local_mutation_guard

        child_script = '\n'.join((
            'import sys', 'sys.path.insert(0, sys.argv[1])', 'from local_auth import local_mutation_guard',
            'try:', '    with local_mutation_guard(sys.argv[2], timeout=0.15): print("entered")',
            'except TimeoutError: print("busy")',
        ))

        def child():
            result = subprocess.run(
                [sys.executable, '-c', child_script, os.path.join(ROOT, 'backend'), self.config.data_dir],
                env={**os.environ, 'CLASSMOOD_AUTH_MODE': 'local'}, check=True, timeout=15,
                capture_output=True, text=True,
            )
            return result.stdout.strip()

        with local_mutation_guard(self.config.data_dir):
            self.assertEqual(child(), 'busy')
        self.assertEqual(child(), 'entered')


class LocalAuthConfigTests(unittest.TestCase):
    def test_browser_camera_is_opt_in_and_requires_local_auth(self):
        import app_config

        with tempfile.TemporaryDirectory() as base:
            default = app_config.load_config(base, {'CLASSMOOD_AUTH_MODE': 'local'})
            docker = app_config.load_config(base, {
                'CLASSMOOD_AUTH_MODE': 'local', 'CLASSMOOD_VIDEO_ONLY': 'true',
                'CLASSMOOD_BROWSER_CAMERA': 'true',
            })
            disabled = app_config.load_config(base, {'CLASSMOOD_BROWSER_CAMERA': 'true'})
        self.assertTrue(default.webcam_enabled)
        self.assertFalse(default.browser_camera_enabled)
        self.assertFalse(docker.webcam_enabled)
        self.assertTrue(docker.browser_camera_enabled)
        self.assertFalse(disabled.browser_camera_enabled)

    def test_shell_selected_profile_does_not_read_dotenv(self):
        import app_config

        with tempfile.TemporaryDirectory() as base, patch.dict(os.environ, {
            'CLASSMOOD_AUTH_MODE': 'local', 'CLASSMOOD_HOST': '0.0.0.0', 'CLASSMOOD_PORT': '8089',
            'CLASSMOOD_SESSION_SECRET': 'ignored', 'SUPABASE_URL': 'incomplete-config',
        }, clear=True), patch.object(app_config, 'load_env_file') as dotenv:
            config = app_config.load_config(base)
        dotenv.assert_not_called()
        self.assertEqual((config.auth_mode, config.host, config.port), ('local', '127.0.0.1', 8089))
        self.assertEqual(config.session_secret, '')

    def test_reserved_local_database_cannot_link_to_an_old_database(self):
        import app_config

        with tempfile.TemporaryDirectory() as base:
            old = os.path.join(base, 'legacy.db')
            with open(old, 'wb') as handle:
                handle.write(b'legacy bytes')
            runtime = os.path.join(base, 'local_data')
            os.mkdir(runtime)
            try:
                os.link(old, os.path.join(runtime, 'classmood.db'))
            except OSError as error:
                self.skipTest(f'Hard links unavailable: {error}')
            with self.assertRaisesRegex(ValueError, 'linked paths'):
                app_config.load_config(base, {'CLASSMOOD_AUTH_MODE': 'local'})
            with open(old, 'rb') as handle:
                self.assertEqual(handle.read(), b'legacy bytes')


if __name__ == '__main__':
    unittest.main()
