"""Recovery compares valid observations, never infers transitions inside a gap."""
import dataclasses
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from douyin_monitor.domain import Observation, Problem, State, advance
from douyin_monitor.messages import render_event, telegram_visible_text
from douyin_monitor.storage import Store

NOW = 1791739000
CFG = {'label': 'fixture <b>&', 'target': 'MS4wLjABAAAA_FIXTURE',
       'chat_id': 1, 'thread_id': None, 'offline_after_seconds': 600}


class RecoveryChanges(unittest.TestCase):
    def baseline(self, active):
        state = State()
        advance(state, Observation(active, NOW), None, NOW)
        return state

    def interrupt(self, state, count=1, **kwargs):
        events = []
        for attempt in range(1, count + 1):
            events = advance(state, None, Problem('network_timeout'), NOW + 60 * attempt, **kwargs)
            if attempt < 3:
                self.assertFalse(any(event['notify'] for event in events))
        return events

    def recovery(self, state, active, now=NOW + 180, **kwargs):
        events = advance(state, Observation(active, now), None, now, **kwargs)
        self.assertEqual([event['kind'] for event in events], ['recovered'])
        return events[0]

    def assert_classification(self, event, previous, current, changed, notify):
        self.assertEqual(event.get('previous_mode'), previous)
        self.assertEqual(event.get('current_mode'), current)
        self.assertIs(event.get('classification_changed'), changed)
        self.assertIs(event['notify'], notify)

    def test_short_timeout_recent_to_inactive_notifies_once(self):
        for count in (1, 2):
            with self.subTest(count=count):
                state = self.baseline(NOW - 540)
                self.interrupt(state, count)
                event = self.recovery(state, NOW - 540)
                self.assertTrue(event['notify'])
                self.assert_classification(event, 'recent', 'inactive', True, True)
                self.assertEqual(advance(state, Observation(NOW - 540, NOW + 240), None, NOW + 240), [])
                self.assertEqual((state.timeout_streak, state.failures, state.unknown_alerted), (0, 0, False))

    def test_short_timeout_inactive_to_recent_notifies_once(self):
        state = self.baseline(NOW - 900)
        self.interrupt(state, 2)
        event = self.recovery(state, NOW + 170)
        self.assertTrue(event['notify'])
        self.assert_classification(event, 'inactive', 'recent', True, True)
        self.assertEqual(advance(state, Observation(NOW + 230, NOW + 240), None, NOW + 240), [])

    def test_same_classification_silent_in_both_directions(self):
        for active, recovered_active, mode in ((NOW, NOW + 170, 'recent'), (NOW - 900, NOW - 800, 'inactive')):
            with self.subTest(mode=mode):
                state = self.baseline(active)
                self.interrupt(state, 2)
                self.assert_classification(self.recovery(state, recovered_active), mode, mode, False, False)

    def test_long_unknown_does_not_age_last_valid_classification(self):
        state = self.baseline(NOW)
        self.interrupt(state)
        self.assert_classification(self.recovery(state, NOW + 3600, now=NOW + 3600),
                                   'recent', 'recent', False, False)

    def test_sampling_gap_compares_last_valid_classification(self):
        for active, recovered_active, previous, current in (
                (NOW - 540, NOW - 540, 'recent', 'inactive'),
                (NOW - 900, NOW + 170, 'inactive', 'recent'),
                (NOW, NOW + 170, 'recent', 'recent')):
            with self.subTest(previous=previous, current=current):
                state = self.baseline(active)
                event = self.recovery(state, recovered_active)
                self.assertEqual(event['reason'], 'sampling_gap')
                self.assert_classification(event, previous, current, previous != current, previous != current)

    def test_third_timeout_still_alerts_and_same_mode_recovers_once(self):
        state = self.baseline(NOW)
        events = self.interrupt(state, 3)
        self.assertTrue(events[0]['notify'])
        self.assertEqual(events[0]['consecutive_timeouts'], 3)
        self.assert_classification(self.recovery(state, NOW + 240, now=NOW + 240),
                                   'recent', 'recent', False, True)
        self.assertEqual(advance(state, Observation(NOW + 300, NOW + 300), None, NOW + 300), [])

    def test_notify_permission_applies_to_alerted_and_changed_recovery(self):
        for count, active in ((1, NOW - 540), (3, NOW)):
            with self.subTest(count=count):
                state = self.baseline(active)
                self.interrupt(state, count)
                event = self.recovery(state, active, now=NOW + 240, notify_allowed=False)
                self.assertFalse(event['notify'])
                self.assertIs(event.get('classification_changed'), count == 1)

    def test_missing_valid_times_cannot_establish_previous_classification(self):
        for field in ('active_at', 'server_at', 'last_success_at'):
            for missing in (0, float('nan')):
                with self.subTest(field=field, missing=missing):
                    state = self.baseline(NOW - 900)
                    self.interrupt(state)
                    setattr(state, field, missing)
                    self.assert_classification(self.recovery(state, NOW + 170), None, 'recent', False, False)
        state = State()
        self.interrupt(state)
        self.assert_classification(self.recovery(state, NOW + 170), None, 'recent', False, False)

    def test_unrepresentable_old_success_time_cannot_crash_recovery(self):
        state = self.baseline(NOW - 900)
        self.interrupt(state)
        state.last_success_at = 10 ** 400
        self.assert_classification(self.recovery(state, NOW + 170), None, 'recent', False, False)

    def test_normal_restart_only_baselines_even_with_retained_times(self):
        state = self.baseline(NOW - 900)
        state = State(**json.loads(json.dumps(dataclasses.asdict(state))))
        state.reset_confidence()
        events = advance(state, Observation(NOW + 170, NOW + 180), None, NOW + 180)
        self.assertEqual(events, [{'kind': 'baseline', 'at': NOW + 180, 'reason': '', 'notify': False}])

    def test_comparison_uses_current_threshold_not_historical_label(self):
        for threshold, active, recovered_active, previous in (
                (1200, NOW - 900, NOW + 170, 'recent'),
                (300, NOW - 540, NOW - 540, 'inactive')):
            for interrupted in (False, True):
                with self.subTest(threshold=threshold, interrupted=interrupted):
                    state = self.baseline(active)
                    if interrupted:
                        self.interrupt(state)
                    self.assert_classification(self.recovery(state, recovered_active, threshold=threshold),
                                               previous, previous, False, False)

    def test_exact_threshold_remains_recent_on_recovery(self):
        state = self.baseline(NOW - 420)
        self.interrupt(state)
        self.assert_classification(self.recovery(state, NOW - 420), 'recent', 'recent', False, False)

    def test_changed_message_is_explicit_without_invented_transition_time(self):
        for old, new in (('recent', 'inactive'), ('inactive', 'recent')):
            with self.subTest(current=new):
                state = State(mode=new, active_at=NOW, last_success_at=NOW + 180)
                event = {'kind': 'recovered', 'at': NOW + 180, 'reason': 'network_timeout',
                         'previous_mode': old, 'current_mode': new, 'classification_changed': True}
                text = render_event(event, state, CFG)
                visible = telegram_visible_text(text)
                for phrase in ('采样恢复', '当前判断', '与中断前分类不同', '中断期间实际切换时刻未知', '当前阈值'):
                    self.assertIn(phrase, visible)
                self.assertNotIn('准确的下线时刻', visible)
                self.assertIn('&lt;b&gt;&amp;', text)
                self.assertLess(len(visible), 4096)

    def test_same_or_legacy_recovery_message_does_not_claim_change(self):
        for metadata in ({}, {'classification_changed': False}):
            event = {'kind': 'recovered', 'at': NOW, 'reason': 'network_timeout', **metadata}
            text = render_event(event, State(mode='recent'), CFG)
            self.assertNotIn('与中断前分类不同', text)
            self.assertIn('中断期间的上下线不作推断', text)

    def test_unknown_restart_uses_persisted_times_and_atomic_outbox(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'state.sqlite3'
            db = Store(path)
            self.addCleanup(db.close)
            db.bind_notification_bot('123')
            state = self.baseline(NOW - 900)
            self.interrupt(state, 2)
            db.save(state, {'observed_at': NOW + 120}, [], CFG)
            db.close()
            db = Store(path)
            self.addCleanup(db.close)
            state = db.load(CFG['target'])
            state.reset_confidence()
            event = self.recovery(state, NOW + 170)
            self.assertTrue(event['notify'])
            self.assert_classification(event, 'inactive', 'recent', True, True)
            db.db.execute("CREATE TRIGGER reject_recovery BEFORE INSERT ON outbox BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
            with self.assertRaises(sqlite3.IntegrityError):
                db.save(state, {'observed_at': NOW + 180}, [event], CFG)
            self.assertEqual(db.load(CFG['target']).mode, 'unknown')
            self.assertEqual(db.db.execute('SELECT count(*) FROM observations').fetchone()[0], 1)
            self.assertEqual(db.db.execute('SELECT count(*) FROM events').fetchone()[0], 0)
            self.assertEqual(db.pending(NOW + 180), [])
            db.db.execute('DROP TRIGGER reject_recovery')
            db.save(state, {'observed_at': NOW + 180}, [event], CFG)
            rows = db.pending(NOW + 180)
            self.assertEqual(len(rows), 1)
            payload = rows[0]['payload']
            self.assertIn('与中断前分类不同', json.loads(payload)['text'])
            saved = json.loads(db.db.execute('SELECT payload FROM events').fetchone()[0])
            self.assertTrue(saved['classification_changed'])
            self.assertEqual(db.load(CFG['target']).mode, 'recent')
            db.mark_failed(rows[0]['id'], 'network_timeout', NOW + 180, 60)
            self.assertEqual(db.pending(NOW + 240)[0]['payload'], payload)
            self.assertEqual(db.db.execute('PRAGMA user_version').fetchone()[0], 2)


if __name__ == '__main__':
    unittest.main()
