"""Offline private chat menu tests with the production SQLite store."""
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from core_helpers import canonical
from douyin_monitor.domain import State
from douyin_monitor.menu_settings import effective_settings
from douyin_monitor.menu_views import process_update
from douyin_monitor.messages import stamp
from douyin_monitor.storage import Store


def command(text, *, chat_id=1, sender_id=1, chat_type='private'):
    return {'message': {'chat': {'id': chat_id, 'type': chat_type},
                        'from': {'id': sender_id, 'is_bot': False}, 'text': text}}


def callback(data, *, sender_id=1, bot_id=99, chat_type='private'):
    return {'callback_query': {'id': 'query', 'from': {'id': sender_id, 'is_bot': False},
                               'data': data, 'message': {'message_id': 8, 'chat': {'id': 1, 'type': chat_type},
                                                         'from': {'id': bot_id, 'is_bot': True}}}}


def button(view, label):
    return next(b['callback_data'] for row in view[2] for b in row if b['text'] == label)


class PrivateMenuTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cfg = canonical()
        self.path = Path(directory.name) / 'state.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.store.bind(self.cfg)

    def view(self, update):
        return process_update(update, cfg=self.cfg, path=self.path, connection=self.store.db, bot_id='99')

    def click(self, view, label):
        return self.view(callback(button(view, label)))

    def test_authorization_precedes_render_and_storage(self):
        with patch('douyin_monitor.menu_views._view', side_effect=AssertionError('access denied')):
            for update in (command('/start', chat_id=2), command('/status', sender_id=2),
                           command('/settings', chat_type='group'), callback('dpm:settings', sender_id=2),
                           callback('dpm:settings', bot_id=123), callback('dpm:home', chat_type='group'),
                           callback('unrelated'), command('/anything'), {'channel_post': {}}, None):
                self.assertIsNone(self.view(update))
            self.cfg['thread_id'] = 8
            self.assertIsNone(self.view(command('/start')))
            self.cfg.update(thread_id=None, chat_id=-1000)
            self.assertIsNone(self.view(command('/start', chat_id=-1000)))

    def test_rejects_other_message_contexts_before_any_mutation(self):
        with patch('douyin_monitor.menu_views._view', side_effect=AssertionError('access denied')):
            for field in ('message_thread_id', 'business_connection_id', 'direct_messages_topic'):
                update = command('/menu')
                update['message'][field] = 2
                self.assertIsNone(self.view(update))
            for invalid in (None, False, 0, -1, '3'):
                update = callback('dpm:settings')
                update['callback_query']['message']['message_id'] = invalid
                self.assertIsNone(self.view(update))

    def test_dashboard_distinguishes_service_health_and_historical_activity(self):
        now = time.time()
        entry = self.cfg['targets'][0]
        at = now - 5
        self.store.save(State(mode='recent', last_success_at=at, active_at=at-5, server_at=at),
                        {'observed_at': at}, [], {**self.cfg, **entry}, announce=True)
        self.store.runtime_metadata(status='running', started_at=now-100, heartbeat_at=now,
                                    collector=dict(version=1, phase='waiting', updated_at=at, deadline_at=now+120,
                                                   last_completed_at=at, next_due_at=now+30, active_target=None,
                                                   enabled_targets=[entry['target']], poll_seconds=60, request_timeout=12))
        home = self.view(command('/menu'))
        self.assertIsNone(home[0])
        self.assertIn('1 条待发', home[1])
        self.assertIn('fixture · 近期活跃（估算）', home[1])
        status = self.click(home, '采集状态')
        self.assertEqual(status[0], 'query')
        self.assertIn('fixture · 近期活跃（估算）', status[1])
        self.assertIn(stamp(at), status[1])
        self.store.runtime_metadata(status='stopped')
        self.assertIn('fixture · 状态未知', self.click(status, '刷新状态')[1])

    def test_events_present_recent_account_and_target_reasons(self):
        now = time.time()
        event = {'kind': 'recovered', 'at': now, 'reason': 'network_timeout', 'notify': False}
        entry = self.cfg['targets'][0]
        self.store.save(State(), {'observed_at': now}, [event], {**self.cfg, **entry})
        self.store.save_account(State(), [dict(event, kind='unknown', reason='login_expired')], self.cfg, now+1)
        body = self.view(command('/events'))[1]
        self.assertLess(body.index('观察账号 · 账号检查异常'), body.index('fixture · 恢复采样 · 此前请求超时'))

    def test_settings_require_confirmation_persist_and_reject_stale(self):
        settings = self.view(command('/settings'))
        rules = self.click(settings, '调整采样间隔')
        change = self.click(rules, '2 分钟')
        targets = self.click(settings, '目标启停')
        pause = self.click(targets, '暂停 1. fixture')
        self.assertIn('确认暂停监测「fixture」', pause[1])
        self.assertIn('已启用', self.click(pause, '取消')[1])
        self.assertEqual(effective_settings(self.store.db, self.cfg)[0]['poll_seconds'], 60)
        self.assertIn('已保存', self.click(change, '确认修改')[1])
        self.assertIn('已过期', self.click(pause, '确认修改')[1])
        targets = self.click(settings, '目标启停')
        self.click(self.click(targets, '暂停 1. fixture'), '确认修改')
        self.assertIn('fixture · 已暂停', self.view(command('/status'))[1])
        self.click(self.click(self.click(settings, '目标启停'), '恢复 1. fixture'), '确认修改')
        reopened = Store(self.path)
        self.addCleanup(reopened.close)
        effective, _ = effective_settings(reopened.db, self.cfg)
        self.assertEqual(effective['poll_seconds'], 120)
        self.assertTrue(effective['targets'][0]['enabled'])

    def test_pagination_and_reordered_target_guard_for_maximum_labels(self):
        self.cfg['targets'] = [
            {'target': f'MS4wLjABAAAA_TARGET_{i}', 'label': f'{i:02d}' + '🌿' * 98, 'enabled': True}
            for i in range(100)]
        targets = self.click(self.view(command('/settings')), '目标启停')
        for page in range(20):
            self.assertLess(len(targets[1].encode('utf-16-le')) // 2, 4096)
            for row in targets[2]:
                for b in row:
                    self.assertLessEqual(len(b['callback_data'].encode()), 64)
            self.assertIn(f'{page*5+1}. {page*5:02d}', targets[1])
            if page < 19:
                targets = self.click(targets, '下一页')
        self.assertFalse(any(b['text'] == '下一页' for row in targets[2] for b in row))
        pause = self.view(callback(targets[2][0][0]['callback_data']))
        self.cfg['targets'].reverse()
        self.assertIn('已过期', self.click(pause, '确认修改')[1])
        self.assertTrue(all(t['enabled'] for t in effective_settings(self.store.db, self.cfg)[0]['targets']))
