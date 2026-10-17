"""Restart baseline eligibility must survive a first-failure and another restart."""
import dataclasses
import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from core_helpers import canonical

from douyin_monitor import runtime
from douyin_monitor.domain import Observation, Problem, State, advance
from douyin_monitor.storage import Store

NOW = 1_800_000_000


class RestartBaselineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = canonical()
        self.flat = {**self.cfg, **self.cfg['targets'][0]}
        self.target = self.flat['target']
        self.path = self.root/'monitor.sqlite3'
        self.db = Store(self.path)
        self.addCleanup(self.db.close)
        self.db.bind(self.cfg)
        self.db.bind_notification_bot('123')

    def baseline(self, now: float=NOW):
        state = State()
        advance(state, Observation(now-900, now), None, now)
        self.save(state, [], now)
        return state

    def save(self, state, events, at):
        self.db.save(state, {'observed_at': at}, events, self.flat)

    def reload(self):
        state = self.db.load(self.target)
        state.reset_confidence()
        return state

    def test_initial_timeout_after_normal_restart_still_only_baselines(self):
        self.baseline()
        state = self.reload()
        events = advance(state, None, Problem('network_timeout'), NOW+60)
        self.save(state, events, NOW+60)
        events = advance(state, Observation(NOW+110, NOW+120), None, NOW+120)
        self.save(state, events, NOW+120)
        self.assertEqual(events[0]['kind'], 'recovered')
        self.assertFalse(events[0]['notify'])
        self.assertIsNone(events[0]['previous_mode'])
        self.assertFalse(events[0]['classification_changed'])
        self.assertEqual(self.db.pending(NOW+120), [])

    def test_unconfirmed_baseline_survives_second_restart(self):
        self.baseline()
        state = self.reload()
        self.save(state, advance(state, None, Problem('network_timeout'), NOW+60), NOW+60)
        state = self.reload()
        events = advance(state, Observation(NOW+110, NOW+120), None, NOW+120)
        self.save(state, events, NOW+120)
        self.assertFalse(events[0]['notify'])
        self.assertFalse(events[0]['classification_changed'])
        self.assertEqual(self.db.pending(NOW+120), [])

    def test_third_timeout_still_alerts_and_recovers_without_comparison(self):
        self.baseline()
        state = self.reload()
        for attempt in (1, 2, 3):
            events = advance(state, None, Problem('network_timeout'), NOW+60*attempt)
            self.save(state, events, NOW+60*attempt)
            state = self.reload()
        self.assertEqual(len(self.db.pending(NOW+180)), 1)
        events = advance(state, Observation(NOW+230, NOW+240), None, NOW+240)
        self.save(state, events, NOW+240)
        self.assertTrue(events[0]['notify'])
        self.assertFalse(events[0]['classification_changed'])
        self.assertIsNone(events[0]['previous_mode'])
        self.assertEqual(len(self.db.pending(NOW+240)), 2)

    def test_new_valid_baseline_reenables_comparison(self):
        self.baseline()
        state = self.reload()
        self.save(state, advance(state, None, Problem('network_timeout'), NOW+60), NOW+60)
        events = advance(state, Observation(NOW-900, NOW+120), None, NOW+120)
        self.save(state, events, NOW+120)
        self.assertFalse(events[0]['notify'])
        self.save(state, advance(state, None, Problem('network_timeout'), NOW+180), NOW+180)
        state = self.reload()
        events = advance(state, Observation(NOW+230, NOW+240), None, NOW+240)
        self.save(state, events, NOW+240)
        self.assertTrue(events[0]['notify'])
        self.assertTrue(events[0]['classification_changed'])
        self.assertEqual(len(self.db.pending(NOW+240)), 1)

    def test_existing_unknown_restart_preserves_valid_comparison(self):
        state = self.baseline()
        self.save(state, advance(state, None, Problem('network_timeout'), NOW+60), NOW+60)
        state = self.reload()
        events = advance(state, Observation(NOW+110, NOW+120), None, NOW+120)
        self.assertTrue(events[0]['classification_changed'])
        self.assertTrue(events[0]['notify'])

    def test_guard_is_metadata_not_new_state_field(self):
        before = set(dataclasses.asdict(State()))
        self.baseline()
        state = self.reload()
        self.save(state, advance(state, None, Problem('network_timeout'), NOW+60), NOW+60)
        raw = json.loads(self.db.db.execute('SELECT payload FROM state').fetchone()[0])
        self.assertEqual(set(raw), before)
        self.assertEqual(self.db.db.execute('PRAGMA user_version').fetchone()[0], 2)

    def test_guard_rollback_is_atomic_with_state_and_events(self):
        self.baseline()
        state = self.reload()
        self.save(state, advance(state, None, Problem('network_timeout'), NOW+60), NOW+60)
        state = self.reload()
        advance(state, Observation(NOW+110, NOW+120), None, NOW+120)
        with self.assertRaises(ValueError):
            self.save(state, [{'kind': 'not_an_event', 'at': NOW+120}], NOW+120)
        state = self.reload()
        self.assertEqual(state.mode, 'unknown')
        events = advance(state, Observation(NOW+170, NOW+180), None, NOW+180)
        self.assertFalse(events[0]['notify'])
        self.assertFalse(events[0]['classification_changed'])

    def test_newer_sample_written_by_rollback_code_invalidates_stale_guard(self):
        self.baseline()
        state = self.reload()
        self.save(state, advance(state, None, Problem('network_timeout'), NOW+60), NOW+60)
        # Emulate an old executable writing a newer successful sample, then an
        # unknown, without awareness of the new metadata guard.
        raw = dataclasses.asdict(state)
        raw.update(last_success_at=NOW+120, server_at=NOW+120, active_at=NOW-900)
        with self.db.db:
            self.db.db.execute('UPDATE state SET payload=? WHERE target=?', (json.dumps(raw), self.target))
        state = self.reload()
        events = advance(state, Observation(NOW+170, NOW+180), None, NOW+180)
        self.assertTrue(events[0]['classification_changed'])
        self.assertTrue(events[0]['notify'])

    def test_real_runtime_restarts_do_not_bypass_first_baseline(self):
        now = time.time()
        self.baseline(now)
        for name, value in [('douyin_session', '0'*32), ('telegram_token', '123:SYNTHETIC')]:
            (self.root/name).write_text(value)
            (self.root/name).chmod(0o600)

        class Client:
            failed = True
            def verify_identity(self, uid):
                pass
            def presence(self, target):
                if self.failed:
                    raise Problem('network_timeout')
                at = time.time()
                return Observation(at, at)

        client = Client()
        with patch.object(runtime, 'DouyinClient', return_value=client), patch.object(runtime, 'REQUEST_SPACING', 0), redirect_stdout(io.StringIO()):
            self.assertEqual(runtime.run(self.cfg, self.root, self.root, self.root/'logs', once=True, no_notify=True), 0)
            client.failed = False
            self.assertEqual(runtime.run(self.cfg, self.root, self.root, self.root/'logs', once=True, no_notify=True), 0)
        self.assertEqual(self.db.load(self.target).mode, 'recent')
        self.assertEqual(self.db.pending(time.time()+1), [])


if __name__ == '__main__':
    unittest.main()
