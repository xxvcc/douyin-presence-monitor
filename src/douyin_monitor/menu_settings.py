"""Durable, revision-checked Telegram controls for the collector's local configuration."""
from contextlib import closing, contextmanager
import hashlib
import json
import re
import secrets
import sqlite3

from .config import validate_config
from .credentials import ensure_plain_path

_KEY = 'telegram_menu_settings'
_RULES = {'poll_seconds', 'offline_after_seconds', 'timeout_alert_after'}


class StaleMenuSettings(ValueError):
    """The operator must preview the current settings before confirming a change."""


def _fingerprint(cfg):
    # Array order is significant: callback buttons address targets by position.
    raw = json.dumps(cfg, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _stored(connection):
    row = connection.execute('SELECT value FROM meta WHERE key=?', (_KEY,)).fetchone()
    if not row:
        return {}
    state = json.loads(row[0])
    if (not isinstance(state, dict) or set(state) != {'base', 'revision', 'rules', 'enabled'}
            or not isinstance(state['revision'], str) or not re.fullmatch(r'[a-f0-9]{20}', state['revision'])):
        raise ValueError('invalid menu settings')
    return state


def _current(cfg, stored):
    fingerprint = _fingerprint(cfg)
    if stored.get('base') != fingerprint:
        previous = stored.get('revision', '')
        revision = hashlib.sha256((fingerprint + previous).encode()).hexdigest()[:20]
        return cfg, revision
    rules = stored['rules']
    enabled = stored['enabled']
    if (not isinstance(rules, dict) or rules.keys() - _RULES or not isinstance(enabled, dict)
            or enabled.keys() - {t['target'] for t in cfg.get('targets', [])}
            or any(type(value) is not bool for value in enabled.values())):
        raise ValueError('invalid menu settings')
    if not rules and not enabled:
        return cfg, stored['revision']
    targets = [{**t, 'enabled': enabled.get(t['target'], t['enabled'])} for t in cfg['targets']]
    return validate_config({**cfg, **rules, 'targets': targets}), stored['revision']


def effective_settings(connection, base_cfg):
    """Read one committed set of overrides. The caller owns the base configuration."""
    return _current(base_cfg, _stored(connection))


def _read_stored(path):
    path = ensure_plain_path(path)
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        if db.execute('PRAGMA user_version').fetchone()[0] != 2:
            return {}
        return _stored(db)


def read_effective_settings(path, base_cfg):
    """Read settings without creating a database or migrating a legacy instance."""
    return _current(base_cfg, _read_stored(path))[0]


def _save(connection, cfg, updated=None):
    rules = {}
    enabled = {}
    if updated is not None:
        rules = {k: updated[k] for k in _RULES if updated[k] != cfg[k]}
        enabled = {t['target']: t['enabled'] for t, base in zip(updated['targets'], cfg['targets'])
                   if t['enabled'] != base['enabled']}
    state = {'base': _fingerprint(cfg), 'revision': secrets.token_hex(10),
             'rules': rules, 'enabled': enabled}
    connection.execute('INSERT INTO meta(key,value) VALUES(?,?) '
                       'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (_KEY, json.dumps(state, separators=(',', ':'))))
    return state['revision']


def reset_settings(connection, cfg):
    """Invalidate outstanding buttons in the caller's transaction."""
    _save(connection, cfg)


def reconcile_settings(connection, cfg):
    """Observe a changed file at startup, including manual offline edits."""
    if _stored(connection).get('base') != _fingerprint(cfg):
        reset_settings(connection, cfg)


@contextmanager
def _transaction(connection):
    if connection.in_transaction:
        # The poller can commit a confirmed setting together with its update cursor.
        yield
    else:
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            yield


def start_menu_session(connection, base_cfg):
    """Expire mutation buttons on consumer startup, including after restoring a backup."""
    with _transaction(connection):
        effective, _ = effective_settings(connection, base_cfg)
        _save(connection, base_cfg, effective)


def apply_setting(connection, base_cfg, expected_revision, key, value, *, target=None):
    """Set exactly one allowed value and rotate the revision, even for a no-op."""
    with _transaction(connection):
        current, revision = effective_settings(connection, base_cfg)
        if expected_revision != revision:
            raise StaleMenuSettings('menu settings changed')
        if key == 'enabled':
            if type(value) is not bool or target not in {t['target'] for t in current['targets']}:
                raise ValueError('invalid menu target setting')
            targets = [{**t, 'enabled': value} if t['target'] == target else t for t in current['targets']]
            updated = validate_config({**current, 'targets': targets})
        elif key in _RULES and target is None:
            updated = validate_config({**current, key: value})
        else:
            raise ValueError('invalid menu setting')
        return updated, _save(connection, base_cfg, updated)


@contextmanager
def local_settings_database(path):
    """Join settings reconciliation to a stopped-service CLI file edit if initialized."""
    from .storage import _schema
    if not _read_stored(path):
        yield None
        return
    db = sqlite3.connect(ensure_plain_path(path).as_uri() + '?mode=rw', uri=True, timeout=5)
    try:
        db.execute('PRAGMA trusted_schema=OFF')
        with _transaction(db):
            if _schema(db) == 2:
                yield db
            else:
                yield None
    finally:
        db.close()
