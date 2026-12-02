"""Private Telegram menu for the configured recipient, using plain text and inline buttons."""
import datetime as dt
import hashlib
import re
import time

from .domain import LABELS, REASONS
from .health import health_report
from .menu_settings import StaleMenuSettings, apply_setting, effective_settings
from .messages import TZ, duration_label, stamp
from .storage import health_snapshot, list_events
from .timeline import daily_timeline, timeline_days

_PAGE_SIZE = 5
_RULES = {
    'poll': ('poll_seconds', '采样间隔', (30, 60, 120, 300)),
    'offline': ('offline_after_seconds', '疑似离线阈值', (600, 900, 1800, 3600)),
    'timeout': ('timeout_alert_after', '连续超时告警', (1, 3, 5, 10)),
}
_EVENTS = {'baseline': '建立基线', 'started': '启动监测', 'unknown': '状态未知',
           'recovered': '恢复采样', 'online': '检测到近期活跃', 'offline': '疑似离线'}
_COMMANDS = {'/start': 'home', '/menu': 'home', '/status': 'status:0',
             '/events': 'events', '/settings': 'settings'}


def _button(text, action):
    return {'text': text, 'callback_data': 'dpm:' + action}


def _navigation():
    return [[_button('今日时间轴', 'tl:today:0'), _button('往日时间轴', 'tl:past:0')],
            [_button('采集状态', 'status:0'), _button('最近事件', 'events')],
            [_button('监测设置', 'settings'), _button('刷新看板', 'home')]]


def _pagination(action, page, total):
    buttons = []
    if page > 0:
        buttons.append(_button('上一页', f'{action}:{page - 1}'))
    if (page + 1) * _PAGE_SIZE < total:
        buttons.append(_button('下一页', f'{action}:{page + 1}'))
    return [buttons] if buttons else []


def _stamp(timestamp):
    try:
        return stamp(timestamp)
    except (OSError, OverflowError, ValueError, TypeError):
        return '时间不可用'


def _target_status(target, health):
    if not target['enabled']:
        return '已暂停'
    return LABELS.get(health['targets'][target['target']]['effective_mode'], LABELS['unknown'])


def _status(cfg, path, connection, page=None):
    snapshot = health_snapshot(path, include_targets=True)
    health = health_report(snapshot, cfg)
    states = snapshot.get('targets', {})
    targets = cfg['targets']
    if page is None:
        times = [states.get(t['target'], {}).get('last_success_at') for t in targets if t['enabled']]
        last = max((t for t in times if isinstance(t, (int, float)) and t > 0), default=None)
        queue = dict(connection.execute("SELECT status, count(*) FROM outbox "
                                        "WHERE status IN ('blocked','pending') GROUP BY status"))
        state = '正常' if health['healthy'] else '需检查'
        lines = ['抖音监测看板', f'采集服务　{state}',
                 f'监测目标　{sum(t["enabled"] for t in targets)} / {len(targets)} 个已启用',
                 f'最近成功采样　{_stamp(last)}（北京时间）',
                 f'通知队列　{queue.get("pending", 0)} 条待发 · {queue.get("blocked", 0)} 条阻塞']
        if len(targets) == 1:
            lines.extend(('', f'{targets[0]["label"]} · {_target_status(targets[0], health)}'))
        return '\n'.join(lines), _navigation()
    page = min(page, max(0, (len(targets) - 1) // _PAGE_SIZE))
    lines = ['采集状态（北京时间）',
             '服务心跳　' + ('正常' if health['process']['healthy'] else '异常'),
             '采集调度　' + ('正常' if health['collector']['healthy'] else '异常')]
    for entry in targets[page * _PAGE_SIZE:(page + 1) * _PAGE_SIZE]:
        target = entry['target']
        view = health['targets'][target]
        current = _target_status(entry, health)
        state = states.get(target, {})
        lines.extend(('', f'{entry["label"]} · {current}',
                      '上次记录的活跃时间　' + _stamp(state.get('active_at')),
                      '最后成功采样　' + _stamp(state.get('last_success_at'))))
        if entry['enabled'] and current == LABELS['unknown']:
            reason = state.get('reason') or view['reason']
            if reason in REASONS:
                lines.append('原因　' + REASONS[reason][0])
            elif view['response_freshness'] == 'stale':
                lines.append('上次响应已过期')
    if not targets:
        lines.append('尚未配置监测目标。')
    rows = _pagination('status', page, len(targets))
    rows.append([_button('刷新状态', f'status:{page}'), _button('返回看板', 'home')])
    return '\n'.join(lines), rows


def _events(cfg, path):
    labels = {t['target']: t['label'] for t in cfg['targets']}
    rows = list_events(path, limit=10)
    lines = ['最近事件（北京时间，最新在前）']
    for row in rows:
        account = row.get('scope') == 'account'
        label = '观察账号' if account else labels.get(row.get('target'), '历史目标')
        name = _EVENTS.get(row['kind'], '监测事件')
        if account and row['kind'] in ('recovered', 'unknown'):
            name = '账号检查恢复' if row['kind'] == 'recovered' else '账号检查异常'
        reason = row['payload'].get('reason')
        detail = ''
        if reason in REASONS:
            detail = (' · 此前' if row['kind'] == 'recovered' else ' · ') + REASONS[reason][0]
        lines.extend(('', _stamp(row['created_at']), f'{label} · {name}{detail}'))
    if not rows:
        lines.append('还没有监测事件。')
    return '\n'.join(lines), [[_button('刷新事件', 'events'), _button('返回看板', 'home')]]


def _timeline_key(entry):
    # Stable across target reordering; keep even the longest target IDs out of callback data.
    return hashlib.sha256(entry['target'].encode()).hexdigest()[:16]


def _timeline_days(path, entry, key, today, direction=None, anchor=None):
    dates = timeline_days(path, entry['target'], today=today,
                          before=anchor if direction == 'older' else None,
                          after=anchor if direction == 'newer' else None)
    days = dates['days']
    lines = ['往日时间轴 · ' + entry['label'], '选择有采样记录的日期（北京时间）。' if days else '暂无保留的往日采样记录。']
    buttons = [_button(day.isoformat(), f'tl:day:{key}:{day:%Y%m%d}:0') for day in days]
    rows = [buttons[i:i+2] for i in range(0, len(buttons), 2)]
    nav = []
    if dates['has_newer']:
        nav.append(_button('较近日期', f'tl:dates:{key}:newer:{days[0]:%Y%m%d}'))
    if dates['has_older']:
        nav.append(_button('更早日期', f'tl:dates:{key}:older:{days[-1]:%Y%m%d}'))
    if not days and anchor is not None:
        nav.append(_button('重新选择日期', f'tl:dates:{key}'))
    if nav:
        rows.append(nav)
    rows.append([_button('查看今日', f'tl:day:{key}:today:0')])
    return '\n'.join(lines), rows


def _timeline_day(path, entry, key, day, today, page, cutoff_ms):
    data = daily_timeline(path, entry['target'], day, page=page, now=cutoff_ms / 1000)
    page, pages = data['page'], data['pages']
    title = '今日时间轴' if day == today else '往日时间轴'
    lines = [f'{title} · {entry["label"]}', f'{day.isoformat()}（北京时间）']
    if data['sample_count']:
        lines.append(f'共 {data["sample_count"]} 次采样 · 最新在前 · 第 {page+1}/{pages} 页')
        lines.append('')
        for seg in data['segments']:
            first = dt.datetime.fromtimestamp(seg['start_at'], TZ)
            last = dt.datetime.fromtimestamp(seg['end_at'], TZ)
            span = first.strftime('%H:%M:%S')
            if last != first:
                span += '–' + (last.strftime('%H:%M:%S') if last.date() == day else '24:00')
            if seg['mode'] == 'gap':
                lines.append(f'{span}　无采样')
            else:
                lines.append(f'{span}　{LABELS[seg["mode"]]} · {seg["count"]} 次')
    else:
        lines.append('这一天暂无采样记录。')
    route = f'tl:day:{key}:{day:%Y%m%d}'
    snapshot = f':{cutoff_ms}'
    nav = []
    if page > 0:
        nav.append(_button('上一页', f'{route}:{page-1}{snapshot}'))
    if page+1 < pages:
        nav.append(_button('下一页', f'{route}:{page+1}{snapshot}'))
    rows = [nav] if nav else []
    dates = f'tl:dates:{key}'
    if day == today:
        rows.append([_button('刷新今日', f'tl:day:{key}:today:0'), _button('选择往日', dates)])
    else:
        tomorrow = day + dt.timedelta(days=1)
        rows.append([_button('返回日期', f'{dates}:older:{tomorrow:%Y%m%d}'), _button('查看今日', f'tl:day:{key}:today:0')])
    return '\n'.join(lines), rows


def _timeline(cfg, path, action):
    now = time.time()
    today = dt.datetime.fromtimestamp(now, TZ).date()
    entries = cfg['targets']
    back = [_button('返回看板', 'home')]
    unavailable = '这个时间轴按钮已失效，请从看板重新选择。', [back]
    select = re.fullmatch(r'tl:(today|past):([0-9]+)', action)
    if select:
        mode, page_text = select.groups()
        if not entries:
            return '尚未配置监测目标。', [back]
        if len(entries) > 1:
            page = min(int(page_text), (len(entries)-1) // _PAGE_SIZE)
            rows = []
            for index in range(page * _PAGE_SIZE, min((page+1) * _PAGE_SIZE, len(entries))):
                entry = entries[index]
                key = _timeline_key(entry)
                link = f'tl:day:{key}:today:0' if mode == 'today' else f'tl:dates:{key}'
                rows.append([_button(f'{index+1}. {entry["label"][:32]}', link)])
            rows.extend(_pagination('tl:' + mode, page, len(entries)))
            rows.append(back)
            return ('今日时间轴' if mode == 'today' else '往日时间轴') + ' · 请选择目标', rows
        key = _timeline_key(entries[0])
        action = f'tl:day:{key}:today:0' if mode == 'today' else f'tl:dates:{key}'
    date_list = re.fullmatch(r'tl:dates:([0-9a-f]{16})(?::(older|newer):([0-9]{8}))?', action)
    daily = re.fullmatch(r'tl:day:([0-9a-f]{16}):(today|[0-9]{8}):([0-9]+)(?::([0-9]{1,14}))?', action)
    match = date_list or daily
    if not match:
        return unavailable
    key = match[1]
    entry = next((item for item in entries if _timeline_key(item) == key), None)
    if entry is None:
        return unavailable
    date_text = date_list[3] if date_list else daily[2]
    try:
        day = dt.date.fromisoformat(date_text) if date_text not in (None, 'today') else today
    except ValueError:
        return unavailable
    if day > today:
        return unavailable
    if date_list:
        body, rows = _timeline_days(path, entry, key, today, date_list[2], day if date_text else None)
    else:
        cutoff_ms = int(now * 1000)
        if daily[4] is not None:
            cutoff_ms = min(cutoff_ms, int(daily[4]))
        if dt.datetime.fromtimestamp(cutoff_ms / 1000, TZ).date() < day:
            return unavailable
        body, rows = _timeline_day(path, entry, key, day, today, int(daily[3]), cutoff_ms)
    if len(entries) > 1:
        mode = 'today' if daily and day == today else 'past'
        back.insert(0, _button('选择目标', f'tl:{mode}:{entries.index(entry) // _PAGE_SIZE}'))
    rows.append(back)
    return body, rows


def _rule_value(code, value):
    if code == 'timeout':
        return f'{value:g} 次'
    if int(value) != value or (value >= 3600 and value % 60 != 0):
        return f'{value} 秒'
    return duration_label(value)


def _settings(cfg, note=None):
    lines = [note, '', '监测设置'] if note else ['监测设置']
    rows = []
    for code, (key, name, _) in _RULES.items():
        value = _rule_value(code, cfg[key])
        lines.append(f'{name}　{value}')
        rows.append([_button('调整' + name, 'rule:' + code)])
    rows.extend([[_button('目标启停', 'targets:0')], [_button('返回看板', 'home')]])
    return '\n'.join(lines), rows


def _targets(cfg, revision, page):
    targets = cfg['targets']
    page = min(page, max(0, (len(targets) - 1) // _PAGE_SIZE))
    lines = ['目标启停']
    rows = []
    for i in range(page * _PAGE_SIZE, min(len(targets), (page + 1) * _PAGE_SIZE)):
        target = targets[i]
        action = '暂停' if target['enabled'] else '恢复'
        lines.append(f'{i+1}. {target["label"]} · ' + ('已启用' if target['enabled'] else '已暂停'))
        rows.append([_button(f'{action} {i+1}. {target["label"][:24]}',
                             f'ask:target:{i}:{int(not target["enabled"])}:{revision}')])
    if not targets:
        lines.append('尚未配置监测目标。')
    rows.extend(_pagination('targets', page, len(targets)))
    rows.append([_button('返回设置', 'settings')])
    return '\n'.join(lines), rows


def _rules(cfg, revision, code):
    key, name, values = _RULES[code]
    buttons = [_button(_rule_value(code, value), f'ask:{code}:{value}:{revision}') for value in values]
    return (f'{name} · 当前 {_rule_value(code, cfg[key])}\n请选择新值。',
            [buttons[:2], buttons[2:], [_button('返回设置', 'settings')]])


def _change(parts, cfg, base, revision, connection):
    step, code, *args = parts
    if args[-1] != revision:
        return _settings(cfg, '这个按钮已过期，请按最新设置重新选择。')
    target = None
    if code == 'target' and len(args) == 3 and args[0].isdigit() and args[1] in ('0', '1'):
        index = int(args[0])
        if index >= len(cfg['targets']):
            return _settings(cfg, '目标列表已变化，请重新选择。')
        entry = cfg['targets'][index]
        key, value, target = 'enabled', args[1] == '1', entry['target']
        if value == entry['enabled']:
            return _settings(cfg, '目标已经处于所选状态。')
        change = ('恢复监测' if value else '暂停监测') + '「' + entry['label'] + '」'
        cancel = f'targets:{index // _PAGE_SIZE}'
    elif code in _RULES and len(args) == 2 and args[0].isdigit():
        key, name, values = _RULES[code]
        value = int(args[0])
        if value not in values:
            return _settings(cfg, '请选择菜单中的预设值。')
        if cfg[key] == value:
            return _settings(cfg, name + '已经是这个值。')
        change = f'{name}从 {_rule_value(code, cfg[key])} 改为 {_rule_value(code, value)}'
        cancel = 'rule:' + code
    else:
        return _settings(cfg, '这个按钮不可用，请重新选择。')
    if step == 'ask':
        confirm = ':'.join(['apply', code, *args])
        return '确认' + change + '？', [[_button('确认修改', confirm), _button('取消', cancel)]]
    try:
        effective, _ = apply_setting(connection, base, revision, key, value, target=target)
    except StaleMenuSettings:
        effective, _ = effective_settings(connection, base)
        return _settings(effective, '设置已变化，请重新确认。')
    return _settings(effective, '已保存。采集器将在下次调度时应用修改。')


def _view(action, *, cfg, path, connection):
    effective, revision = effective_settings(connection, cfg)
    if action == 'home':
        return _status(effective, path, connection)
    if action.startswith('tl:'):
        return _timeline(effective, path, action)
    if action == 'events':
        return _events(effective, path)
    if action == 'settings':
        return _settings(effective)
    parts = action.split(':')
    if len(parts) == 2:
        route, value = parts
        if route == 'rule' and value in _RULES:
            return _rules(effective, revision, value)
        if value.isdigit() and route == 'targets':
            return _targets(effective, revision, int(value))
        if value.isdigit() and route == 'status':
            return _status(effective, path, connection, int(value))
    if len(parts) >= 4 and parts[0] in ('ask', 'apply'):
        return _change(parts, effective, cfg, revision, connection)
    return _settings(effective, '这个按钮不可用，请重新选择。')


def parse_update(update, cfg, bot_id):
    """Authorize both the human sender and the private chat before reading any state."""
    owner = cfg.get('chat_id')
    if type(owner) is not int or owner <= 0 or cfg.get('thread_id') is not None or not isinstance(update, dict):
        return None
    callback = update.get('callback_query')
    if callback is not None and not isinstance(callback, dict):
        return None
    message = (callback if callback is not None else update).get('message')
    if not isinstance(message, dict) or any(message.get(field) is not None for field in (
            'message_thread_id', 'direct_messages_topic', 'business_connection_id')):
        return None
    chat = message.get('chat')
    sender = (callback if callback is not None else message).get('from')
    if (not isinstance(chat, dict) or chat.get('type') != 'private' or type(chat.get('id')) is not int
            or chat['id'] != owner or not isinstance(sender, dict) or type(sender.get('id')) is not int
            or sender['id'] != owner or sender.get('is_bot') is not False):
        return None
    if callback is None:
        text = message.get('text')
        action = _COMMANDS.get(text) if isinstance(text, str) else None
        if action is None:
            return None
        callback_id = None
    else:
        sent_by = message.get('from')
        callback_id = callback.get('id')
        data = callback.get('data')
        if (type(message.get('message_id')) is not int or message['message_id'] <= 0
                or not isinstance(sent_by, dict) or sent_by.get('is_bot') is not True or type(sent_by.get('id')) is not int
                or str(sent_by['id']) != str(bot_id) or not isinstance(callback_id, str) or not callback_id
                or not isinstance(data, str) or len(data) > 64 or not re.fullmatch(r'dpm:[a-z0-9:]+', data)):
            return None
        action = data[4:]
    return callback_id, action


def render_request(request, *, cfg, path, connection):
    callback_id, action = request
    text, keyboard = _view(action, cfg=cfg, path=path, connection=connection)
    return callback_id, text, keyboard


def process_update(update, *, cfg, path, connection, bot_id):
    request = parse_update(update, cfg, bot_id)
    if request is not None:
        return render_request(request, cfg=cfg, path=path, connection=connection)
