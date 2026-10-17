"""Read-only history diagnostics: no new presence or notification semantics."""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from douyin_monitor import cli
from douyin_monitor.config import atomic_write_config, load_config
from douyin_monitor.diagnostics import analyze_observations, diagnostic_snapshot
from douyin_monitor.storage import Store

BASE = 1700000000
TARGET = 'MS4wLjABAAAA_DIAGNOSTIC'
SECOND = 'MS4wLjABAAAA_SECOND'
CFG = {'observer_uid': '123', 'target': TARGET, 'label': '测试目标', 'chat_id': 1}
ROOT = Path(__file__).resolve().parents[1]


def sample(at, active=None, **changes):
    return {'observed_at': BASE + at, 'returned_active_at': BASE + (at - 10 if active is None else active),
            'server_at': BASE + at, 'mode': 'recent', 'reason': '', **changes}


class DiagnosticRulesTests(unittest.TestCase):
    def analyze(self, rows, now=120, **kwargs):
        return analyze_observations(rows, now=BASE + now, poll_seconds=60, **kwargs)

    def test_first_sample_is_baseline_not_advance(self):
        result = self.analyze([sample(60)])
        self.assertEqual(result['progress'], 'baseline')
        self.assertIsNone(result['advanced_since_previous'])
        self.assertIsNone(result['seconds_since_last_advance'])
        self.assertEqual(result['response_freshness'], 'fresh')

    def test_advance_uses_observation_time_not_activity_time(self):
        result = self.analyze([sample(0, -100), sample(60, -40)])
        self.assertEqual(result['progress'], 'advanced')
        self.assertIs(result['advanced_since_previous'], True)
        self.assertEqual(result['last_advance_observed_at'], BASE + 60)
        self.assertEqual(result['seconds_since_last_advance'], 60)
        self.assertEqual(result['advance_seconds'], 60)

    def test_unchanged_does_not_reset_last_advance(self):
        result = self.analyze([sample(0, -100), sample(60, -40), sample(120, -40)], now=130)
        self.assertEqual(result['progress'], 'unchanged')
        self.assertIs(result['advanced_since_previous'], False)
        self.assertEqual(result['seconds_since_last_advance'], 70)
        self.assertEqual(result['unchanged_comparisons'], 1)
        self.assertTrue(result['continuous_since_last_advance'])

    def test_no_advance_in_window_is_unknown_not_window_age(self):
        result = self.analyze([sample(0, -100), sample(60, -100)], history_truncated=True)
        self.assertIsNone(result['last_advance_observed_at'])
        self.assertIsNone(result['seconds_since_last_advance'])
        self.assertTrue(result['history_truncated'])

    def test_latest_failed_sample_does_not_show_fresh_success(self):
        result = self.analyze([sample(0), sample(60), sample(120, returned_active_at=None,
            server_at=None, mode='unknown', reason='network_timeout')])
        self.assertEqual(result['progress'], 'unavailable')
        self.assertEqual(result['response_freshness'], 'unavailable')
        self.assertEqual(result['latest_reason'], 'network_timeout')
        self.assertEqual(result['last_valid_response_age_seconds'], 60)
        self.assertFalse(result['continuous_since_last_advance'])

    def test_recovery_does_not_bridge_unknown_as_fresh_advance(self):
        result = self.analyze([sample(0), sample(60, returned_active_at=None, server_at=None,
            mode='unknown', reason='network_timeout'), sample(120)])
        self.assertEqual(result['progress'], 'gap')
        self.assertIsNone(result['advanced_since_previous'])
        self.assertIsNone(result['last_advance_observed_at'])
        self.assertEqual(result['response_freshness'], 'fresh')

    def test_gap_breaks_comparison_but_retains_old_observed_advance(self):
        result = self.analyze([sample(0), sample(60), sample(500)], now=510)
        self.assertEqual(result['progress'], 'gap')
        self.assertEqual(result['seconds_since_last_advance'], 450)
        self.assertFalse(result['continuous_since_last_advance'])

    def test_regression_is_not_a_new_baseline_rebound_advance(self):
        result = self.analyze([sample(0, -100), sample(60, -200), sample(120, -100)])
        self.assertEqual(result['progress'], 'gap')
        self.assertIsNone(result['last_advance_observed_at'])
        result = self.analyze([sample(0, -100), sample(60, -200)])
        self.assertEqual(result['progress'], 'regressed')
        self.assertEqual(result['response_freshness'], 'unavailable')

    def test_server_response_reordering_breaks_comparison(self):
        result = self.analyze([sample(60), sample(120, server_at=BASE + 50)])
        self.assertEqual(result['progress'], 'out_of_order')
        self.assertEqual(result['response_freshness'], 'unavailable')

    def test_clock_rollback_not_hidden_by_sorting(self):
        result = self.analyze([sample(60), sample(50)], now=120)
        self.assertEqual(result['progress'], 'out_of_order')

    def test_stale_success_not_masked_by_activity(self):
        result = self.analyze([sample(0)], now=181)
        self.assertEqual(result['response_freshness'], 'stale')
        self.assertEqual(result['freshness_limit_seconds'], 180)
        self.assertEqual(result['latest_sample_age_seconds'], 181)

    def test_recent_poll_with_old_server_time_is_stale(self):
        result = self.analyze([sample(120, -200, server_at=BASE - 100)])
        self.assertEqual(result['response_freshness'], 'stale')

    def test_inactive_timestamp_can_have_fresh_response(self):
        result = self.analyze([sample(120, -10000, mode='inactive')])
        self.assertEqual(result['response_freshness'], 'fresh')

    def test_clock_anomaly_is_not_fresh_or_negative_age(self):
        result = self.analyze([sample(120, server_at=BASE + 1000)])
        self.assertEqual(result['response_freshness'], 'clock_anomaly')
        self.assertIsNone(result['response_age_seconds'])

    def test_empty_and_bad_fields_are_safe(self):
        self.assertEqual(self.analyze([])['response_freshness'], 'unavailable')
        for bad in (None, True, float('nan'), float('inf'), 'SECRET', 0):
            with self.subTest(bad=type(bad).__name__):
                result = self.analyze([sample(60, returned_active_at=bad)])
                self.assertEqual(result['progress'], 'unavailable')
                self.assertNotIn('SECRET', json.dumps(result, allow_nan=False))

    def test_input_unchanged_and_threshold_respects_config(self):
        rows = [sample(0), sample(60)]
        before = copy.deepcopy(rows)
        analyze_observations(rows, now=BASE + 70, poll_seconds=120)
        self.assertEqual(rows, before)
        result = analyze_observations(rows, now=BASE + 70, poll_seconds=120)
        self.assertEqual(result['freshness_limit_seconds'], 360)

    def test_paused_or_truncated_history_cannot_invent_progress(self):
        result = self.analyze([sample(0), sample(60, reason='sampling_gap')])
        self.assertEqual(result['progress'], 'unavailable')

    def test_historical_stale_response_keeps_gap_after_recovery(self):
        rows = [sample(0), sample(60), sample(180, 50, server_at=BASE + 60),
                sample(300, 50, server_at=BASE + 60)]
        self.assertFalse(self.analyze(rows, now=300)['continuous_since_last_advance'])
        recovered = self.analyze(rows + [sample(360, 50)], now=360)
        self.assertEqual(recovered['response_freshness'], 'fresh')
        self.assertEqual(recovered['progress'], 'gap')
        self.assertFalse(recovered['continuous_since_last_advance'])

    def test_local_future_sample_after_clock_rollback_is_unknown_age(self):
        result = self.analyze([sample(0), sample(60)], now=-60)
        self.assertEqual(result['response_freshness'], 'clock_anomaly')
        self.assertIsNone(result['latest_sample_age_seconds'])
        self.assertIsNone(result['seconds_since_last_advance'])
        self.assertIsNone(result['advanced_since_previous'])

    def test_server_time_after_request_start_is_normal(self):
        result = self.analyze([sample(0, server_at=BASE + 10),
                               sample(60, server_at=BASE + 72)], now=80)
        self.assertEqual(result['response_freshness'], 'fresh')
        self.assertEqual(result['response_age_seconds'], 8)

    def test_future_server_time_is_not_clamped_to_zero(self):
        result = self.analyze([sample(60, server_at=BASE + 140)], now=120)
        self.assertEqual(result['response_freshness'], 'clock_anomaly')
        self.assertIsNone(result['response_age_seconds'])

    def test_huge_numeric_payload_is_unknown_not_overflow(self):
        result = self.analyze([sample(60, returned_active_at=10 ** 400)])
        self.assertEqual(result['progress'], 'unavailable')


class DiagnosticIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / 'config.json'
        atomic_write_config(self.config, CFG)
        self.cfg = load_config(self.config)
        self.data = self.root / 'data'
        self.db_path = self.data / 'monitor.sqlite3'
        self.flags = ['--config', str(self.config), '--state-dir', str(self.data),
                      '--credentials', str(self.root / 'NO_CREDENTIALS'), '--log-dir', str(self.root / 'logs')]

    def fixture(self, rows=None):
        self.data.mkdir()
        store = Store(self.db_path)
        store.bind(self.cfg)
        with store.db:
            for row in rows or [sample(0), sample(60), sample(120, 50)]:
                store.db.execute('INSERT INTO observations(observed_at,payload,target) VALUES(?,?,?)',
                                 (row['observed_at'], json.dumps(row), TARGET))
        store.close()

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([*self.flags, *args])
        return code, out.getvalue(), err.getvalue()

    def test_uninitialized_does_not_create_files(self):
        for json_flag in ([], ['--json']):
            code, out, err = self.call(*json_flag, 'diagnostics')
            self.assertEqual(code, 0, err)
            if json_flag:
                result = json.loads(out)
                self.assertFalse(result['initialized'])
                self.assertIsNone(result['targets'][0]['seconds_since_last_advance'])
            else:
                self.assertIn('无历史样本', out)
        self.assertFalse(self.data.exists())
        self.assertFalse((self.root / 'logs').exists())

    def test_read_only_snapshot_and_cli_no_network_or_credentials(self):
        self.fixture()
        before = self.db_path.read_bytes()
        with patch.object(cli, 'read_secret', side_effect=AssertionError('must not read secrets')), \
             patch('socket.socket', side_effect=AssertionError('must not use network')):
            code, out, err = self.call('--json', 'diagnostics')
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertTrue(result['read_only'])
        self.assertFalse(result['network_checked'])
        self.assertEqual(result['targets'][0]['progress'], 'unchanged')
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertFalse((self.data / 'monitor.lock').exists())
        self.assertFalse((self.root / 'logs').exists())

    def test_diagnostics_works_while_instance_lock_is_held(self):
        from douyin_monitor.locking import InstanceLock
        self.fixture()
        with InstanceLock(self.data / 'monitor.lock'):
            self.assertEqual(self.call('diagnostics')[0], 0)

    def test_target_filter_limit_and_history_truncation(self):
        self.fixture()
        result = diagnostic_snapshot(self.db_path, self.cfg, target=TARGET, limit=2, now=BASE + 130)
        row = result['targets'][0]
        self.assertEqual(row['samples_examined'], 2)
        self.assertTrue(row['history_truncated'])
        self.assertIsNone(row['last_advance_observed_at'])
        with self.assertRaises(ValueError):
            diagnostic_snapshot(self.db_path, self.cfg, target=SECOND)
        with self.assertRaises(ValueError):
            diagnostic_snapshot(self.db_path, self.cfg, limit=0)

    def test_multiple_targets_are_not_compared_across_accounts(self):
        self.fixture()
        self.cfg['targets'].append({'target': SECOND, 'label': 'second', 'enabled': False})
        result = diagnostic_snapshot(self.db_path, self.cfg, now=BASE + 130)
        self.assertEqual(len(result['targets']), 2)
        self.assertFalse(result['targets'][1]['enabled'])
        self.assertEqual(result['targets'][1]['progress'], 'no_data')

    def test_corrupt_payload_is_unknown_not_crash_or_secret_dump(self):
        self.fixture()
        store = Store(self.db_path)
        with store.db:
            store.db.execute('UPDATE observations SET payload=? WHERE id=(SELECT MAX(id) FROM observations)', ('SECRET_INVALID_JSON',))
        store.close()
        result = diagnostic_snapshot(self.db_path, self.cfg, now=BASE + 130)
        self.assertEqual(result['targets'][0]['progress'], 'unavailable')
        self.assertNotIn('SECRET', json.dumps(result))

    def test_human_output_has_three_requested_diagnostics_and_limits(self):
        self.fixture()
        code, out, err = self.call('diagnostics', '--limit', '2')
        self.assertEqual(code, 0, err)
        for text in ('活跃时间推进', '距上次观测推进', '响应新鲜度', '不代表下线', '截断'):
            self.assertIn(text, out)
        self.assertNotIn(TARGET, out)
        self.assertEqual(self.call('diagnostics', '--limit', '0')[0], 2)

    def test_real_subprocess_and_help(self):
        self.fixture()
        for args in (['diagnostics', '--help'], ['--json', 'diagnostics']):
            result = subprocess.run([sys.executable, '-m', 'douyin_monitor', *self.flags, *args],
                cwd=ROOT, env={**os.environ, 'PYTHONPATH': str(ROOT / 'src')}, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['targets'][0]['samples_examined'], 3)

    def test_existing_status_output_is_unchanged(self):
        self.fixture()
        before = self.call('--json', 'status')[1]
        self.call('diagnostics')
        self.assertEqual(self.call('--json', 'status')[1], before)

    def test_rejects_unrelated_or_unsupported_database(self):
        import sqlite3
        self.data.mkdir()
        with sqlite3.connect(self.db_path) as db:
            db.execute('CREATE TABLE unrelated(value TEXT)')
        code, out, err = self.call('diagnostics')
        self.assertEqual(code, 1)
        self.assertIn('operation_failed', err)
