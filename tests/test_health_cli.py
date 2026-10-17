"""CLI health and effective status are readonly and require no credentials."""
import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from core_helpers import canonical

from douyin_monitor import cli, runtime
from douyin_monitor.config import atomic_write_config
from douyin_monitor.domain import Observation, State
from douyin_monitor.storage import Store

A = 'MS4wLjABAAAA_FIXTURE'


class HealthCLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = canonical()
        self.config = self.root / 'config.json'
        atomic_write_config(self.config, self.cfg)
        self.state = self.root / 'data'
        self.state.mkdir()
        self.path = self.state / 'monitor.sqlite3'
        self.flags = ['--config', str(self.config), '--state-dir', str(self.state),
                      '--credentials', str(self.root / 'missing-credentials'),
                      '--log-dir', str(self.root / 'missing-logs'), '--json']

    def call(self, command):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([*self.flags, command])
        return code, json.loads(out.getvalue() or '{}'), err.getvalue()

    def fixture(self, *, stalled=False, stopped=False, stale=False, phase='waiting', unknown=False):
        now = time.time()
        db = Store(self.path)
        self.addCleanup(db.close)
        db.bind(self.cfg)
        sample = now - (250 if stale else 10)
        s = State(mode='unknown' if unknown else 'recent', reason='login_expired' if unknown else '',
                  active_at=sample - 20, server_at=sample, last_attempt_at=sample,
                  last_success_at=sample, next_delay=600 if unknown else 60)
        db.save(s, {'observed_at': sample}, [], {**self.cfg, **self.cfg['targets'][0]})
        future_due = now + (600 if unknown else 60)
        db.runtime_metadata(status='stopped' if stopped else 'running', heartbeat_at=now,
                            started_at=now - 500, stopped_at=now if stopped else None,
                            collector={'version': 1, 'phase': phase,
                                       'updated_at': now - 200 if stalled else now,
                                       'deadline_at': now - 100 if stalled else future_due + 90,
                                       'last_completed_at': sample, 'next_due_at': future_due,
                                       'active_target': A if phase == 'presence' else None,
                                       'enabled_targets': [A], 'poll_seconds': 60, 'request_timeout': 12})
        return db

    def test_missing_database_health_fails_without_creating_files_or_secrets(self):
        before = set(self.root.rglob('*'))
        code, result, _ = self.call('health')
        self.assertEqual(code, 1)
        self.assertIs(result.get('healthy'), False)
        self.assertEqual(set(self.root.rglob('*')), before)

    def test_current_healthy_status_contains_effective_and_recorded_mode(self):
        self.fixture()
        code, result, err = self.call('health')
        self.assertEqual(code, 0, err)
        self.assertIs(result['healthy'], True)
        code, result, _ = self.call('status')
        self.assertEqual(code, 0)
        self.assertEqual(result['targets'][A].get('recorded_mode'), 'recent')
        self.assertEqual(result['targets'][A]['mode'], 'recent')
        self.assertTrue(result['health']['collector']['healthy'])

    def test_live_heartbeat_with_stalled_collection_is_unhealthy_and_unknown(self):
        db = self.fixture(stalled=True, phase='presence')
        before = db.db.execute('SELECT payload FROM state WHERE target=?', (A,)).fetchone()[0]
        code, result, _ = self.call('health')
        self.assertEqual(code, 1)
        self.assertFalse(result['healthy'])
        code, result, _ = self.call('status')
        self.assertEqual(code, 0)
        self.assertEqual(result['targets'][A]['mode'], 'unknown')
        self.assertEqual(result['targets'][A]['recorded_mode'], 'recent')
        self.assertEqual(db.db.execute('SELECT payload FROM state WHERE target=?', (A,)).fetchone()[0], before)
        self.assertEqual(db.status()['outbox'], {})

    def test_stopped_or_stale_data_is_never_current_recent(self):
        for key in ('stopped', 'stale'):
            with self.subTest(key=key):
                self.fixture(stopped=key == 'stopped', stale=key == 'stale')
                _, result, _ = self.call('status')
                self.assertEqual(result['targets'][A]['mode'], 'unknown')
                self.assertEqual(result['targets'][A]['recorded_mode'], 'recent')

    def test_normal_login_backoff_does_not_fail_collector_health(self):
        self.fixture(unknown=True)
        code, result, err = self.call('health')
        self.assertEqual(code, 0, err)
        self.assertTrue(result['healthy'])
        self.assertEqual(result['targets'][A]['effective_mode'], 'unknown')

    def test_doctor_exposes_same_health_without_network_or_credentials(self):
        self.fixture(stalled=True, phase='presence')
        _, result, _ = self.call('doctor')
        self.assertFalse(result['network_checked'])
        self.assertIn('health', result['database'])
        self.assertFalse(result['database']['health']['healthy'])
        self.assertEqual(result['database']['targets'][A]['mode'], 'unknown')
        self.assertFalse((self.root / 'missing-credentials').exists())
        self.assertFalse((self.root / 'missing-logs').exists())


class RuntimeFreshnessTests(unittest.TestCase):
    def test_stale_response_is_unknown_not_offline(self):
        now = 1792230000
        state = State(mode='recent', active_at=now - 550, server_at=now - 50, last_success_at=now - 50)
        events = runtime._advance(state, Observation(now - 900, now - 200), None, now, canonical())
        # Monotonic ordering also rejects this sample; freshness must be checked first.
        self.assertEqual(state.mode, 'unknown')
        self.assertEqual(state.reason, 'server_clock_invalid')
        self.assertFalse(any(e['kind'] == 'offline' for e in events))
        self.assertEqual(state.active_at, now - 550)

    def test_first_stale_sample_never_establishes_recent_or_inactive(self):
        now = 1792230000
        state = State()
        events = runtime._advance(state, Observation(now - 200, now - 200), None, now, canonical())
        self.assertEqual(state.mode, 'unknown')
        self.assertEqual(state.reason, 'server_clock_invalid')
        self.assertEqual(state.last_success_at, 0)
        self.assertEqual([e['kind'] for e in events], ['unknown'])

    def test_fresh_response_with_old_activity_is_still_valid_inactive(self):
        now = 1792230000
        state = State()
        runtime._advance(state, Observation(now - 900, now), None, now, canonical())
        self.assertEqual(state.mode, 'inactive')
        self.assertEqual(state.reason, '')

    def test_unreasonable_future_server_does_not_establish_recent(self):
        now = 1792230000
        state = State()
        runtime._advance(state, Observation(now, now + 61), None, now, canonical())
        self.assertEqual(state.mode, 'unknown')
        self.assertEqual(state.reason, 'server_clock_invalid')

    def test_same_fresh_response_is_not_rejected_for_unchanged_activity(self):
        now = 1792230000
        state = State(mode='recent', active_at=now - 120, server_at=now - 60, last_success_at=now - 60)
        runtime._advance(state, Observation(now - 120, now), None, now, canonical())
        self.assertEqual(state.mode, 'recent')
        self.assertEqual(state.last_success_at, now)


if __name__ == '__main__':
    unittest.main()
