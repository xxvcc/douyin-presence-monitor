"""Offline tests for the Telegram update consumer, including crash replay."""
import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from core_helpers import canonical
from douyin_monitor.domain import Problem
from douyin_monitor import menu_worker
from douyin_monitor.menu_settings import effective_settings
from douyin_monitor.storage import Store, _meta, _put
from douyin_monitor.transport import TelegramClient


class MenuWorkerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / 'state.sqlite3'
        self.cfg = canonical({'notification_bot_id': '99'})
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.store.bind(self.cfg)
        self.client = Mock(spec=TelegramClient)
        self.client.get_me.return_value = {'id': 99, 'is_bot': True}
        self.client.has_webhook.return_value = False
        self.stop = Mock()
        self.stop.is_set.return_value = False
        self.stop.wait.side_effect = self.end
        self.addCleanup(patch.stopall)
        patch.object(menu_worker, 'read_secret', return_value='99:fixture').start()
        patch.object(menu_worker, 'TelegramClient', return_value=self.client).start()

    def end(self, *args):
        self.stop.is_set.return_value = True
        return []

    def run_worker(self):
        menu_worker.run_menu(self.path, self.cfg, self.root, self.stop)

    def metadata(self):
        return json.loads(_meta(self.store.db, 'runtime'))

    def test_owner_command_and_callback_with_unrelated_update(self):
        commands = [{'update_id': i, 'message': {'text': '/settings', 'chat': {'id': 1, 'type': 'private'},
                     'from': {'id': i, 'is_bot': False}}} for i in (1, 2)]
        click = {'update_id': 3, 'callback_query': {'id': 'abc', 'from': {'id': 1, 'is_bot': False},
                 'data': 'dpm:settings', 'message': {'chat': {'id': 1, 'type': 'private'},
                 'from': {'id': 99, 'is_bot': True}, 'message_id': 7}}}
        updates = iter([*commands, click])
        self.client.get_updates.side_effect = lambda *a: ([u] if (u := next(updates, None)) else self.end())
        self.run_worker()
        self.assertEqual([c.args[0] for c in self.client.get_updates.call_args_list], [None, 2, 3, 4])
        self.client.register_menu.assert_called_once_with(1)
        self.client.send.assert_called_once()
        payload = self.client.send.call_args.args[0]
        self.assertEqual(payload['chat_id'], 1)
        self.assertIn('监测设置', payload['text'])
        self.assertTrue(payload['protect_content'])
        self.assertTrue(payload['link_preview_options']['is_disabled'])
        self.client.answer_callback.assert_called_once_with('abc')
        self.assertEqual(self.client.edit_menu.call_args.args[:2], (1, 7))
        self.assertEqual(self.metadata()['menu_worker'], 'running')

    def test_committed_confirmation_survives_lost_reply_and_restart(self):
        update = {'update_id': 100, 'callback_query': {'id': 'abc', 'from': {'id': 1, 'is_bot': False},
                  'message': {'chat': {'id': 1, 'type': 'private'},
                  'from': {'id': 99, 'is_bot': True}, 'message_id': 7}}}

        def confirm(*args):
            _, revision = effective_settings(self.store.db, self.cfg)
            update['callback_query']['data'] = f'dpm:apply:poll:120:{revision}'
            return [update]

        self.client.get_updates.side_effect = confirm
        self.client.edit_menu.side_effect = Problem('network_timeout')
        self.run_worker()
        self.assertEqual(effective_settings(self.store.db, self.cfg)[0]['poll_seconds'], 120)
        self.stop.is_set.return_value = False
        replies = iter([[update], []])
        self.client.get_updates.side_effect = lambda *a: next(replies) or self.end()
        with patch.object(menu_worker, 'render_request', side_effect=AssertionError('updated twice')):
            self.run_worker()
        self.assertEqual(self.client.get_updates.call_args.args[0], 101)
        self.assertEqual(self.client.answer_callback.call_count, 1)
        with self.store.db:
            _put(self.store.db, 'menu_cursor:99', json.dumps([100, time.time() - 8 * 86400]))
        self.assertIsNone(menu_worker._offset(self.store.db, '99', time.time()))
        self.assertIsNotNone(menu_worker._consume(self.store, self.cfg, self.path, '99', {**update, 'update_id': 4}))
        self.assertEqual(menu_worker._offset(self.store.db, '99', time.time()), 5)

    def test_bad_cursor_write_rolls_back_setting(self):
        _, rev = effective_settings(self.store.db, self.cfg)
        update = {'update_id': 9, 'callback_query': {'id': 'abc', 'from': {'id': 1, 'is_bot': False},
                  'data': f'dpm:apply:poll:120:{rev}', 'message': {'chat': {'id': 1, 'type': 'private'},
                  'from': {'id': 99, 'is_bot': True}, 'message_id': 7}}}
        with patch.object(menu_worker, '_put', side_effect=RuntimeError('failed disk write')):
            with self.assertRaises(RuntimeError):
                menu_worker._consume(self.store, self.cfg, self.path, '99', update)
        self.assertEqual(effective_settings(self.store.db, self.cfg)[0]['poll_seconds'], 60)
        self.assertIsNone(menu_worker._offset(self.store.db, '99', time.time()))

    def test_timeline_renders_while_collector_can_write_and_replay_is_skipped(self):
        update = {'update_id': 4, 'callback_query': {
            'id': 'q', 'from': {'id': 1, 'is_bot': False}, 'data': 'dpm:tl:today',
            'message': {'message_id': 6, 'chat': {'id': 1, 'type': 'private'},
                        'from': {'id': 99, 'is_bot': True}}}}
        collector = Store(self.path)
        self.addCleanup(collector.close)
        collector.db.execute('PRAGMA busy_timeout=0')
        def render(*args, **kwargs):
            collector.runtime_metadata(heartbeat_at=time.time())
            return ('q', '今日时间轴', [])
        with patch.object(menu_worker, 'render_request', side_effect=render) as view:
            self.assertIsNotNone(menu_worker._consume(self.store, self.cfg, self.path, '99', update))
            self.assertIsNone(menu_worker._consume(self.store, self.cfg, self.path, '99', update))
        view.assert_called_once()

    def test_active_webhook_or_different_bot_cannot_get_updates(self):
        self.client.has_webhook.return_value = True
        self.run_worker()
        self.assertEqual(self.metadata()['menu_worker'], 'webhook_active')
        self.client.get_updates.assert_not_called()
        self.client.register_menu.assert_not_called()
        self.stop.is_set.return_value = False
        self.client.get_me.return_value['id'] = 198
        self.run_worker()
        self.assertEqual(self.metadata()['menu_worker'], 'binding_unavailable')
        self.client.get_updates.assert_not_called()
        self.stop.is_set.return_value = False
        with self.store.db:
            _put(self.store.db, 'notification_bot', '88')
        self.client.get_me.reset_mock()
        self.run_worker()
        self.client.get_me.assert_not_called()
        self.assertEqual(self.metadata()['menu_worker'], 'binding_unavailable')

    def test_poll_conflict_suspends_until_shutdown(self):
        self.client.get_updates.side_effect = Problem('http_error', 'http=409', permanent=True)
        self.run_worker()
        self.assertEqual(self.metadata()['menu_worker'], 'poll_conflict')
        self.assertIsNone(self.metadata()['menu_retry_at'])
        self.stop.wait.assert_called_once_with()
        self.client.get_updates.assert_called_once()

    def test_backoff_for_rate_limit_and_unavailable_endpoint(self):
        self.client.get_updates.side_effect = Problem('rate_limited', retry_after=231)
        self.run_worker()
        self.assertEqual(self.metadata()['menu_worker'], 'rate_limited')
        self.assertGreaterEqual(self.stop.wait.call_args.args[0], 231)
        self.stop.is_set.return_value = False
        self.client.get_updates.side_effect = Problem('network_timeout')
        self.stop.wait.reset_mock()
        self.stop.wait.side_effect = lambda delay: self.end() if self.stop.wait.call_count == 3 else False
        self.run_worker()
        delays = [c.args[0] for c in self.stop.wait.call_args_list]
        self.assertLess(delays[0], delays[1])
        self.assertLess(delays[1], delays[2])


class TelegramMenuRequests(unittest.TestCase):
    def test_oversized_update_can_be_acknowledged_individually(self):
        client = TelegramClient('fixture')
        for size in (70000, 1200000):
            update = {'update_id': 5, 'message': {'text': 'x' * size}}
            raw = json.dumps({'ok': True, 'result': [update]}).encode()
            with patch('douyin_monitor.transport.urllib.request.build_opener') as opener:
                opener.return_value.open.return_value = BytesIO(raw)
                expected = [update] if size < 1024 * 1024 else [{'update_id': 5}]
                self.assertEqual(client.get_updates(4, 8), expected)
        raw = b'{"ok":true, "result":[{"message":{"update_id":101,"text":"' + b'x' * 1100000
        with patch('douyin_monitor.transport.urllib.request.build_opener') as opener:
            opener.return_value.open.return_value = BytesIO(raw)
            with self.assertRaisesRegex(Problem, 'response_too_large'):
                client.get_updates(4, 8)

    def test_scoped_commands_preserve_existing_and_repeat(self):
        client = TelegramClient('fixture')
        previous = [{'command': 'help', 'description': '帮助'}]
        with patch.object(client, '_call', side_effect=[previous.copy(), True]) as call:
            client.register_menu(3)
        method, payload = call.call_args.args
        self.assertEqual(method, 'setMyCommands')
        self.assertEqual(payload['scope'], {'type': 'chat', 'chat_id': 3})
        self.assertEqual([x['command'] for x in payload['commands']], ['help', 'menu'])
        with patch.object(client, '_call', return_value=payload['commands']) as call:
            client.register_menu(3)
            call.assert_called_once()

    def test_update_request_is_bounded_and_rejects_invalid_responses(self):
        client = TelegramClient('fixture', timeout=3)
        with patch('douyin_monitor.transport.json_request', return_value={'ok': True, 'result': []}) as request:
            self.assertEqual(client.get_updates(12, 8), [])
            self.assertEqual(request.call_args.kwargs['timeout'], 11)
            self.assertEqual(request.call_args.kwargs['max_bytes'], 1024 * 1024)
            self.assertEqual(json.loads(request.call_args.args[1]), {
                'limit': 1, 'timeout': 8, 'offset': 12, 'allowed_updates': ['message', 'callback_query']})
        for result in ({}, [{'update_id': False}], [{'update_id': 1}, {'update_id': 2}]):
            with patch('douyin_monitor.transport.json_request', return_value={'ok': True, 'result': result}):
                with self.assertRaises(Problem):
                    client.get_updates(None, 8)
