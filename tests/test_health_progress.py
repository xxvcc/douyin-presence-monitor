"""Offline contract tests: scheduling health is separate from response freshness."""
import copy
import importlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

NOW = 1_800_000_000.0


def snapshot(*, now=NOW, phase='waiting'):
    return {'runtime': {
        'status': 'running', 'heartbeat_at': now, 'started_at': now - 120,
        'stopped_at': None,
        'collector': {
            'version': 1, 'phase': phase, 'updated_at': now - 10,
            'deadline_at': now + 140 if phase == 'waiting' else now + 80,
            'last_completed_at': now - 10, 'next_due_at': now + 50 if phase == 'waiting' else None,
            'enabled_targets': ['a'], 'active_target': None if phase == 'waiting' else 'a',
            'poll_seconds': 60, 'request_timeout': 12,
        }}, 'targets': {'a': {'mode': 'recent', 'active_at': now - 40,
                             'server_at': now - 10, 'last_success_at': now - 10}}}


def config(*targets):
    return {'poll_seconds': 60, 'targets': [
        {'target': target, 'enabled': enabled} for target, enabled in targets]}


class ProgressTests(unittest.TestCase):
    def report(self, data, cfg=None, now=NOW):
        return importlib.import_module('douyin_monitor.health').health_report(data, cfg, now=now)

    def test_public_contract_and_input_unchanged(self):
        data = snapshot()
        original = copy.deepcopy(data)
        report = self.report(data)
        self.assertTrue(report['healthy'])
        self.assertTrue(report['process']['healthy'])
        self.assertEqual(report['collector']['phase'], 'waiting')
        self.assertTrue({'healthy', 'status', 'reason', 'phase', 'deadline_at',
                         'last_completed_at'} <= report['collector'].keys())
        target = report['targets']['a']
        self.assertEqual(target['recorded_mode'], 'recent')
        self.assertEqual(target['effective_mode'], 'recent')
        self.assertEqual(target['response_freshness'], 'fresh')
        self.assertEqual(target['last_sample_age_seconds'], 10)
        self.assertEqual(target['response_age_seconds'], 10)
        self.assertEqual(target['reason'], '')
        self.assertEqual(data, original)
        json.dumps(report, allow_nan=False)

    def test_fresh_heartbeat_cannot_hide_stalled_collector(self):
        data = snapshot(phase='presence')
        data['runtime']['started_at'] = NOW - 1000
        data['runtime']['collector'].update(updated_at=NOW - 100, deadline_at=NOW - 10,
                                             last_completed_at=NOW - 100)
        report = self.report(data)
        self.assertTrue(report['process']['healthy'])
        self.assertFalse(report['healthy'])
        self.assertEqual(report['collector']['status'], 'stalled')
        self.assertEqual(report['targets']['a']['effective_mode'], 'unknown')

    def test_missing_metadata_fails_closed(self):
        for missing in [None, {}, [], 'secret string']:
            data = snapshot()
            data['runtime']['collector'] = missing
            report = self.report(data)
            self.assertFalse(report['healthy'])
            self.assertEqual(report['collector']['status'], 'unavailable')
            self.assertEqual(report['targets']['a']['effective_mode'], 'unknown')

    def test_long_login_rate_limit_and_network_waits_are_healthy(self):
        for delay in (600, 3600, 86400):
            for reason in ('login_expired', 'rate_limited', 'network_error'):
                data = snapshot()
                data['runtime']['started_at'] = NOW - 10000
                data['runtime']['collector'].update(
                    updated_at=NOW - 900, last_completed_at=NOW - 900,
                    next_due_at=NOW + delay, deadline_at=NOW + delay + 90)
                data['targets']['a'].update(mode='unknown', reason=reason,
                                            last_success_at=NOW - 900, server_at=NOW - 900)
                report = self.report(data)
                self.assertTrue(report['healthy'], (delay, reason, report))
                self.assertEqual(report['targets']['a']['effective_mode'], 'unknown')

    def test_stopped_or_stale_process_never_displays_cached_recent(self):
        for patch in ({'status': 'stopped'}, {'stopped_at': NOW}, {'heartbeat_at': NOW - 91}):
            data = snapshot()
            data['runtime'].update(patch)
            report = self.report(data)
            self.assertFalse(report['healthy'])
            self.assertEqual(report['targets']['a']['recorded_mode'], 'recent')
            self.assertEqual(report['targets']['a']['effective_mode'], 'unknown')

    def test_restart_requires_current_process_and_target_completion(self):
        for started, completed in [(NOW - 5, None), (NOW - 5, NOW - 1), (NOW - 120, None)]:
            data = snapshot(phase='starting')
            data['runtime']['started_at'] = started
            data['runtime']['collector'].update(updated_at=NOW, deadline_at=NOW + 90,
                                                 active_target=None, last_completed_at=completed)
            report = self.report(data)
            self.assertTrue(report['healthy'], report)
            self.assertEqual(report['targets']['a']['effective_mode'], 'unknown')

    def test_initial_unknown_and_missing_target_never_promoted(self):
        for mode in ('initial', 'unknown', 'garbage'):
            data = snapshot()
            data['targets']['a']['mode'] = mode
            self.assertEqual(self.report(data)['targets']['a']['effective_mode'], 'unknown')
        data = snapshot()
        del data['targets']['a']
        self.assertEqual(self.report(data)['targets']['a']['effective_mode'], 'unknown')

    def test_multi_target_freshness_independent_of_scheduler(self):
        data = snapshot()
        data['runtime']['collector']['enabled_targets'].append('b')
        data['targets']['b'] = dict(data['targets']['a'], server_at=NOW - 1000, active_at=NOW - 1000)
        report = self.report(data)
        self.assertTrue(report['healthy'])
        self.assertEqual(report['targets']['a']['effective_mode'], 'recent')
        self.assertEqual(report['targets']['b']['effective_mode'], 'unknown')
        self.assertEqual(report['targets']['b']['response_freshness'], 'stale')
        data['targets']['a']['mode'] = 'inactive'
        self.assertEqual(self.report(data)['targets']['a']['effective_mode'], 'inactive')

    def test_all_paused_idle_and_deleted_history(self):
        data = snapshot(phase='idle')
        data['runtime']['collector'].update(enabled_targets=[], active_target=None,
                                             deadline_at=None, last_completed_at=None)
        report = self.report(data, config(('a', False)))
        self.assertTrue(report['healthy'])
        self.assertEqual(report['targets']['a']['reason'], 'paused')
        self.assertEqual(report['targets']['a']['effective_mode'], 'unknown')
        report = self.report(data, config())
        self.assertTrue(report['healthy'])
        self.assertEqual(report['targets']['a']['reason'], 'not_monitored')

    def test_paused_removed_targets_do_not_supply_stall_deadlines(self):
        data = snapshot(phase='presence')
        data['runtime']['collector'].update(updated_at=NOW - 100, deadline_at=NOW - 10,
                                             last_completed_at=NOW - 100)
        for cfg in (config(('a', False)), config()):
            self.assertTrue(self.report(data, cfg)['healthy'])
        data['runtime']['collector']['enabled_targets'].append('b')
        report = self.report(data, config(('a', False), ('b', True)))
        # A blocked shared collector still starves enabled b, even if a was paused.
        self.assertFalse(report['healthy'])
        self.assertEqual(report['targets']['b']['effective_mode'], 'unknown')

    def test_enabled_config_target_missing_from_collector_cannot_be_healthy(self):
        data = snapshot()
        report = self.report(data, config(('a', True), ('b', True)))
        self.assertFalse(report['healthy'])
        self.assertEqual(report['targets']['b']['effective_mode'], 'unknown')

    def test_synthetic_clock_and_exact_deadline(self):
        data = snapshot(now=1000, phase='identity')
        self.assertTrue(self.report(data, now=1080)['healthy'])
        data['runtime']['heartbeat_at'] = 1081
        self.assertFalse(self.report(data, now=1081)['healthy'])

    def test_all_working_phases_and_stopped(self):
        for phase in ('starting', 'identity', 'presence', 'commit', 'waiting'):
            with self.subTest(phase=phase):
                self.assertTrue(self.report(snapshot(phase=phase))['healthy'])
        data = snapshot(phase='stopped')
        data['runtime']['collector'].update(deadline_at=None, next_due_at=None, active_target=None)
        report = self.report(data)
        self.assertTrue(report['process']['healthy'])
        self.assertFalse(report['healthy'])
        self.assertEqual(report['collector']['status'], 'stopped')

    def test_working_stage_deadline_cannot_be_arbitrarily_extended(self):
        for phase in ('starting', 'identity', 'presence', 'commit'):
            for deadline in (None, NOW + 10000, NOW - 10):
                data = snapshot(phase=phase)
                data['runtime']['collector']['deadline_at'] = deadline
                self.assertFalse(self.report(data)['healthy'])
        data = snapshot(phase='presence')
        data['runtime']['collector'].update(request_timeout=120, deadline_at=NOW + 470)
        self.assertTrue(self.report(data)['healthy'])

    def test_expired_wait_stalls_and_idle_with_enabled_targets_is_invalid(self):
        data = snapshot()
        data['runtime']['started_at'] = NOW - 1000
        data['runtime']['collector'].update(updated_at=NOW - 500, last_completed_at=NOW - 500,
                                             next_due_at=NOW - 100, deadline_at=NOW - 10)
        self.assertEqual(self.report(data)['collector']['status'], 'stalled')
        data['runtime']['collector'].update(phase='idle', next_due_at=None, deadline_at=None)
        self.assertFalse(self.report(data)['healthy'])

    def test_runtime_clock_rollback_and_missing_epoch_fail_closed(self):
        for patch in ({'started_at': None}, {'started_at': NOW + 1}, {'heartbeat_at': NOW + 1}):
            data = snapshot()
            data['runtime'].update(patch)
            self.assertFalse(self.report(data)['healthy'])

    def test_disabled_cfg_overrides_startup_but_invalid_metadata_still_fails(self):
        data = snapshot()
        report = self.report(data, config(('a', False), ('new', True)))
        self.assertEqual(report['targets']['a']['reason'], 'paused')
        self.assertEqual(report['targets']['new']['effective_mode'], 'unknown')
        data['runtime']['collector']['updated_at'] = float('nan')
        self.assertFalse(self.report(data, config())['healthy'])

    def test_invalid_config_fails_closed(self):
        for cfg in ({}, [], {'targets': None}, {'targets': [None]},
                    {'targets': [{'target': [], 'enabled': True}]},
                    {'targets': [{'target': 'a', 'enabled': 1}]}):
            self.assertFalse(self.report(snapshot(), cfg)['healthy'])

    def test_phase_and_time_metadata_invalid(self):
        patches = [
            {'phase': 'fetching'}, {'phase': []}, {'version': True}, {'version': 2},
            {'updated_at': NOW + 1}, {'updated_at': NOW - 121},
            {'last_completed_at': NOW + 1}, {'last_completed_at': NOW - 121},
            {'next_due_at': None}, {'next_due_at': NOW - 20},
            {'deadline_at': NOW + 10000}, {'deadline_at': NOW - 11},
            {'enabled_targets': 'a'}, {'enabled_targets': ['a', 'a']},
            {'enabled_targets': [False]}, {'active_target': []}, {'active_target': 'other'},
            {'poll_seconds': 0}, {'poll_seconds': 1e308}, {'request_timeout': 1e308},
        ]
        for patch in patches:
            with self.subTest(patch=patch):
                data = snapshot()
                data['runtime']['collector'].update(patch)
                report = self.report(data)
                self.assertFalse(report['healthy'])
                json.dumps(report, allow_nan=False)

    def test_each_required_metadata_field_is_required(self):
        for field in snapshot()['runtime']['collector']:
            with self.subTest(field=field):
                data = snapshot()
                del data['runtime']['collector'][field]
                self.assertFalse(self.report(data)['healthy'])

    def test_bad_numbers_do_not_crash_or_escape_as_non_json(self):
        for value in (True, False, '1000', [], {}, float('nan'), float('inf'), -float('inf'), 10**400):
            for field in ('updated_at', 'deadline_at', 'last_completed_at', 'next_due_at',
                          'poll_seconds', 'request_timeout'):
                with self.subTest(field=field, value=repr(value)):
                    data = snapshot()
                    data['runtime']['collector'][field] = value
                    report = self.report(data)
                    self.assertFalse(report['healthy'])
                    json.dumps(report, allow_nan=False)
            for field in ('heartbeat_at', 'started_at'):
                data = snapshot()
                data['runtime'][field] = value
                self.assertFalse(self.report(data)['healthy'])
            self.assertFalse(self.report(snapshot(), now=value)['healthy'])

    def test_malformed_snapshot_and_targets_fail_closed(self):
        for data in (None, [], {'runtime': []}, {'runtime': None}, {}):
            self.assertFalse(self.report(data)['healthy'])
        for target in (None, [], 'private detail'):
            data = snapshot()
            data['targets']['a'] = target
            self.assertEqual(self.report(data)['targets']['a']['effective_mode'], 'unknown')

    def test_observation_issues_downgrade_but_do_not_fail_process(self):
        for changes, reason in [
            ({'server_at': NOW - 181, 'active_at': NOW - 200}, 'stale_response'),
            ({'last_success_at': NOW - 181, 'server_at': NOW - 181,
              'active_at': NOW - 200}, 'stale_response'),
            ({'server_at': NOW + 61}, 'clock_anomaly'),
            ({'last_success_at': NOW + 1}, 'clock_anomaly'),
            ({'active_at': NOW + 51}, 'future_active_time'),
            ({'server_at': 0}, 'unavailable'),
        ]:
            data = snapshot()
            data['runtime']['started_at'] = NOW - 500
            data['targets']['a'].update(changes)
            report = self.report(data)
            self.assertTrue(report['healthy'])
            self.assertEqual(report['targets']['a']['effective_mode'], 'unknown')
            self.assertEqual(report['targets']['a']['reason'], reason)


class ObservationIssueTests(unittest.TestCase):
    def issue(self, active=NOW - 60, server=NOW, observed=NOW, *, now=NOW, poll=60):
        return importlib.import_module('douyin_monitor.health').observation_issue(
            active, server, observed, now=now, poll_seconds=poll)

    def test_valid_boundaries_and_inactive_activity(self):
        self.assertEqual(self.issue(), '')
        self.assertEqual(self.issue(active=1), '')
        self.assertEqual(self.issue(server=NOW + 60), '')
        self.assertEqual(self.issue(active=NOW + 60), '')
        self.assertEqual(self.issue(active=1, server=NOW - 180, observed=NOW - 180), '')
        self.assertEqual(self.issue(active=1, server=NOW - 90, poll=1), '')

    def test_stale_and_clock_reasons(self):
        for kwargs, reason in [
            ({'observed': NOW + 1}, 'clock_anomaly'),
            ({'server': NOW + 61}, 'clock_anomaly'),
            ({'server': NOW, 'observed': NOW - 61}, 'clock_anomaly'),
            ({'active': NOW + 61}, 'future_active_time'),
            ({'active': 1, 'server': NOW - 181}, 'stale_response'),
            ({'observed': NOW - 181, 'server': NOW - 181, 'active': 1}, 'stale_response'),
            ({'observed': NOW - 100, 'server': NOW - 200, 'active': 1}, 'stale_response'),
        ]:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.issue(**kwargs), reason)

    def test_invalid_values_safe_unavailable(self):
        for value in (None, True, False, 0, -1, '1000', [], {}, float('nan'),
                      float('inf'), -float('inf'), 10**400):
            for name in ('active', 'server', 'observed', 'now', 'poll'):
                with self.subTest(name=name, value=repr(value)):
                    self.assertEqual(self.issue(**{name: value}), 'unavailable')
        self.assertEqual(self.issue(poll=1e308), 'unavailable')


class ModuleProbeTests(unittest.TestCase):
    def test_existing_database_healthy_probe_does_not_change_persisted_state(self):
        from douyin_monitor.storage import Store

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / 'monitor.sqlite3'
            store = Store(database)
            try:
                store.runtime_metadata(**snapshot(now=time.time())['runtime'])
            finally:
                store.close()
            before = database.read_bytes()
            # Guard networking in the actual interpreter running the module.
            (root / 'sitecustomize.py').write_text(
                'import socket\n'
                'def denied(*args, **kwargs):\n'
                '    raise AssertionError("network forbidden")\n'
                'socket.socket = denied\n')
            env = dict(os.environ, DPM_STATE_DIR=str(root),
                       PYTHONPATH=f'{root}{os.pathsep}src{os.pathsep}tests')
            result = subprocess.run([sys.executable, '-m', 'douyin_monitor.health'], env=env,
                                    capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, 'healthy\n')
            self.assertEqual(result.stderr, '')
            self.assertEqual(database.read_bytes(), before)

    def test_module_probe_missing_database_is_readonly_and_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            guard = root / 'sitecustomize.py'
            guard.write_text('import socket\n'
                             'def denied(*args, **kwargs):\n'
                             '    raise AssertionError("network forbidden")\n'
                             'socket.socket = denied\n')
            state = root / 'missing'
            env = dict(os.environ, DPM_STATE_DIR=str(state),
                       PYTHONPATH=f'{root}{os.pathsep}src{os.pathsep}tests')
            result = subprocess.run([sys.executable, '-m', 'douyin_monitor.health'], env=env,
                                    capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, 'unhealthy\n')
            self.assertEqual(result.stderr, '')
            self.assertFalse(state.exists())


if __name__ == '__main__':
    unittest.main()
