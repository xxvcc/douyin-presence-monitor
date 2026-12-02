"""Beijing daily timeline navigation through the authorized Telegram update handler."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core_helpers import canonical
from douyin_monitor.menu_views import process_update
from douyin_monitor.messages import TZ
from douyin_monitor.storage import Store
from test_menu_views import button, callback, command


class TimelineMenuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'monitor.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.cfg = canonical()
        self.entry = self.cfg['targets'][0]
        self.store.bind(self.cfg)
        self.now = dt.datetime(2026, 12, 2, 0, 30, 0, tzinfo=TZ)
        clock = patch('douyin_monitor.menu_views.time.time', return_value=self.now.timestamp())
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def view(self, update):
        return process_update(update, cfg=self.cfg, path=self.path, connection=self.store.db, bot_id=99)

    def home(self):
        return self.view(command('/menu'))

    def click(self, view, label):
        return self.view(callback(button(view, label)))

    def sample(self, offset, mode='recent', target=None):
        when = (self.now + offset).timestamp()
        with self.store.db:
            self.store.db.execute(
                'INSERT INTO observations(observed_at,payload,target) VALUES(?,?,?)',
                (when, json.dumps({'observed_at': when, 'mode': mode, 'next_delay': 60}),
                 target or self.entry['target']))

    def test_today_uses_beijing_samples_and_separate_unknown_or_missing_periods(self):
        self.sample(dt.timedelta(minutes=-20))
        self.sample(dt.timedelta(minutes=-19))
        self.sample(dt.timedelta(minutes=-5), 'unknown')
        self.sample(dt.timedelta(seconds=2), 'inactive')
        day = self.click(self.home(), '今日时间轴')
        self.assertIn('今日时间轴 · fixture', day[1])
        self.assertIn('2026-12-02（北京时间）', day[1])
        self.assertIn('共 3 次采样', day[1])
        self.assertIn('00:10:00–00:11:00　近期活跃（估算） · 2 次', day[1])
        self.assertIn('00:25:00　状态未知 · 1 次', day[1])
        self.assertIn('00:11:00–00:25:00　无采样', day[1])
        self.assertIn('00:25:00–00:30:00　无采样', day[1])
        self.assertNotIn('疑似离线', day[1])
        self.assertIn('抖音监测看板', self.click(day, '返回看板')[1])

    def test_today_pages_are_fixed_until_refresh(self):
        for i in range(15):
            self.sample(dt.timedelta(minutes=i-20), 'recent' if i % 2 else 'inactive')
        self.clock.return_value += .1239
        self.sample(dt.timedelta(seconds=.1238))
        day = self.click(self.home(), '今日时间轴')
        self.clock.return_value += 120
        self.sample(dt.timedelta(minutes=1))
        page = self.click(day, '下一页')
        self.assertIn('第 2/3 页', page[1])
        self.assertIn('共 15 次采样', page[1])
        self.assertEqual(self.click(page, '上一页')[1], day[1])
        self.assertIn('共 17 次采样', self.click(page, '刷新今日')[1])
        for row in day[2] + page[2]:
            for b in row:
                self.assertLessEqual(len(b['callback_data'].encode()), 64)
        self.clock.return_value += 86400
        historical = self.click(day, '下一页')
        self.assertIn('往日时间轴', historical[1])
        self.assertIn('共 15 次采样', self.click(historical, '上一页')[1])

    def test_history_selects_only_sampled_days_and_pages_in_both_directions(self):
        for days_back in range(2, 22, 2):
            self.sample(dt.timedelta(days=-days_back), 'inactive')
        picker = self.click(self.home(), '往日时间轴')
        labels = [b['text'] for row in picker[2] for b in row]
        self.assertIn('2026-11-30', labels)
        self.assertNotIn('2026-12-01', labels)
        older = self.click(picker, '更早日期')
        self.assertIn('2026-11-12', [b['text'] for row in older[2] for b in row])
        self.assertEqual(self.click(older, '较近日期')[2], picker[2])
        day = self.click(older, '2026-11-12')
        self.assertIn('往日时间轴 · fixture', day[1])
        self.assertIn('00:30:00　疑似离线', day[1])
        self.assertIn('00:30:00–24:00　无采样', day[1])
        self.assertIn('2026-11-12', [b['text'] for row in self.click(day, '返回日期')[2] for b in row])
        self.assertIn('暂无采样记录', self.click(day, '查看今日')[1])

    def test_target_selection_is_private_paginated_and_survives_reorder(self):
        self.cfg['targets'] = [
            {'target': f'MS4wLjABAAAA_TARGET_{i}', 'label': f'目标{i}', 'enabled': i != 5} for i in range(7)]
        self.sample(dt.timedelta(minutes=-1), target=self.cfg['targets'][5]['target'])
        selecting = self.click(self.home(), '今日时间轴')
        next_page = self.click(selecting, '下一页')
        old_button = button(next_page, '6. 目标5')
        self.cfg['targets'].reverse()
        day = self.view(callback(old_button))
        self.assertIn('今日时间轴 · 目标5', day[1])
        self.assertIn('共 1 次采样', day[1])
        choices = self.click(day, '选择目标')
        self.assertIn('2. 目标5', [b['text'] for row in choices[2] for b in row])
        self.cfg['targets'].pop(1)
        self.assertIn('已失效', self.view(callback(old_button))[1])
        with patch('douyin_monitor.menu_views.daily_timeline', side_effect=AssertionError('unauthorized')):
            self.assertIsNone(self.view(callback(old_button, sender_id=2)))

    def test_empty_picker_and_invalid_date_have_return_path(self):
        day = self.click(self.home(), '今日时间轴')
        picker = self.click(day, '选择往日')
        self.assertIn('暂无保留的往日采样记录', picker[1])
        refresh = button(day, '刷新今日')
        for stamp in ('20261203', '20260230', 'invalid'):
            broken = self.view(callback(refresh.replace(':today:', ':' + stamp + ':')))
            self.assertIn('已失效', broken[1])
            self.assertIn('抖音监测看板', self.click(broken, '返回看板')[1])
