"""Telegram private chat menu, served through an independent outgoing long poll."""
import json
from pathlib import Path
import threading
import time

from .credentials import read_secret
from .domain import Problem
from .menu_settings import start_menu_session
from .menu_views import parse_update, render_request
from .messages import telegram_payload
from .storage import Store, _meta, _put
from .transport import TelegramClient

POLL_SECONDS = 8
CURSOR_TTL = 2 * 86400


class MenuUnavailable(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


def _check_binding(db, cfg, bot_id):
    try:
        binding = db.check_binding(cfg)
        db.check_notification_bot(bot_id)
    except ValueError:
        raise MenuUnavailable('binding_unavailable') from None
    if not binding or _meta(db.db, 'notification_bot') != bot_id:
        raise MenuUnavailable('binding_unavailable')


def _connect(db, cfg, credentials_dir):
    try:
        token = read_secret(Path(credentials_dir) / 'telegram_token')
    except (OSError, ValueError):
        raise MenuUnavailable('credential_unavailable') from None
    bot_id = token.split(':', 1)[0]
    _check_binding(db, cfg, bot_id)
    client = TelegramClient(token, cfg.get('telegram_proxy'), timeout=min(10, cfg.get('request_timeout', 12)))
    if str(client.get_me()['id']) != bot_id:
        raise MenuUnavailable('binding_unavailable')
    if client.has_webhook():
        raise MenuUnavailable('webhook_active')
    return client, bot_id


def _offset(connection, bot_id, now):
    raw = _meta(connection, 'menu_cursor:' + bot_id)
    if raw is not None:
        last_id, processed_at = json.loads(raw)
        # Telegram retains updates for 24h and may pick a random next ID after
        # a week of inactivity. An expired high offset could discard new input.
        if now - processed_at < CURSOR_TTL:
            return last_id + 1
    return None


def _consume(db, cfg, path, bot_id, update):
    now = time.time()
    request = parse_update(update, cfg, bot_id)
    # Rendering a sampled day's history can involve thousands of rows. Give the
    # collector and notifier the writer slot while this read-only view is built.
    timeline = request is not None and request[1].startswith('tl:')
    response = None
    if timeline:
        _check_binding(db, cfg, bot_id)
        offset = _offset(db.db, bot_id, now)
        if offset is not None and update['update_id'] < offset:
            return None
        response = render_request(request, cfg=cfg, path=path, connection=db.db)
    with db.db:
        db.db.execute('BEGIN IMMEDIATE')
        _check_binding(db, cfg, bot_id)
        offset = _offset(db.db, bot_id, now)
        if offset is not None and update['update_id'] < offset:
            return None
        if request is not None and not timeline:
            response = render_request(request, cfg=cfg, path=path, connection=db.db)
        # Commit the operator's setting and its update ID together before a
        # network call can lose a reply or a restart can replay a confirmation.
        _put(db.db, 'menu_cursor:' + bot_id, json.dumps([update['update_id'], now]))
    return response


def _reply(client, cfg, update, response):
    callback_id, text, rows = response
    if callback_id is not None:
        try:
            client.answer_callback(callback_id)
        except Problem as error:
            if error.detail not in ('http=400', 'telegram_code=400'):
                raise
            # The loading indicator can expire before Telegram delivers a queued callback.
        message = update['callback_query']['message']
        if message.get('text') == text and message.get('reply_markup') == {'inline_keyboard': rows}:
            return
        message_id = message.get('message_id')
        if type(message_id) is int and message_id > 0:
            try:
                client.edit_menu(cfg['chat_id'], message_id, text, rows)
                return
            except Problem as error:
                if error.detail not in ('http=400', 'telegram_code=400'):
                    raise
                # The old private menu can have been deleted or become uneditable.
    payload = telegram_payload(cfg, text)
    payload.update(disable_notification=True, reply_markup={'inline_keyboard': rows})
    client.send(payload)


def _backoff(error, failures):
    delay = min(120, 2 ** min(failures, 7))
    if isinstance(error, MenuUnavailable):
        return error.status, max(delay, 60 if error.status == 'webhook_active' else 10)
    if error.code == 'rate_limited':
        return 'rate_limited', max(error.retry_after, delay, 1)
    return 'retrying', max(60 if error.permanent else 1, delay)


def run_menu(path, cfg, credentials_dir, stop):
    db = Store(path)
    client = None
    session_started = False
    register_at = 0
    report_at = 0
    failures = 0
    try:
        if type(cfg.get('chat_id')) is not int or cfg['chat_id'] <= 0 or cfg.get('thread_id') is not None:
            db.runtime_metadata(menu_worker='private_chat_required')
            return
        while not stop.is_set():
            try:
                if client is None:
                    client, bot_id = _connect(db, cfg, credentials_dir)
                    if not session_started:
                        start_menu_session(db.db, cfg)
                        session_started = True
                if time.monotonic() >= register_at:
                    try:
                        client.register_menu(cfg['chat_id'])
                    except Problem as error:
                        if error.code == 'rate_limited':
                            raise
                        # /menu still works when Telegram declines to list it.
                        register_at = time.monotonic() + 300
                    else:
                        register_at = float('inf')
                try:
                    updates = client.get_updates(_offset(db.db, bot_id, time.time()), POLL_SECONDS)
                except Problem as error:
                    if error.detail not in ('http=409', 'telegram_code=409'):
                        raise
                    # Another consumer owns this bot. Do not repeatedly displace it.
                    db.runtime_metadata(menu_worker='poll_conflict', menu_retry_at=None)
                    stop.wait()
                    return
                if stop.is_set():
                    break
                for update in updates:
                    response = _consume(db, cfg, path, bot_id, update)
                    if response is not None:
                        _reply(client, cfg, update, response)
                if time.monotonic() >= report_at:
                    db.runtime_metadata(menu_worker='running', menu_last_poll_at=time.time(), menu_retry_at=None)
                    report_at = time.monotonic() + 60
                failures = 0
            except (MenuUnavailable, Problem) as error:
                failures += 1
                status, delay = _backoff(error, failures)
                db.runtime_metadata(menu_worker=status, menu_retry_at=time.time() + delay)
                client = None
                report_at = 0
                stop.wait(min(delay, threading.TIMEOUT_MAX))
    finally:
        db.close()
