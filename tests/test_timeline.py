"""Historical sampling windows, independent of today's current state and thresholds."""
import datetime as dt
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest

from core_helpers import canonical
from douyin_monitor.messages import TZ
from douyin_monitor.storage import Store
from douyin_monitor.timeline import daily_timeline, timeline_days
from test_core_v2 import A, B, legacy


DATE = dt.date(2026, 11, 30)
MIDNIGHT = dt.datetime.combine(DATE, dt.time.min, TZ).timestamp()
DAY = 86400


class TimelineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'monitor.sqlite3'

    def store(self):
        store = Store(self.path)
        self.addCleanup(store.close)
        store.bind(canonical())
        return store

    def add(self, store, seconds, mode='recent', *, target=A, **extra):
        with store.db:
            store.db.execute('INSERT INTO observations(observed_at,payload,target) VALUES(?,?,?)',
                             (MIDNIGHT+seconds, json.dumps({'mode': mode, **extra}), target))

    def test_groups_normal_samples_breaks_gaps_and_keeps_unknown_separate(self):
        store = self.store()
        self.add(store, 50)
        self.add(store, 110, observed_at=MIDNIGHT+9999)  # The envelope time is authoritative.
        self.add(store, 170, 'unknown', next_delay=900)
        self.add(store, 800, 'unknown', next_delay=900)
        self.add(store, 860, 'inactive')
        self.add(store, 200, target=B)
        result = daily_timeline(self.path, A, DATE, now=MIDNIGHT+880)
        segments = [(s['mode'], s['start_at']-MIDNIGHT, s['end_at']-MIDNIGHT, s['count'])
                    for s in result['segments']]
        self.assertEqual(segments, [
            ('gap',860,880,0), ('inactive',860,860,1), ('unknown',800,800,1),
            ('gap',170,800,0), ('unknown',170,170,1), ('recent',50,110,2), ('gap',0,50,0)])
        self.assertEqual(result['sample_count'], 5)

    def test_beijing_midnight_inclusive_and_tomorrow_exclusive(self):
        store = self.store()
        for second in (-1, 0, 1, DAY-1, DAY):
            self.add(store, second)
        past = daily_timeline(self.path, A, DATE, now=MIDNIGHT+2*DAY)
        self.assertEqual(past['sample_count'], 3)
        self.assertEqual(past['segments'][0]['end_at'], MIDNIGHT+DAY)
        today = daily_timeline(self.path, A, DATE, now=MIDNIGHT)
        self.assertEqual(today['sample_count'], 1)
        self.assertEqual(today['segments'], [dict(mode='recent', start_at=MIDNIGHT, end_at=MIDNIGHT, count=1)])
        with self.assertRaises(ValueError):
            daily_timeline(self.path, A, DATE, now=MIDNIGHT-1)

    def test_opposite_states_on_consecutive_samples_are_distinct_points(self):
        store = self.store()
        self.add(store, 0, 'inactive')
        self.add(store, 60, 'recent')
        result = daily_timeline(self.path, A, DATE, now=MIDNIGHT+60)
        self.assertEqual([(s['mode'], s['start_at']==s['end_at']) for s in result['segments']],
                         [('recent', True), ('inactive', True)])

    def test_pagination_concatenates_in_order_and_clamps_stale_page(self):
        store = self.store()
        for i in range(13):
            self.add(store, i*30, ('recent','inactive')[i%2])
        args = (self.path, A, DATE)
        now = MIDNIGHT+360
        full = daily_timeline(*args, page_size=64, now=now)
        pages = [daily_timeline(*args, page=i, page_size=3, now=now) for i in range(5)]
        self.assertEqual([s for p in pages for s in p['segments']], full['segments'])
        self.assertTrue(all((p['sample_count'], p['page'], p['pages']) == (13, i, 5)
                            for i,p in enumerate(pages)))
        self.assertEqual(daily_timeline(*args, page=99999, page_size=3, now=now), pages[-1])

    def test_slow_historical_cadence_and_unreadable_or_unknown_legacy_payloads(self):
        store = self.store()
        self.add(store, 0, 'recent', next_delay=600)
        self.add(store, 600, 'recent')
        self.add(store, 650, 'recent', reason='network_timeout')
        with store.db:
            store.db.execute('INSERT INTO observations(observed_at,payload,target) VALUES(?,?,?)',
                             (MIDNIGHT+680, '{', A))
        result = daily_timeline(self.path, A, DATE, now=MIDNIGHT+680)
        self.assertEqual([(s['mode'], s['count']) for s in result['segments']],
                         [('unknown', 2), ('recent', 2)])

    def test_history_seeks_only_recorded_days_both_directions_and_isolates_target(self):
        store = self.store()
        for ago in (0, 1, 2, 7, 99, 150):
            self.add(store, -ago*DAY)
        self.add(store, -8*DAY, target=B)
        # This instant is very close to the next midnight and can round into today
        # when directly converted to a Python datetime.
        self.add(store, math.nextafter(MIDNIGHT, -math.inf)-MIDNIGHT)
        def date(ago):
            return DATE - dt.timedelta(days=ago)
        first = timeline_days(self.path, A, today=DATE, limit=2)
        second = timeline_days(self.path, A, today=DATE, before=first['days'][-1], limit=2)
        last = timeline_days(self.path, A, today=DATE, before=second['days'][-1], limit=2)
        self.assertEqual(first, dict(days=[date(1),date(2)], has_older=True, has_newer=False))
        self.assertEqual(second, dict(days=[date(7),date(99)], has_older=True, has_newer=True))
        self.assertEqual(last, dict(days=[date(150)], has_older=False, has_newer=True))
        self.assertEqual(timeline_days(self.path, A, today=DATE, after=last['days'][0], limit=2), second)
        self.assertEqual(timeline_days(self.path, A, today=DATE, after=second['days'][0], limit=2), first)
        self.assertEqual(timeline_days(self.path, B, today=DATE)['days'], [date(8)])

    def test_empty_and_uninitialized_no_side_effect_and_no_inferred_state(self):
        empty = daily_timeline(self.path, A, DATE, now=MIDNIGHT+100)
        self.assertEqual(empty, dict(segments=[dict(mode='gap', start_at=MIDNIGHT, end_at=MIDNIGHT+100,
                                                     count=0)], page=0, pages=1, sample_count=0))
        self.assertEqual(timeline_days(self.path, A, today=DATE),
                         dict(days=[], has_older=False, has_newer=False))
        self.assertFalse(self.path.exists())

    def test_unmigrated_legacy_samples_respect_binding_and_stay_readonly(self):
        legacy(self.path, canonical())
        with sqlite3.connect(self.path) as db:
            db.execute('INSERT INTO observations(observed_at,payload) VALUES(?,?)',
                       (MIDNIGHT, json.dumps({'mode': 'inactive'})))
        db.close()
        previous = self.path.read_bytes()
        self.assertEqual(daily_timeline(self.path, A, DATE, now=MIDNIGHT)['sample_count'], 1)
        self.assertEqual(daily_timeline(self.path, B, DATE, now=MIDNIGHT)['sample_count'], 0)
        self.assertIn(DATE, timeline_days(self.path, A, today=DATE+dt.timedelta(days=1))['days'])
        self.assertFalse(timeline_days(self.path, B, today=DATE+dt.timedelta(days=1))['days'])
        self.assertEqual(self.path.read_bytes(), previous)
