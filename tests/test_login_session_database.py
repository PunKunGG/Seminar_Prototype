import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'backend')))
from session_database import SessionDatabase


# Matrix: PRD:12 and ARCHITECTURE:13, plus requested terminal/account semantics.
# Persistence/isolation: test_restart_binding_and_round (missing, create, restart,
# foreign owner, unrelated round); no numeric boundary applies.
# Seven-day idle: test_deadline_and_terminal (before, exact, rollback, activity).
# Concurrent lifecycle: test_concurrent_bootstrap_logout_activity (both orderings,
# terminal invariant); clock boundary covered separately. Results: run unittest.
DAY = 24 * 60 * 60
IDLE = 7 * DAY


class LoginSessionDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'isolated.db')
        self.a = SessionDatabase(self.path)
        self.b = SessionDatabase(self.path)

    def test_restart_binding_and_round(self):
        self.a.upsert_session('round', name='Lesson', room_name='Room',
                              course_name='Course', source_type='video',
                              source_label='source', owner_id='alice')
        before = self.a.get_session('round')
        self.assertEqual(self.a.login_session_status('one', 'alice', 1000), ('missing', None))
        self.assertEqual(self.a.update_login_session('one', 'alice', 1000, allow_create=True),
                         ('active', 1000 + IDLE))
        self.assertEqual(self.b.login_session_status('one', 'bob', 1000), ('invalid', None))
        self.assertEqual(self.b.update_login_session('one', 'bob', 1100, allow_create=True, activity=True),
                         ('invalid', None))
        self.b.revoke_login_session('one', 'bob', 1100)
        self.assertEqual(self.b.update_login_session('one', 'alice', 1100, activity=True),
                         ('active', 1100 + IDLE))
        reopened = SessionDatabase(self.path)
        self.assertEqual(reopened.login_session_status('one', 'alice', 1100), ('active', 1100 + IDLE))
        self.assertEqual(reopened.get_session('round'), before)
        reopened.revoke_login_session('one', 'alice', 1200)
        self.assertEqual(SessionDatabase(self.path).login_session_status('one', 'alice', 1200),
                         ('revoked', 1100 + IDLE))
        self.assertEqual(reopened.get_session('round'), before)

    def test_deadline_and_terminal(self):
        start = 1000
        self.a.update_login_session('exp', 'alice', start, allow_create=True)
        self.assertEqual(self.b.login_session_status('exp', 'alice', start + IDLE - 1),
                         ('active', start + IDLE))
        self.assertEqual(self.b.login_session_status('exp', 'alice', start + IDLE),
                         ('expired', start + IDLE))
        self.assertEqual(self.a.update_login_session('exp', 'alice', start, allow_create=True, activity=True),
                         ('expired', start + IDLE))
        self.a.revoke_login_session('rev', 'alice', start)
        self.assertEqual(self.b.update_login_session('rev', 'alice', start - 1, allow_create=True, activity=True),
                         ('revoked', start + IDLE))
        self.assertEqual(SessionDatabase(self.path).login_session_status('exp', 'alice', start),
                         ('expired', start + IDLE))

    def test_concurrent_bootstrap_logout_activity(self):
        for iteration in range(10):
            login = f'race-{iteration}'
            barrier = threading.Barrier(3)

            def run(action):
                barrier.wait(timeout=5)
                return action()

            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [pool.submit(run, action) for action in (
                    lambda: self.a.update_login_session(login, 'alice', 1000, allow_create=True),
                    lambda: self.b.update_login_session(login, 'alice', 1100, activity=True),
                    lambda: self.b.revoke_login_session(login, 'alice', 1100),
                )]
                for future in futures:
                    future.result(timeout=20)
            state, deadline = SessionDatabase(self.path).login_session_status(login, 'alice', 1000)
            self.assertEqual(state, 'revoked')
            self.assertIn(deadline, (1000 + IDLE, 1100 + IDLE))
            self.assertEqual(self.a.update_login_session(login, 'alice', 900, allow_create=True, activity=True),
                             ('revoked', deadline))


if __name__ == '__main__':
    unittest.main()
