"""Read-only diagnostics derived from retained observations, never presence rules.

A fresh response is not an online user. An initial or post-gap observation is not
an observed advance. Durations refer to when the collector observed an increase,
not the target's real-world foreground, login or logout time.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import time

from .domain import REASONS
from .config import sampling_gap_limit


_NOTES = ('只读历史诊断：不联网、不读取凭据、不改变通知。',
          '未推进不代表下线；响应新鲜不代表目标在线。',
          '首次样本与中断后的首条样本不计作推进；历史截断时可能无法找到上次推进。')


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _age(now, value):
    if not _number(value) or value > now:
        return None
    return now - value


def _sample_problem(row, now, budget):
    reason = row.get('reason')
    if reason:
        return reason if isinstance(reason, str) and reason in REASONS else 'invalid_sample'
    if row.get('mode') not in ('recent', 'inactive'):
        return 'invalid_sample'
    observed, server, active = (row.get(key) for key in ('observed_at', 'server_at', 'returned_active_at'))
    if not all(_number(v) and v >= 946684800 for v in (observed, server, active)):
        return 'invalid_sample'
    # Request duration may put server AFTER observed, but not after this read.
    # Do not hide local clock rollback by clamping negative ages to zero.
    if abs(server - observed) > 300 or observed > now or server > now:
        return 'clock_anomaly'
    if active > server + 60:
        return 'future_active_time'
    # Evaluate historical staleness at acquisition time, not at today's now.
    if observed - server > budget:
        return 'stale_response'
    return ''


def analyze_observations(samples, *, now, poll_seconds, history_truncated=False, enabled_count=1):
    """Consume samples in INSERTION order, preserving clock rollback evidence."""
    if not _number(now) or now < 946684800 or not _number(poll_seconds) or poll_seconds <= 0:
        raise ValueError('invalid diagnostics clock or polling interval')
    # Same gap budget as runtime confidence, not a platform heartbeat constant.
    budget = max(90, poll_seconds * 3)
    gap_limit = sampling_gap_limit(poll_seconds, enabled_count)
    out = {
        'samples_examined': 0, 'history_truncated': bool(history_truncated),
        'history_start_at': None, 'latest_sample_at': None, 'latest_sample_age_seconds': None,
        'progress': 'no_data', 'advanced_since_previous': None, 'advance_seconds': None,
        'unchanged_comparisons': 0, 'latest_reason': '',
        'last_advance_observed_at': None, 'seconds_since_last_advance': None,
        'continuous_since_last_advance': None,
        'response_freshness': 'unavailable', 'response_age_seconds': None,
        'last_valid_response_at': None, 'last_valid_response_age_seconds': None,
        'server_clock_offset_seconds': None, 'freshness_limit_seconds': budget,
        'comparison_gap_limit_seconds': gap_limit,
    }
    previous = last_valid = None
    for index, raw in enumerate(samples):
        row = raw if isinstance(raw, dict) else {}
        observed = row.get('observed_at')
        out['samples_examined'] += 1
        if index == 0:
            out['history_start_at'] = observed if _number(observed) else None
        out.update(latest_sample_at=observed if _number(observed) else None,
                   latest_sample_age_seconds=_age(now, observed),
                   advanced_since_previous=None, advance_seconds=None,
                   response_freshness='unavailable', response_age_seconds=None,
                   server_clock_offset_seconds=None)
        problem = _sample_problem(row, now, budget)
        if not problem and previous is not None:
            if observed <= previous['observed_at'] or row['server_at'] < previous['server_at']:
                problem = 'response_out_of_order'
            elif row['returned_active_at'] < previous['returned_active_at']:
                problem = 'timestamp_regression'
        if problem:
            progress = {'response_out_of_order': 'out_of_order',
                        'timestamp_regression': 'regressed'}.get(problem, 'unavailable')
            out.update(progress=progress, latest_reason=problem, unchanged_comparisons=0)
            if problem == 'clock_anomaly':
                out['response_freshness'] = 'clock_anomaly'
            elif problem == 'stale_response':
                out['response_freshness'] = 'stale'
                out['response_age_seconds'] = _age(now, row['server_at'])
            if out['last_advance_observed_at'] is not None:
                out['continuous_since_last_advance'] = False
            previous = None
            continue
        out['latest_reason'] = ''
        if previous is None or observed - previous['observed_at'] > gap_limit:
            out.update(progress='baseline' if index == 0 else 'gap', unchanged_comparisons=0)
            if out['last_advance_observed_at'] is not None:
                out['continuous_since_last_advance'] = False
        else:
            delta = row['returned_active_at'] - previous['returned_active_at']
            if delta > 0:
                out.update(progress='advanced', advanced_since_previous=True, advance_seconds=delta,
                           unchanged_comparisons=0, last_advance_observed_at=observed,
                           continuous_since_last_advance=True)
            else:
                out.update(progress='unchanged', advanced_since_previous=False, advance_seconds=0,
                           unchanged_comparisons=out['unchanged_comparisons'] + 1)
        previous = last_valid = row
        age = _age(now, row['server_at'])
        sample_age = _age(now, observed)
        out.update(response_age_seconds=age,
                   server_clock_offset_seconds=row['server_at'] - observed,
                   response_freshness='fresh' if age is not None and sample_age is not None
                   and age <= budget and sample_age <= budget else 'stale')
    if last_valid is not None:
        out['last_valid_response_at'] = last_valid['server_at']
        out['last_valid_response_age_seconds'] = _age(now, last_valid['server_at'])
    out['seconds_since_last_advance'] = _age(now, out['last_advance_observed_at'])
    if out['last_advance_observed_at'] is not None and out['response_freshness'] != 'fresh':
        out['continuous_since_last_advance'] = False
    return out


def diagnostic_snapshot(path, cfg, *, target=None, limit=10000, now=None):
    """Read one consistent SQLite snapshot without locks, writes or migrations."""
    from .storage import _readonly
    if type(limit) is not int or not 1 <= limit <= 10000:
        raise ValueError('invalid history limit')
    targets = [t for t in cfg['targets'] if target is None or t['target'] == target]
    enabled_count = sum(t['enabled'] for t in cfg['targets'])
    if target is not None and not targets:
        raise ValueError('target not configured')
    db = _readonly(path)
    try:
        # _readonly establishes the read snapshot before taking the report clock.
        now = time.time() if now is None else now
        version = db.execute('PRAGMA user_version').fetchone()[0] if db else None
        if db is not None and version != 2:
            raise ValueError('diagnostics require schema 2; no automatic migration')
        result = {'generated_at': now, 'initialized': db is not None, 'schema_version': version,
                  'read_only': True, 'network_checked': False, 'history_limit_per_target': limit,
                  'notes': list(_NOTES), 'targets': []}
        for configured in targets:
            rows = list(db.execute('SELECT observed_at,payload FROM observations WHERE target=? '
                                  'ORDER BY id DESC LIMIT ?', (configured['target'], limit + 1))) if db else []
            truncated = len(rows) > limit
            samples = []
            for record in reversed(rows[:limit]):
                try:
                    payload = json.loads(record['payload'])
                except (TypeError, ValueError):
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                # The indexed envelope time is authoritative; do not reorder by payload time.
                samples.append({**payload, 'observed_at': record['observed_at']})
            result['targets'].append({
                'target': configured['target'], 'label': configured['label'], 'enabled': configured['enabled'],
                **analyze_observations(samples, now=now, poll_seconds=cfg['poll_seconds'],
                                       history_truncated=truncated, enabled_count=enabled_count),
            })
        return result
    finally:
        if db is not None:
            db.close()


def _duration(seconds):
    if seconds is None:
        return '未知'
    seconds = int(seconds)
    if seconds < 60:
        return f'{seconds} 秒'
    minutes, second = divmod(seconds, 60)
    if minutes < 60:
        return f'{minutes} 分 {second} 秒'
    hours, minute = divmod(minutes, 60)
    return f'{hours} 小时 {minute} 分 {second} 秒'


def _timestamp(value):
    if value is None:
        return '未知'
    try:
        return dt.datetime.fromtimestamp(value).astimezone().isoformat(timespec='seconds')
    except (ValueError, OSError, OverflowError):
        return '时间异常'


def render_diagnostics(result):
    """Human text only; the JSON schema remains available with global --json."""
    progress_labels = {'no_data': '无历史样本', 'baseline': '只有基线，无法比较',
                       'gap': '中断后重新建立基线，无法比较', 'advanced': '最近一次可比较采样已推进',
                       'unchanged': '最近一次可比较采样未推进', 'unavailable': '最近采样不可用',
                       'regressed': '活跃时间倒退，不能采用', 'out_of_order': '采样或响应时间倒退，不能采用'}
    fresh_labels = {'fresh': '新鲜', 'stale': '已过期', 'unavailable': '不可用', 'clock_anomaly': '时间异常，无法判断'}
    lines = ['历史诊断（只读，不联网）', '生成时间：' + _timestamp(result['generated_at'])]
    for row in result['targets']:
        lines += ['', f"目标：{row['label']}（{'启用' if row['enabled'] else '已暂停'}）",
                  '活跃时间推进：' + progress_labels[row['progress']]]
        if row['advance_seconds'] is not None and row['advance_seconds'] > 0:
            lines.append('  时间戳前进幅度：' + _duration(row['advance_seconds']))
        if row['seconds_since_last_advance'] is None:
            lines.append('距上次观测推进：未知（当前历史窗口内未找到可确认的推进）')
        else:
            lines += ['距上次观测推进：' + _duration(row['seconds_since_last_advance']),
                      '  观测记录时间：' + _timestamp(row['last_advance_observed_at'])]
            if row['continuous_since_last_advance'] is False:
                lines.append('  期间存在中断、异常或过期；不能解释为持续未更新。')
        lines.append('响应新鲜度：' + fresh_labels[row['response_freshness']] +
                     f"（诊断窗口 {_duration(row['freshness_limit_seconds'])}）")
        lines.append('  最近采样记录距今：' + _duration(row['latest_sample_age_seconds']))
        lines.append('  最近有效服务器响应距今：' + _duration(row['last_valid_response_age_seconds']))
        if row['latest_reason']:
            lines.append('  原因：' + row['latest_reason'])
        lines.append(f"历史范围：{row['samples_examined']} 条" + ('（已截断）' if row['history_truncated'] else ''))
    lines += ['', *_NOTES]
    return '\n'.join(lines)
