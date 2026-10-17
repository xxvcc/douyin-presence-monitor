"""Collector progress is independent of its liveness heartbeat; synthetic only."""
import io
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from core_helpers import canonical

from douyin_monitor import runtime
from douyin_monitor.domain import Observation, Problem
from douyin_monitor.storage import Store, status_snapshot

A = 'MS4wLjABAAAA_FIXTURE'


class ProgressMetadataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / 'state'
        self.state.mkdir()
        self.path = self.state / 'monitor.sqlite3'
        self.cfg = canonical()
        for name, value in [('douyin_session', '0' * 32), ('telegram_token', '123:SYNTHETIC')]:
            (self.root / name).write_text(value)
            (self.root / name).chmod(0o600)

    def run_once(self, client):
        with patch.object(runtime, 'DouyinClient', return_value=client), patch.object(runtime, 'REQUEST_SPACING', 0), redirect_stdout(io.StringIO()):
            return runtime.run(self.cfg, self.root, self.state, self.root / 'logs', once=True, no_notify=True)

    def test_network_boundaries_persist_stage_before_call_and_completion(self):
        seen = []
        path = self.path

        class Client:
            def verify_identity(self, uid):
                seen.append(status_snapshot(path)['runtime'].get('collector'))

            def presence(self, target):
                seen.append(status_snapshot(path)['runtime'].get('collector'))
                now = time.time()
                return Observation(now, now)

        self.assertEqual(self.run_once(Client()), 0)
        self.assertTrue(all(isinstance(x, dict) for x in seen), seen)
        self.assertEqual([x['phase'] for x in seen], ['identity', 'presence'])
        self.assertEqual(seen[1]['active_target'], A)
        self.assertEqual(seen[1]['enabled_targets'], [A])
        self.assertGreaterEqual(seen[1]['deadline_at'] - seen[1]['updated_at'], 90)
        after = status_snapshot(path)['runtime']['collector']
        self.assertEqual(after['phase'], 'stopped')
        self.assertIsNotNone(after['last_completed_at'])
        self.assertIsNone(after['deadline_at'])

    def test_shared_identity_failure_counts_completed_attempt_not_last_success(self):
        class Client:
            def verify_identity(self, uid):
                raise Problem('login_expired')

            def presence(self, target):
                raise AssertionError('identity gate')

        self.run_once(Client())
        snap = status_snapshot(self.path)
        self.assertIsNotNone(snap['runtime'].get('collector', {}).get('last_completed_at'))
        self.assertEqual(snap['targets'][A]['last_success_at'], 0)
        self.assertEqual(snap['targets'][A]['reason'], 'login_expired')

    def test_heartbeat_cannot_extend_collector_deadline(self):
        db = Store(self.path)
        self.addCleanup(db.close)
        now = time.time()
        progress = {'version': 1, 'phase': 'presence', 'updated_at': now - 200,
                    'deadline_at': now - 100, 'last_completed_at': None}
        db.runtime_metadata(collector=progress)
        stop = threading.Event()
        worker = threading.Thread(target=runtime._heartbeat, args=(self.path, stop))
        with patch.object(runtime, 'HEARTBEAT_SECONDS', .01):
            worker.start()
            try:
                for _ in range(100):
                    if db.status()['runtime']['heartbeat_at']:
                        break
                    time.sleep(.01)
                self.assertIsNotNone(db.status()['runtime']['heartbeat_at'])
                self.assertEqual(db.status()['runtime']['collector'], progress)
            finally:
                stop.set()
                worker.join(3)
        self.assertFalse(worker.is_alive())

    def test_stage_wait_budget_respects_real_next_due(self):
        db = Store(self.path)
        self.addCleanup(db.close)
        with patch.object(runtime.time, 'time', return_value=1000):
            progress = runtime.CollectorProgress(db, self.cfg, self.cfg['targets'])
            progress.mark('waiting', next_due_at=1600)
        value = db.status()['runtime']['collector']
        self.assertEqual(value['next_due_at'], 1600)
        self.assertEqual(value['deadline_at'], 1690)
        self.assertIsNone(value['last_completed_at'])

    def test_no_targets_idle_has_no_fake_deadline(self):
        db = Store(self.path)
        self.addCleanup(db.close)
        with patch.object(runtime.time, 'time', return_value=1000):
            progress = runtime.CollectorProgress(db, self.cfg, [])
            progress.mark('idle')
        value = db.status()['runtime']['collector']
        self.assertEqual(value['phase'], 'idle')
        self.assertEqual(value['enabled_targets'], [])
        self.assertIsNone(value['deadline_at'])

    def test_runtime_metadata_takes_write_lock_before_read_modify_write(self):
        db = Store(self.path)
        self.addCleanup(db.close)
        statements = []
        db.db.set_trace_callback(statements.append)
        db.runtime_metadata(heartbeat_at=1000)
        db.db.set_trace_callback(None)
        reads = [i for i, s in enumerate(statements) if s.startswith('SELECT value FROM meta')]
        begins = [i for i, s in enumerate(statements) if s == 'BEGIN IMMEDIATE']
        self.assertTrue(begins, statements)
        self.assertLess(begins[0], reads[0])

    def test_blocked_collector_with_live_heartbeat_fails_health(self):
        # Accelerated synthetic SLA: production still uses max(90, timeout*4).
        from douyin_monitor.health import health_report
        entered, release = threading.Event(), threading.Event()
        errors = []
        original = runtime.CollectorProgress

        def progress(*args):
            instance = original(*args)
            instance.budget = .15
            return instance

        class Client:
            def verify_identity(self, uid):
                pass

            def presence(self, target):
                entered.set()
                if not release.wait(5):
                    raise AssertionError('synthetic stalled call not released')
                now = time.time()
                return Observation(now, now)

        def run():
            try:
                runtime.run(self.cfg, self.root, self.state, self.root / 'logs', once=True, no_notify=True)
            except BaseException as error:  # noqa: BLE001 -- propagate fixture-thread failures to the test
                errors.append(error)
                entered.set()

        with patch.object(runtime, 'CollectorProgress', side_effect=progress), patch.object(runtime, 'DouyinClient', return_value=Client()), patch.object(runtime, 'HEARTBEAT_SECONDS', .02), redirect_stdout(io.StringIO()):
            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                deadline = time.monotonic() + 3
                report = {}
                while time.monotonic() < deadline:
                    report = health_report(status_snapshot(self.path), self.cfg)
                    if report['collector']['status'] == 'stalled':
                        break
                    time.sleep(.02)
                self.assertTrue(report['process']['healthy'], report)
                self.assertEqual(report['collector']['status'], 'stalled')
                self.assertFalse(report['healthy'])
                self.assertEqual(report['targets'][A]['effective_mode'], 'unknown')
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertFalse(errors, errors)
        self.assertEqual(status_snapshot(self.path)['samples'], 1)

    def test_two_writers_preserve_disjoint_runtime_keys(self):
        ready = threading.Barrier(2)
        errors = []
        db = Store(self.path)
        db.close()

        def writer(name):
            local = Store(self.path)
            try:
                for n in range(40):
                    ready.wait(timeout=5)
                    local.runtime_metadata(**{name: n})
            except BaseException as error:  # noqa: BLE001 -- preserve fixture failure and release the barrier
                errors.append(error)
                ready.abort()
            finally:
                local.close()

        workers = [threading.Thread(target=writer, args=(key,)) for key in ('heartbeat_test', 'progress_test')]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(10)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertFalse(errors, errors)
        value = status_snapshot(self.path)['runtime']
        self.assertEqual((value['heartbeat_test'], value['progress_test']), (39, 39))
        # No persistence schema/State payload changes are needed for progress.
        with self.path.open('rb') as source:
            self.assertEqual(source.read(16), b'SQLite format 3\x00')


if __name__ == '__main__':
    unittest.main()
