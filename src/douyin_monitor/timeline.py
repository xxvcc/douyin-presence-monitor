"""Private chat timelines derived from retained, timestamped sampling records."""
from contextlib import contextmanager
import datetime as dt
import json
import math
import time

from .config import DEFAULTS, sampling_gap_limit
from .domain import numeric
from .messages import TZ
from .storage import _meta, _readonly


_DAY = 86400
# SQLite may contain malformed envelope times. Keep calendar lookups in the
# range in which Unix timestamps can be converted to Gregorian dates.
_EARLIEST = dt.datetime.min.replace(tzinfo=dt.timezone.utc).timestamp()


def _midnight(day):
    if type(day) is not dt.date:
        raise ValueError('expected a calendar date')
    return dt.datetime.combine(day, dt.time.min, TZ).timestamp()


@contextmanager
def _target_history(path, target):
    """Scope both range scans and indexed single-date seeks to one read snapshot."""
    db = _readonly(path)
    try:
        scope, params = 'target=? AND ', (target,)
        available = db is not None
        if available and db.execute('PRAGMA user_version').fetchone()[0] != 2:
            available = json.loads(_meta(db, 'binding', '{}')).get('target') == target
            scope, params = '', ()

        def scan(start, end, *, day_only=False, ascending=False):
            if not available or start >= end:
                return ()
            order = 'ASC' if ascending else 'DESC'
            columns = 'observed_at' if day_only else 'observed_at, payload'
            limit = ' LIMIT 1' if day_only else ''
            return db.execute(f'SELECT {columns} FROM observations WHERE {scope}'
                              f'observed_at >= ? AND observed_at < ? '
                              f'ORDER BY observed_at {order}, id {order}{limit}',
                              (*params, start, end))

        yield scan
    finally:
        if db is not None:
            db.close()


def timeline_days(path, target, *, before=None, after=None, today=None, limit=7):
    """Seek to distinct sampled days before Beijing's today in either direction."""
    if before is not None and after is not None:
        raise ValueError('choose one date cursor')
    if type(limit) is not int or not 1 <= limit <= 31:
        raise ValueError('invalid date page size')
    end = _midnight(dt.datetime.now(TZ).date() if today is None else today)
    lower = _EARLIEST if after is None else _midnight(after) + _DAY
    upper = end if before is None else min(end, _midnight(before))
    days = []
    with _target_history(path, target) as scan:
        for _ in range(limit):
            row = next(iter(scan(lower, upper, day_only=True, ascending=after is not None)), None)
            if row is None:
                break
            # Floor before converting so a sub-microsecond timestamp immediately
            # before midnight cannot round into the next date and repeat the seek.
            day = dt.datetime.fromtimestamp(math.floor(row[0]), TZ).date()
            days.append(day)
            if after is None:
                upper = _midnight(day)
            else:
                lower = _midnight(day) + _DAY
        if after is not None:
            days.reverse()
        older = bool(days) and next(iter(scan(_EARLIEST, _midnight(days[-1]), day_only=True)), None) is not None
        newer = bool(days) and next(iter(scan(_midnight(days[0]) + _DAY, end, day_only=True)), None) is not None
    return {'days': days, 'has_older': older, 'has_newer': newer}


def _classification(raw):
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        payload = {}
    mode = payload.get('mode')
    default = DEFAULTS['poll_seconds']
    if mode not in ('recent', 'inactive') or payload.get('reason'):
        # Backoff for a failed request need not represent the sampling cadence.
        return 'unknown', sampling_gap_limit(default, 1)
    delay = numeric(payload.get('next_delay'))
    if delay is None or not 0 < delay <= _DAY:
        delay = default
    return mode, sampling_gap_limit(delay, 1)


def _segment(mode, start, end, count=0):
    return {'mode': mode, 'start_at': start, 'end_at': end, 'count': count}


def _segments(rows, start, end):
    """Emit newest first. Every classified span starts and ends at actual samples."""
    current = None
    for observed, raw in rows:
        mode, budget = _classification(raw)
        if current is None:
            if observed < end:
                yield _segment('gap', observed, end)
        else:
            later = current['start_at']
            interrupted = later - observed > budget
            if not interrupted and current['mode'] == mode:
                current['start_at'] = observed
                current['count'] += 1
                continue
            yield current
            if interrupted:
                yield _segment('gap', observed, later)
        current = _segment(mode, observed, observed, 1)
    if current is not None:
        yield current
        end = current['start_at']
    if start < end:
        yield _segment('gap', start, end)


def daily_timeline(path, target, day, *, page=0, page_size=8, now=None):
    """Return one page of one Beijing day. A currently unfinished day ends at now."""
    if type(page) is not int or page < 0 or type(page_size) is not int or not 1 <= page_size <= 64:
        raise ValueError('invalid timeline page')
    now = time.time() if now is None else numeric(now)
    start = _midnight(day)
    if now is None or start > now:
        raise ValueError('invalid timeline day or clock')
    end = min(start + _DAY, now)
    # Past days are strictly half-open. A sample at the current instant belongs
    # to today even on systems where the wall clock has low resolution.
    upper = min(start + _DAY, math.nextafter(now, math.inf))
    count = segments = 0
    selected = last_page = []
    with _target_history(path, target) as scan:
        for segment in _segments(scan(start, upper), start, end):
            if segments % page_size == 0:
                last_page = []
                if segments // page_size == page:
                    selected = last_page
            last_page.append(segment)
            segments += 1
            count += segment['count']
    pages = max(1, (segments + page_size - 1) // page_size)
    return {'segments': selected if page < pages else last_page, 'sample_count': count,
            'page': min(page, pages - 1), 'pages': pages}
