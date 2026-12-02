"""Sequential per-target collector, independent durable notifier and heartbeat."""
from __future__ import annotations
import dataclasses
import json
import logging
import os
from pathlib import Path
import re
import signal
import threading
import time

from .config import REQUEST_SPACING, sampling_gap_limit
from .domain import Observation, Problem, State, advance, retry_delay
from .locking import InstanceLock
from .menu_settings import effective_settings
from .storage import Store
from .transport import DouyinClient, TelegramClient

ACCOUNT_REASONS = {'login_expired', 'account_mismatch', 'identity_unverified'}
HEARTBEAT_SECONDS = 15
WORKER_RETRY_SECONDS = 15
PRUNE_INTERVAL = 3600
logger = logging.getLogger('douyin_monitor')


def _log(message, *, level=logging.INFO, **fields):
    logger.log(level, message, extra={'fields': fields})


def _secret(path):
    # Parallel-owned dependency is resolved only at the execution boundary.
    from .credentials import read_secret
    return read_secret(path)


def _session(credentials_dir):
    token = _secret(Path(credentials_dir) / 'douyin_session')
    if not re.fullmatch(r'[0-9a-fA-F]{32}', token):
        raise ValueError('invalid session credential')
    return token


def _bot_token(credentials_dir):
    token = _secret(Path(credentials_dir) / 'telegram_token')
    if not re.fullmatch(r'[1-9][0-9]*:[A-Za-z0-9_-]+', token):
        raise ValueError('invalid notification credential')
    return token


def _heartbeat(path, stop):
    db = Store(path)
    try:
        db.runtime_metadata(heartbeat_worker='running')
        while not stop.wait(HEARTBEAT_SECONDS):
            try:
                db.runtime_metadata(heartbeat_at=time.time())
            except Exception:
                logger.warning('heartbeat_write_failed', extra={'fields': {'reason': 'storage_error'}})
    finally:
        db.close()


class Worker:
    """The collector restarts an unavailable worker; each thread owns its DB connection."""
    def __init__(self, name, status_key, target, args):
        self.name = name
        self.status_key = status_key
        self.target = target
        self.args = args
        self.thread = None
        self.retry_at = 0

    def _run(self):
        try:
            self.target(*self.args)
        except Exception:
            _log('worker_failed', level=logging.ERROR, worker=self.name)

    def maintain(self, db):
        now = time.monotonic()
        if self.thread is not None:
            if self.thread.is_alive():
                return
            self.thread.join()
            self.thread = None
            self.retry_at = now + WORKER_RETRY_SECONDS
            db.runtime_metadata(**{self.status_key: 'retrying'})
        if now < self.retry_at:
            return
        thread = threading.Thread(target=self._run, name=self.name)
        db.runtime_metadata(**{self.status_key: 'starting'})
        try:
            thread.start()
        except RuntimeError:
            self.retry_at = now + WORKER_RETRY_SECONDS
            db.runtime_metadata(**{self.status_key: 'retrying'})
            _log('worker_start_failed', level=logging.ERROR, worker=self.name)
        else:
            self.thread = thread


class CollectorProgress:
    """Only the collector advances this clock; heartbeat never renews its lease.

    Deadlines are health budgets, not hard cancellation of urllib socket waits.
    Explicit scheduled backoff is included so an idle wait is not a hung call.
    """
    def __init__(self, db, cfg, targets):
        self.db = db
        self.poll_seconds = cfg['poll_seconds']
        self.request_timeout = cfg.get('request_timeout', 12)
        self.budget: float = max(90.0, self.request_timeout * 4)
        self.targets = [target['target'] for target in targets]
        self.last_completed_at = None

    def mark(self, phase, *, target=None, next_due_at=None, completed_at=None):
        now = time.time()
        if completed_at is not None:
            self.last_completed_at = completed_at
        deadline = None if phase in ('idle', 'stopped') else (
            max(now, next_due_at) if next_due_at is not None else now) + self.budget
        self.db.runtime_metadata(collector={
            'version': 1, 'phase': phase, 'updated_at': now,
            'deadline_at': deadline, 'last_completed_at': self.last_completed_at,
            'next_due_at': next_due_at, 'active_target': target,
            'enabled_targets': self.targets, 'poll_seconds': self.poll_seconds,
            'request_timeout': self.request_timeout,
        })


def sender_loop(path, cfg, credentials_dir, stop, fatal):
    """Single owner of delivery; failures never block the sampling thread."""
    db = Store(path)
    client = None
    bot_id = None
    try:
        db.runtime_metadata(notification_worker='running')
        while not stop.is_set():
            try:
                if client is None:
                    if db.notification_sender().get('status') == 'blocked' and not db.sender_retry_requested():
                        stop.wait(1)
                        continue
                    token = _bot_token(credentials_dir)
                    credential_bot = token.split(':', 1)[0]
                    try:
                        db.check_notification_bot(credential_bot)
                    except ValueError:
                        fatal.set(); stop.set()
                        _log('notification_binding_mismatch', level=logging.ERROR)
                        break
                    candidate = TelegramClient(token, cfg.get('telegram_proxy'), timeout=cfg.get('request_timeout', 12))
                    try:
                        identity = candidate.get_me()
                    except Problem as error:
                        if not error.permanent:
                            delay = max(30, error.retry_after)
                            _log('notification_identity_retry', level=logging.WARNING, reason=error.code, delay=delay)
                            stop.wait(min(delay, threading.TIMEOUT_MAX))
                            continue
                        db.block_notification_sender(credential_bot, error, time.time())
                        _log('notification_sender_blocked', level=logging.ERROR,
                             reason='sender_auth_permanent', error=error.code, detail=error.detail)
                        stop.wait(1)
                        continue
                    bot_id = str(identity['id'])
                    if bot_id != token.split(':', 1)[0]:
                        fatal.set(); stop.set()
                        _log('notification_binding_mismatch')
                        break
                    try:
                        db.bind_notification_bot(bot_id)
                    except ValueError:
                        fatal.set(); stop.set()
                        _log('notification_binding_mismatch')
                        break
                    client = candidate
                rows = db.pending(time.time())
                if not rows:
                    stop.wait(0.25)
                    continue
                row = rows[0]
                if row['bot_id'] != bot_id:
                    fatal.set(); stop.set()
                    _log('notification_binding_mismatch')
                    break
                try:
                    message_id = client.send(json.loads(row['payload']))
                    db.mark_sent(row['id'], message_id, time.time())
                    _log('telegram_accepted', outbox_id=row['id'], message_id=message_id)
                except Problem as error:
                    delay = max(error.retry_after, min(3600, 30 * 2 ** min(row['attempts'], 7)))
                    db.mark_failed(row['id'], error.code, time.time(), delay, permanent=error.permanent)
                    _log('notification_blocked' if error.permanent else 'notification_retry', level=logging.ERROR if error.permanent else logging.WARNING, outbox_id=row['id'], reason=error.code, delay=delay)
            except Exception:
                # Do not log raw exception, token-bearing URL, request, or response.
                logger.warning('notification_worker_unavailable', extra={'fields': {'reason': 'notification_error'}})
                client = None
                stop.wait(30)
    finally:
        db.close()


def _delay(state, cfg, problem):
    if state.mode != 'unknown':
        state.next_delay = cfg['poll_seconds']
    else:
        count = state.timeout_streak if state.reason == 'network_timeout' else state.failures
        state.next_delay = retry_delay(state.reason, count, cfg['poll_seconds'],
                                       problem.retry_after if problem else 0,
                                       timeout_alert_after=cfg['timeout_alert_after'])


def _advance(state, observation: Observation | None, problem, now, cfg, *, notify_allowed=True):
    if observation is not None and problem is None:
        from .health import observation_issue
        issue = observation_issue(observation.active_at, observation.server_at, now,
                                  now=now, poll_seconds=cfg['poll_seconds'])
        if issue:
            problem = Problem('future_active_time' if issue == 'future_active_time' else 'server_clock_invalid')
    enabled_count = sum(t['enabled'] for t in cfg.get('targets', ()))
    events = advance(state, observation, problem, now, cfg['offline_after_seconds'],
                     cfg['unknown_reason_cooldown'], max_gap=sampling_gap_limit(cfg['poll_seconds'], enabled_count),
                     timeout_alert_after=cfg['timeout_alert_after'], notify_allowed=notify_allowed)
    _delay(state, cfg, problem)
    return events


def _recover_account(db, previous, cfg, now):
    # Account checks have no activity timestamps or presence classification.
    state = State(last_success_at=now, last_attempt_at=now, next_delay=cfg['poll_seconds'])
    event = {'kind': 'recovered', 'at': now, 'reason': previous.reason, 'notify': previous.unknown_alerted}
    db.save_account(state, [event], cfg, now)
    return state


def _sample_record(state, observation, now):
    return {'observed_at': now, 'mode': state.mode, 'reason': state.reason,
            'returned_active_at': observation.active_at if observation else None,
            'server_at': observation.server_at if observation else None,
            'next_delay': state.next_delay, 'timeout_streak': state.timeout_streak,
            'unknown_alerted': state.unknown_alerted}


def _target_schedule(db, cfg, previous_states, now, *, reset=False, once=False):
    targets = [t for t in cfg['targets'] if t['enabled']]
    states, due = {}, {}
    for target in targets:
        key = target['target']
        state = previous_states.get(key) if previous_states is not None else None
        if state is None:
            state = db.load(key)
            state.reset_confidence(rebaseline=previous_states is not None)
            if state.reason in ACCOUNT_REASONS:
                # Older stores copied the shared account episode into target state.
                state.unknown_alerted = False
                state.notified_reason = ''
                state.notified_at = 0
        elif reset:
            # A new classification threshold takes a baseline on the next sample.
            state.reset_confidence(rebaseline=True)
        states[key] = state
        interval = cfg['poll_seconds']
        if state.mode == 'unknown':
            interval = max(interval, state.next_delay)  # preserve upstream backoff
        due[key] = now if once else max(now, state.last_attempt_at + interval)
    return targets, states, due


def run(cfg, credentials_dir, state_dir, log_dir, *, once=False, no_notify=False, config_path=None,
        telegram_menu=False):
    from .observability import prune_logs, setup_logging
    from .paths import managed_path
    from .management import assert_no_recovery
    from . import __version__
    state_dir = managed_path(state_dir)
    log_dir = managed_path(log_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = state_dir / 'monitor.sqlite3'
    with InstanceLock(state_dir / 'monitor.lock'):
        assert_no_recovery(state_dir, config_path=config_path)
        if config_path is not None:
            from .config import load_config
            cfg = load_config(config_path)
        session = _session(credentials_dir)
        token = None
        try:
            token = _bot_token(credentials_dir)
        except (OSError, ValueError):
            pass
        setup_logging(log_dir, secrets=tuple(v for v in (session, token) if v),
                      retention_days=cfg.get('log_retention_days', 14), max_bytes=cfg.get('log_max_bytes', 10485760),
                      total_bytes=cfg.get('log_total_bytes', 104857600))
        db = Store(path)
        stop, fatal = threading.Event(), threading.Event()
        workers, previous_handlers = [], {}
        started = False
        progress = None
        try:
            db.bind(cfg)
            # Reject known credential switches before any collection, even if getMe is down.
            if not no_notify and token:
                db.check_notification_bot(token.split(':', 1)[0])
            client = DouyinClient(session, timeout=cfg.get('request_timeout', 12))
            base_cfg = cfg
            cfg, settings_revision = effective_settings(db.db, base_cfg)
            now = time.time()
            targets, states, due = _target_schedule(db, cfg, None, now, once=once)
            account = db.load_account()
            account.reset_confidence()
            identity_until = 0
            account_due = now if once or account.mode != 'unknown' else max(now, account.last_attempt_at + account.next_delay)
            last_request = 0.0
            if threading.current_thread() is threading.main_thread():
                for sig in (signal.SIGTERM, signal.SIGINT):
                    previous_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, lambda *_: stop.set())
            db.runtime_metadata(heartbeat_at=now, started_at=now, stopped_at=None, pid=os.getpid(),
                                status='running', menu_worker='disabled', settings_revision=settings_revision,
                                baseline_after={})
            started = True
            progress = CollectorProgress(db, cfg, targets)
            progress.mark('starting' if targets else 'idle')
            _log('service_started', version=__version__, pid=os.getpid(), targets=len(targets))
            workers.append(Worker('monitor-heartbeat', 'heartbeat_worker', _heartbeat, (path, stop)))
            if not no_notify:
                workers.append(Worker('telegram-outbox', 'notification_worker', sender_loop,
                                      (path, cfg, credentials_dir, stop, fatal)))
            else:
                db.runtime_metadata(notification_worker='disabled')
            menu_active = telegram_menu and not no_notify and not once and cfg['chat_id'] > 0 and cfg.get('thread_id') is None
            if menu_active:
                from .menu_worker import run_menu
                workers.append(Worker('telegram-menu', 'menu_worker', run_menu, (path, base_cfg, credentials_dir, stop)))
            elif telegram_menu and not (no_notify or once):
                db.runtime_metadata(menu_worker='private_chat_required')
            baseline_after = {}
            next_prune = 0.0
            while not stop.is_set():
                for worker in workers:
                    worker.maintain(db)
                now = time.time()
                if menu_active:
                    updated, revision = effective_settings(db.db, base_cfg)
                    if settings_revision != revision:
                        reset = cfg['offline_after_seconds'] != updated['offline_after_seconds']
                        old_keys = set(states)
                        targets, states, due = _target_schedule(db, updated, states, now, reset=reset)
                        for key in states:
                            if reset or key not in old_keys:
                                baseline_after[key] = now
                        cfg, settings_revision = updated, revision
                        progress.poll_seconds = cfg['poll_seconds']
                        progress.targets = [t['target'] for t in targets]
                        db.runtime_metadata(settings_revision=revision, baseline_after=baseline_after)
                        progress.mark('starting' if targets else 'idle')
                ready = [t for t in targets if once or due[t['target']] <= now]
                if (not ready or account_due > now) and now >= next_prune:
                    db.prune_history(now, cfg['retention_days'])
                    prune_logs(now)
                    next_prune = now + PRUNE_INTERVAL
                if ready and (once or account_due <= now):
                    shared_problem = None
                    try:
                        if now >= identity_until:
                            progress.mark('identity')
                            client.verify_identity(cfg['observer_uid'])
                            identity_until = time.time() + 3600
                    except Problem as error:
                        shared_problem = error
                    except Exception:
                        shared_problem = Problem('internal_error')
                    account_recorded = False
                    settings_changed = False
                    for target in ready:
                        if stop.is_set():
                            break
                        if menu_active and effective_settings(db.db, base_cfg)[1] != settings_revision:
                            settings_changed = True
                            break
                        key = target['target']
                        state = states[key]
                        observation, problem = None, shared_problem
                        if problem is None:
                            progress.mark('presence', target=key)
                            wait = max(0, REQUEST_SPACING - (time.monotonic() - last_request))
                            if stop.wait(wait):
                                break
                            try:
                                observation = client.presence(key)
                            except Problem as error:
                                problem = error
                                if error.code in ACCOUNT_REASONS:
                                    shared_problem = error
                            except Exception:
                                problem = Problem('internal_error')
                            finally:
                                last_request = time.monotonic()
                        now = time.time()
                        progress.mark('commit', target=key)
                        if shared_problem and not account_recorded:
                            identity_until = 0
                            if shared_problem.code == 'network_timeout':
                                # A failed identity call is also this pass's failed target
                                # observation. Adopt the longest affected target episode
                                # BEFORE advancing once, so interface changes cannot hide
                                # the third consecutive timeout. One account owns the alert.
                                inherited = max((states[t['target']].timeout_streak
                                                 for t in ready if states[t['target']].reason == 'network_timeout'), default=0)
                                if inherited:
                                    account.mode = 'unknown'
                                    account.reason = 'network_timeout'
                                    account.unknown_since = account.unknown_since or now
                                # The target episodes are authoritative: a non-timeout
                                # result in between identity failures breaks the streak.
                                account.timeout_streak = inherited
                            events = _advance(account, None, shared_problem, now, cfg)
                            db.save_account(account, events, cfg, now)
                            account_due = now + account.next_delay
                            account_recorded = True
                        elif account.mode == 'unknown' and account.reason not in ACCOUNT_REASONS and not shared_problem and (
                                observation is not None or (account.reason == 'network_timeout'
                                                            and problem and problem.code != 'network_timeout')):
                            # Identity succeeded and collection did not continue the
                            # timeout. Account health can recover despite an unrelated
                            # target error, without consuming that target's own episode.
                            account = _recover_account(db, account, cfg, now)
                            account_due = now
                        covered = bool(shared_problem and account.unknown_alerted
                                       and account.notified_reason == shared_problem.code)
                        events = _advance(state, observation, problem, now, cfg, notify_allowed=not covered)
                        if covered:
                            # Only an actually queued matching shared alert supersedes a
                            # target episode. Clear its local ownership, not its counters.
                            # Local failures after identity returns can therefore alert.
                            events = [{**e, 'scope_reason': 'account'} for e in events]
                            state.unknown_alerted = False
                            state.notified_reason = ''
                            state.notified_at = 0
                        record = _sample_record(state, observation, now)
                        db.save(state, record, events, {**cfg, **target}, cfg['retention_days'],
                                announce=state.mode != 'unknown' and not no_notify)
                        next_prune = now + PRUNE_INTERVAL
                        progress.mark('commit', target=key, completed_at=time.time())
                        due[key] = now + state.next_delay
                        _log('sample', level=logging.WARNING if state.mode == 'unknown' else logging.INFO, target=key, **record)
                        if once:
                            print(json.dumps({**record, 'target': key, 'events': [e['kind'] for e in events]}, ensure_ascii=False), flush=True)
                    # A successful profile lookup may be followed by a login error
                    # from any target. Decide login recovery after the whole pass.
                    if settings_changed:
                        continue
                    if (not stop.is_set() and shared_problem is None and account.mode == 'unknown'
                            and account.reason in ACCOUNT_REASONS):
                        account_due = time.time()
                        account = _recover_account(db, account, cfg, account_due)
                if once:
                    break
                next_due = min(due.values(), default=time.time() + HEARTBEAT_SECONDS)
                actual_due = max(time.time(), next_due, account_due)
                progress.mark('waiting' if targets else 'idle', next_due_at=actual_due if targets else None)
                wait = min(HEARTBEAT_SECONDS, max(0.05, actual_due - time.time()))
                stop.wait(wait)
            return 1 if fatal.is_set() else 0
        finally:
            stop.set()
            # Never release the instance lock while any network/storage worker can
            # still mutate this database. Configured socket timeout bounds normal joins.
            for worker in workers:
                if worker.thread is not None:
                    worker.thread.join()
            try:
                if started:
                    if progress is not None:
                        progress.mark('stopped')
                    db.runtime_metadata(heartbeat_at=time.time(), stopped_at=time.time(), status='stopped',
                                        **{worker.status_key: 'stopped' for worker in workers})
                    _log('service_stopped', pid=os.getpid(), fatal=fatal.is_set())
            finally:
                db.close()
                for sig, handler in previous_handlers.items():
                    signal.signal(sig, handler)


def probe(cfg, credentials_dir):
    client = DouyinClient(_session(credentials_dir), timeout=cfg.get('request_timeout', 12))
    try:
        client.verify_identity(cfg['observer_uid'])
    except Problem as error:
        return {'identity_verified': False, 'reason': error.code, 'targets': {}}
    result = {'identity_verified': True, 'targets': {}}
    for target in cfg['targets']:
        if not target['enabled']:
            continue
        try:
            observation = client.presence(target['target'])
            state = State()
            _advance(state, observation, None, time.time(), cfg)
            if state.mode == 'unknown':
                raise Problem(state.reason)
            result['targets'][target['target']] = {**dataclasses.asdict(observation),
                                                  'mode': state.mode}
        except Problem as error:
            result['targets'][target['target']] = {'mode': 'unknown', 'reason': error.code}
            if error.code in ACCOUNT_REASONS:
                break
    return result
