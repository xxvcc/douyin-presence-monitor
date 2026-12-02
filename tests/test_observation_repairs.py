"""Regression coverage for logging, indexed diagnostics and the runtime-only probe."""
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from douyin_monitor import observability as logs, storage
from douyin_monitor.config import validate_config
from douyin_monitor.diagnostics import analyze_observations, render_diagnostics
from douyin_monitor.domain import Observation, State
from douyin_monitor.health import health_report
from douyin_monitor.runtime import _advance, _sample_record
from tests.test_health_progress import NOW, snapshot


class AuditRegressionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.logs = self.directory / 'logs'

    def tearDown(self):
        logger = logging.getLogger('douyin_monitor')
        for handler in list(logger.handlers):
            if getattr(handler, '_dpm_handler', False):
                logger.removeHandler(handler)
                handler.close()

    def test_quiet_streams_expire_while_app_continues(self):
        logger = logs.setup_logging(self.logs, retention_days=1)
        logger.warning('old error')
        logging.getLogger('douyin_monitor.audit').info('old maintenance')
        for name in ('audit.log', 'error.log'):
            os.utime(self.logs / name, (1, 1))
        logger.info('current')
        self.assertEqual(logs.read_logs(self.logs, stream='audit'), [])
        self.assertEqual(logs.read_logs(self.logs, stream='error'), [])
        self.assertEqual(logs.read_logs(self.logs)[-1]['message'], 'current')
        os.utime(self.logs / 'app.log', (1, 1))
        logs.prune_logs(NOW)
        self.assertEqual(logs.read_logs(self.logs), [])

    def test_existing_shared_log_directory_keeps_its_mode(self):
        self.logs.mkdir()
        self.logs.chmod(0o750)
        with self.assertRaisesRegex(ValueError, '0700'):
            logs.setup_logging(self.logs)
        self.assertEqual(self.logs.stat().st_mode & 0o777, 0o750)
        self.assertEqual(list(self.logs.iterdir()), [])

    def test_crash_during_first_lock_publication_recovers_on_next_emit(self):
        logger = logs.setup_logging(self.logs)
        child = os.fork()
        if child == 0:
            try:
                with patch.object(logs.os, 'unlink', side_effect=lambda *a, **kw: os._exit(42)):
                    logger.info('interrupt after linking')
            finally:
                os._exit(1)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 42)
        lock = self.logs / '.writer.lock'
        before = lock.stat()
        self.assertEqual(before.st_nlink, 2)
        logger.info('next writer')
        self.assertEqual((lock.stat().st_ino, lock.stat().st_nlink), (before.st_ino, 1))
        self.assertEqual([r['message'] for r in logs.read_logs(self.logs)], ['next writer'])

    def test_follow_preserves_burst_duplicates_rotation_and_partial_record(self):
        self.logs.mkdir(mode=0o700)
        path = self.logs / 'app.log'
        def line(message):
            return (json.dumps({'timestamp': NOW, 'message': message}) + '\n').encode()
        path.write_bytes(line('early') + line('tail'))
        with patch.object(logs.time, 'sleep', side_effect=AssertionError('unexpected extra poll')) as sleep, \
                closing(logs.follow_logs(self.logs, limit=1)) as stream:
            self.assertEqual(next(stream)['message'], 'tail')
            with path.open('ab') as f:
                f.write(line('identical') * 3)
            path.rename(self.logs / 'app.log.20261201T000000000000Z.0000000000000001')
            path.write_bytes(line('middle'))
            path.rename(self.logs / 'app.log.20261201T000000000001Z.0000000000000002')
            path.write_bytes(line('last') + line('split')[:-2])
            sleep.side_effect = [None, None]
            self.assertEqual([next(stream)['message'] for _ in range(5)],
                             ['identical', 'identical', 'identical', 'middle', 'last'])
            with path.open('ab') as f:
                f.write(line('split')[-2:])
            self.assertEqual(next(stream)['message'], 'split')

    def test_existing_schema2_gains_index_and_probe_skips_history(self):
        path = self.directory / 'monitor.sqlite3'
        cfg = {'observer_uid': '1', 'chat_id': 1, 'thread_id': None, 'targets': []}
        with closing(storage.Store(path)) as store:
            store.bind(cfg)
            store.db.execute('DROP INDEX observations_target_id')
        with closing(storage.Store(path)) as store:
            store.bind(cfg)
            plan = store.db.execute(
                'EXPLAIN QUERY PLAN SELECT observed_at,payload FROM observations '
                'WHERE target=? ORDER BY id DESC LIMIT ?', ('absent', 1)).fetchall()
            self.assertIn('observations_target_id', str([row[3] for row in plan]))
            store.runtime_metadata(**snapshot()['runtime'])
        connect = sqlite3.connect
        forbidden = {'state', 'observations', 'outbox', 'events'}
        def deny_history_reads(*args, **kwargs):
            db = connect(*args, **kwargs)
            def authorize(action, table, column, dbname, trigger):
                if action == sqlite3.SQLITE_READ and table in forbidden:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(authorize)
            return db
        with patch.object(storage.sqlite3, 'connect', side_effect=deny_history_reads):
            self.assertTrue(health_report(storage.health_snapshot(path), now=NOW)['healthy'])
            forbidden.remove('state')
            self.assertTrue(health_report(storage.health_snapshot(path, include_targets=True), now=NOW)['healthy'])

    def test_real_persisted_regressions_report_the_specific_progress(self):
        cfg = validate_config({'observer_uid': '1', 'chat_id': 1, 'targets': []})
        for expected, observed, label in [
                ('regressed', Observation(NOW - 21, NOW + 30), '活跃时间倒退'),
                ('out_of_order', Observation(NOW - 20, NOW - 1), '响应时间倒退')]:
            state = State()
            first = Observation(NOW - 20, NOW)
            _advance(state, first, None, NOW, cfg)
            samples = [_sample_record(state, first, NOW)]
            _advance(state, observed, None, NOW + 30, cfg)
            samples.append(_sample_record(state, observed, NOW + 30))
            report = analyze_observations(samples, now=NOW + 30, poll_seconds=60)
            self.assertEqual(report['progress'], expected)
            text = render_diagnostics({'generated_at': NOW, 'targets': [
                {**report, 'label': 'test', 'enabled': True}]})
            self.assertIn(label, text)
            third = Observation(NOW + 40, NOW + 60)
            _advance(state, third, None, NOW + 60, cfg)
            samples.append(_sample_record(state, third, NOW + 60))
            self.assertEqual(analyze_observations(samples, now=NOW + 60,
                                                  poll_seconds=60)['progress'], 'gap')

    def test_capacity_changes_comparison_gap_only(self):
        data = snapshot()
        data['runtime']['started_at'] = NOW - 1000
        data['runtime']['collector'].update(
            poll_seconds=30, enabled_targets=['a'] + [f't{i}' for i in range(99)])
        previous = NOW - 100
        data['targets']['a'].update(last_success_at=previous, server_at=previous, active_at=previous)
        view = health_report(data, now=NOW)['targets']['a']
        self.assertEqual((view['effective_mode'], view['response_freshness'], view['reason']),
                         ('unknown', 'stale', 'awaiting_scheduled_sample'))
        data['targets']['a'].update(last_success_at=NOW - 10)
        self.assertEqual(health_report(data, now=NOW)['targets']['a']['reason'], 'stale_response')
        samples = [{'observed_at': t, 'returned_active_at': t, 'server_at': t, 'mode': 'recent'}
                   for t in (previous, NOW)]
        result = analyze_observations(samples, now=NOW, poll_seconds=30, enabled_count=100)
        self.assertEqual(result['progress'], 'advanced')
        self.assertEqual(result['freshness_limit_seconds'], 90)
        self.assertEqual(result['comparison_gap_limit_seconds'], 300)
        cfg = validate_config({'observer_uid': '1', 'chat_id': 1, 'poll_seconds': 30,
                               'targets': [{'target': f'example_target_{i}', 'label': str(i),
                                            'enabled': True} for i in range(100)]})
        state = State()
        _advance(state, Observation(previous - 900, previous), None, previous, cfg)
        events = _advance(state, Observation(NOW, NOW), None, NOW, cfg)
        self.assertEqual([event['kind'] for event in events], ['online'])
