"""Offline recovery and privilege-separation regressions with actual files and SQLite."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from douyin_monitor import maintenance, management
from douyin_monitor.config import load_config, validate_config
from douyin_monitor.credentials import atomic_private_write
from douyin_monitor.locking import InstanceLock
from douyin_monitor.storage import Store
from test_core_v2 import A, B, legacy


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / 'data'
        self.state.mkdir(mode=0o700)
        self.config_dir = self.root / 'config'
        self.config_dir.mkdir(mode=0o750)
        self.config = self.config_dir / 'config.json'
        self.token = self.config_dir / 'telegram_token'
        self.dbpath = self.state / 'monitor.sqlite3'
        self.lock = self.state / 'monitor.lock'
        self.cfg = validate_config({'observer_uid': '12345', 'target': A, 'label': 'fixture', 'chat_id': 1})
        self.config.write_text(json.dumps(self.cfg))
        self.config.chmod(0o640)
        atomic_private_write(self.token, '100:OLD')
        self.store = Store(self.dbpath)
        self.addCleanup(self.store.close)
        self.store.bind(self.cfg)
        self.store.bind_notification_bot('100')

    def switch(self):
        return management.apply_switch(self.config, self.token, self.store, {**self.cfg, 'chat_id': 2},
                                       '200:NEW', '200', state_dir=self.state)

    def backup(self):
        return maintenance.create_backup(self.config, self.dbpath, self.root / 'backups')

    def restore(self, backup):
        return maintenance.restore_backup(backup, self.config, self.dbpath, self.lock)

    def test_failed_final_fsync_rolls_back_exact_config_token_and_database(self):
        sync = management.fsync_directory
        marker = self.config_dir / management.RECOVERY_MARKER
        original = self.config.read_bytes()
        injected = False

        def failure(path):
            nonlocal injected
            if path == self.config_dir and not marker.exists() and not injected:
                injected = True
                raise OSError('directory sync failed')
            return sync(path)

        with patch.object(management, 'fsync_directory', side_effect=failure):
            with self.assertRaises(OSError):
                self.switch()
        self.assertTrue(injected)
        self.assertFalse(marker.exists())
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(self.token.read_text(), '100:OLD')
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.store.db.execute("SELECT value FROM meta WHERE key='notification_bot'").fetchone()[0], '100')

    def test_trusted_older_notification_material_remains_recoverable(self):
        def fail_token(path, value):
            if path == self.token:
                raise OSError('temporarily unavailable')
            atomic_private_write(path, value)

        with patch.object(management, 'atomic_private_write', side_effect=fail_token), self.assertRaises(OSError):
            self.switch()
        marker = self.config_dir / management.RECOVERY_MARKER
        self.assertTrue(management.recovery_pending(self.state, config_path=self.config))
        old = json.loads(marker.read_text())
        # Earlier releases kept the same journal format in the instance's data directory.
        name = old['recovery_dir']
        (self.config_dir / name).rename(self.state / name)
        marker.rename(self.state / marker.name)
        management.recover_switch(self.config, self.token, self.store.db, state_dir=self.state)
        self.assertEqual(load_config(self.config)['chat_id'], 1)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)

    def test_corrupt_database_is_preserved_and_replaced_under_one_lock(self):
        backup = self.backup()
        self.store.close()
        self.dbpath.write_bytes(b'broken SQLite file')
        prepare = maintenance._prepare_restore

        def verify_lock(path):
            with self.assertRaises(RuntimeError):
                with InstanceLock(self.lock):
                    self.fail('restore released its lock')
            prepare(path)

        with patch.object(maintenance, '_prepare_restore', side_effect=verify_lock):
            result = self.restore(backup)
        safety = Path(result['safety_backup'])
        self.assertEqual(safety.parent, self.config_dir)
        self.assertEqual((safety / 'monitor.sqlite3').read_bytes(), b'broken SQLite file')
        with closing(sqlite3.connect(self.dbpath)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 2)

    def test_legacy_multi_target_backup_and_filtered_export(self):
        self.store.close()
        self.dbpath.unlink()
        target_a = self.cfg['targets'][0]
        self.cfg['targets'] = [{**target_a, 'target': B}, target_a]
        self.config.write_text(json.dumps(self.cfg))
        legacy(self.dbpath, self.cfg)
        old = sqlite3.connect(self.dbpath)
        with old:
            old.execute("UPDATE events SET payload='{}'")
        old.close()
        self.assertEqual(maintenance.verify_backup(self.backup())['schema_version'], 1)
        destination = self.root / 'events.json'
        self.assertEqual(maintenance.export_data(self.dbpath, destination, format='json', target=A)['count'], 1)
        event, = json.loads(destination.read_text())
        self.assertEqual((event['target'], event['observer_uid'], event['payload']), (A, '12345', {}))
        self.cfg['targets'].pop()
        self.config.write_text(json.dumps(self.cfg))
        with self.assertRaises(ValueError):
            self.backup()

    def test_backup_verifies_configured_bot_and_expected_sender(self):
        self.config.write_text(json.dumps({**self.cfg, 'notification_bot_id': '200'}))
        with self.assertRaises(ValueError):
            self.backup()
        self.config.write_text(json.dumps({**self.cfg, 'notification_bot_id': '100'}))
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO meta VALUES ('notification_sender',?)",
                                  (json.dumps({'expected_bot_id': '200'}),))
        with self.assertRaises(ValueError):
            self.backup()

    def test_revision_streams_large_file(self):
        path = self.root / 'large'
        data = bytes(range(256)) * 16384
        path.write_bytes(data)
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('whole-file allocation')):
            self.assertEqual(management.revision(path), hashlib.sha256(data).hexdigest())

    @unittest.skipUnless(os.geteuid() == 0, 'requires distinct administrator and service accounts')
    def test_native_service_can_open_restored_files_but_not_admin_recovery(self):
        self.root.chmod(0o755)
        os.chown(self.config_dir, 0, 65534)
        os.chmod(self.config_dir, 0o750)
        os.chown(self.config, 0, 65534)
        os.chown(self.state, 65534, 65534)
        backup = self.backup()
        result = self.switch()
        recovery = Path(result['recovery_directory'])
        self.assertEqual(recovery.parent, self.config_dir)
        self.assertEqual((self.config.stat().st_gid, self.config.stat().st_mode & 0o777), (65534, 0o640))
        self.store.close()
        self.config.unlink()
        self.dbpath.unlink()
        legacy_marker = self.state / management.RESTORE_MARKER
        legacy_marker.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'administrator-controlled'):
            self.restore(backup)
        legacy_marker.unlink()
        self.restore(backup)
        self.assertEqual((self.dbpath.stat().st_uid, self.dbpath.stat().st_mode & 0o777), (65534, 0o600))
        pid = os.fork()
        if pid == 0:
            try:
                os.chdir(self.root)
                os.setgroups([])
                os.setgid(65534)
                os.setuid(65534)
                accessible = os.access(recovery.relative_to(self.root)/'telegram_token', os.R_OK)
                if load_config(self.config.relative_to(self.root))['observer_uid'] != '12345' or accessible:
                    os._exit(1)
                with self.dbpath.relative_to(self.root).open('r+b'):
                    pass
                os._exit(0)
            except BaseException:
                os._exit(2)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 0)
