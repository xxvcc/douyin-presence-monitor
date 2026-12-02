"""Telegram controls share SQLite transactions with the cursor and local management."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from douyin_monitor.config import atomic_write_config, load_config, validate_config
from douyin_monitor.maintenance import create_backup, restore_backup
from douyin_monitor.management import mutate_config
from douyin_monitor.menu_settings import (apply_setting, effective_settings, read_effective_settings,
                                          StaleMenuSettings, start_menu_session)
from douyin_monitor.storage import Store
from core_helpers import canonical
from test_core_v2 import A, B, legacy


class MenuSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / 'state'
        self.state.mkdir()
        self.path = self.state / 'monitor.sqlite3'
        self.config = self.root / 'config.json'
        self.cfg = validate_config(canonical({'targets': [
            {'target': A, 'enabled': True, 'label': 'first'},
            {'target': B, 'enabled': False, 'label': 'second'}]}))
        atomic_write_config(self.config, self.cfg)
        self.open_store()

    def open_store(self):
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.store.bind(self.cfg)

    def settings(self):
        return effective_settings(self.store.db, self.cfg)

    def change(self, key, value, target=None):
        return apply_setting(self.store.db, self.cfg, self.settings()[1], key, value, target=target)

    def test_effective_rules_and_target_flags_survive_restart(self):
        self.change('enabled', False, A)
        self.change('enabled', True, B)
        self.change('poll_seconds', 90)
        self.change('timeout_alert_after', 2)
        updated, revision = self.change('offline_after_seconds', 900)
        self.assertEqual([t['enabled'] for t in updated['targets']], [False, True])
        self.assertEqual((updated['poll_seconds'], updated['timeout_alert_after']), (90, 2))
        self.assertEqual(load_config(self.config), self.cfg)
        self.assertEqual([t['enabled'] for t in self.cfg['targets']], [True, False])
        self.store.close()
        self.open_store()
        self.assertEqual(self.settings(), (updated, revision))
        self.assertEqual(read_effective_settings(self.path, self.cfg), updated)
        self.change('enabled', True, A)
        self.change('poll_seconds', 60)
        state = json.loads(self.store.db.execute(
            "SELECT value FROM meta WHERE key='telegram_menu_settings'").fetchone()[0])
        self.assertEqual(state['enabled'], {B: True})
        self.assertEqual(state['rules'], {'timeout_alert_after': 2, 'offline_after_seconds': 900})

    def test_reject_stale_duplicate_and_out_of_scope_settings(self):
        _, previous = self.settings()
        current, revision = self.change('poll_seconds', self.cfg['poll_seconds'])
        with self.assertRaises(StaleMenuSettings):
            apply_setting(self.store.db, self.cfg, previous, 'poll_seconds', 120)
        for key, value, target in [('chat_id', 100, None), ('request_timeout', 5, None),
                                   ('enabled', 1, A), ('enabled', True, 'unknown'),
                                   ('poll_seconds', 90, B), ('timeout_alert_after', True, None),
                                   ('offline_after_seconds', 10, None)]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                apply_setting(self.store.db, self.cfg, revision, key, value, target=target)
        self.assertEqual(self.settings(), (current, revision))

    def test_concurrent_confirmations_only_apply_once(self):
        _, revision = self.settings()
        ready = threading.Barrier(2)

        def confirm(value):
            with closing(sqlite3.connect(self.path)) as db:
                ready.wait(timeout=5)
                try:
                    apply_setting(db, self.cfg, revision, 'poll_seconds', value)
                except StaleMenuSettings:
                    return None
                return value

        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(confirm, (90, 120)))
        winners = [value for value in results if value is not None]
        self.assertEqual(winners, [self.settings()[0]['poll_seconds']])

    def test_outer_transaction_rolls_back_cursor_and_setting(self):
        initial = self.settings()
        with self.assertRaises(RuntimeError), self.store.db:
            self.store.db.execute('BEGIN IMMEDIATE')
            self.change('poll_seconds', 120)
            self.store.db.execute("INSERT INTO meta VALUES('menu_cursor:100', '1')")
            self.assertEqual(read_effective_settings(self.path, self.cfg), initial[0])
            raise RuntimeError('injected after cursor write')
        self.assertEqual(self.settings(), initial)
        self.assertIsNone(self.store.db.execute("SELECT value FROM meta WHERE key='menu_cursor:100'").fetchone())

    def test_local_cli_edits_effective_values_and_expires_old_buttons(self):
        self.change('enabled', False, A)
        _, old = self.change('poll_seconds', 120)
        updated = mutate_config(self.config, self.state, lambda c: {**c, 'poll_seconds': 60})
        self.assertEqual(updated['poll_seconds'], 60)
        self.assertFalse(updated['targets'][0]['enabled'])
        self.assertEqual(updated, load_config(self.config))
        self.assertEqual(read_effective_settings(self.path, updated), updated)
        mutate_config(self.config, self.state, lambda c: {**c, 'targets': self.cfg['targets']})
        self.assertEqual(self.settings()[0], self.cfg)
        with self.assertRaises(StaleMenuSettings):
            apply_setting(self.store.db, self.cfg, old, 'poll_seconds', 90)

    def test_failed_file_edit_preserves_settings_and_revision(self):
        before = self.change('enabled', True, B)
        with patch('douyin_monitor.management.atomic_write_config', side_effect=OSError('injected')):
            with self.assertRaises(OSError):
                mutate_config(self.config, self.state, lambda c: {**c, 'poll_seconds': 90})
        self.assertEqual(self.settings(), before)
        self.assertEqual(load_config(self.config), self.cfg)

    def test_database_cannot_override_local_identity_during_cli_edit(self):
        state = json.loads(self.store.db.execute(
            "SELECT value FROM meta WHERE key='telegram_menu_settings'").fetchone()[0])
        state['rules'] = {'chat_id': 99}
        with self.store.db:
            self.store.db.execute("UPDATE meta SET value=? WHERE key='telegram_menu_settings'",
                                  (json.dumps(state),))
        with self.assertRaises(ValueError):
            mutate_config(self.config, self.state, lambda c: {**c, 'poll_seconds': 90})
        self.assertEqual(load_config(self.config), self.cfg)

    def test_manual_reorder_or_notification_rebind_expires_buttons(self):
        _, revision = self.change('enabled', False, A)
        reordered = {**self.cfg, 'targets': list(reversed(self.cfg['targets']))}
        self.assertEqual(read_effective_settings(self.path, reordered), reordered)
        self.store.bind(reordered)
        self.store.bind(self.cfg)
        self.assertEqual(self.settings()[0], self.cfg)
        with self.assertRaises(StaleMenuSettings):
            apply_setting(self.store.db, self.cfg, revision, 'enabled', False, target=B)
        _, revision = self.change('poll_seconds', 120)
        self.store.rebind_notifications(self.cfg, '456')
        self.assertEqual(self.settings()[0], self.cfg)
        self.assertNotEqual(self.settings()[1], revision)

    def test_backup_and_restore_keep_settings_and_new_session_expires_old_buttons(self):
        backed_up, revision = self.change('poll_seconds', 120)
        backup = create_backup(self.config, self.path, self.root / 'backups')
        self.change('enabled', False, A)
        self.store.close()
        restore_backup(backup, self.config, self.path, self.state / 'monitor.lock')
        self.open_store()
        start_menu_session(self.store.db, self.cfg)
        self.assertEqual(self.settings()[0], backed_up)
        with self.assertRaises(StaleMenuSettings):
            apply_setting(self.store.db, self.cfg, revision, 'poll_seconds', 90)

    def test_read_only_view_does_not_create_or_migrate_old_database(self):
        other = self.root / 'monitor.sqlite3'
        self.assertEqual(read_effective_settings(other, self.cfg), self.cfg)
        self.assertFalse(other.exists())
        legacy(other, self.cfg)
        before = other.read_bytes()
        self.assertEqual(read_effective_settings(other, self.cfg), self.cfg)
        mutate_config(self.config, self.root, lambda c: {**c, 'poll_seconds': 90})
        self.assertEqual(other.read_bytes(), before)
