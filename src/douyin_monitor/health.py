"""Read-only scheduling health and response validity, not upstream availability.

Only process and collector health determine the exit status. Target confidence
is a separate view of the last persisted successful sample; no history scan,
network access, state mutation, or inference of real-world online/offline times.
"""
from __future__ import annotations

import math
import os
import time
from pathlib import Path

from .config import sampling_gap_limit

_PHASES = ('starting', 'identity', 'presence', 'commit', 'waiting', 'idle', 'stopped')
_FIELDS = ('version', 'phase', 'updated_at', 'deadline_at', 'last_completed_at',
           'next_due_at', 'enabled_targets', 'active_target', 'poll_seconds', 'request_timeout')
_MODES = ('initial', 'unknown', 'recent', 'inactive')


def _number(value):
    # math.isfinite(10**400) itself raises OverflowError. Do not coerce strings,
    # booleans or arbitrary objects from a malformed persisted snapshot.
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _positive(value):
    return _number(value) and value > 0


def _budget(value, multiplier):
    if not _positive(value):
        return None
    result = value * multiplier
    return max(90, result) if _number(result) else None


def _age(now, value):
    return now - value if _positive(now) and _positive(value) and value <= now else None


def observation_issue(active_at, server_at, observed_at, *, now, poll_seconds):
    """Return a bounded reason code, or '' for a usable response.

    Positive finite Unix seconds are accepted (also allowing synthetic clocks).
    A server may lead acquisition/current time by at most 60 seconds. Activity
    may be arbitrarily old: freshness concerns the response, not the activity.
    """
    budget = _budget(poll_seconds, 3)
    if budget is None or not all(_positive(v) for v in (active_at, server_at, observed_at, now)):
        return 'unavailable'
    if observed_at > now or server_at - now > 60 or server_at - observed_at > 60:
        return 'clock_anomaly'
    if active_at - server_at > 60:
        return 'future_active_time'
    if observed_at - server_at > budget or now - observed_at > budget or now - server_at > budget:
        return 'stale_response'
    return ''


def _process(runtime, now):
    if not _positive(now):
        reason = 'invalid_clock'
    elif runtime.get('status') != 'running' or runtime.get('stopped_at') is not None:
        reason = 'not_running'
    elif not _positive(runtime.get('heartbeat_at')):
        reason = 'heartbeat_unavailable'
    elif runtime['heartbeat_at'] > now:
        reason = 'clock_anomaly'
    elif now - runtime['heartbeat_at'] > 90:
        reason = 'heartbeat_stale'
    else:
        reason = ''
    return {'healthy': not reason, 'reason': reason}


def _configured(cfg):
    """None means use the startup target list; False means malformed config."""
    if cfg is None:
        return None
    if not isinstance(cfg, dict) or not isinstance(cfg.get('targets'), list):
        return False
    result = {}
    for target in cfg['targets']:
        if (not isinstance(target, dict) or not isinstance(target.get('target'), str)
                or not target['target'] or type(target.get('enabled')) is not bool
                or target['target'] in result):
            return False
        result[target['target']] = target['enabled']
    return result


def _collector(runtime, configured, now):
    raw = runtime.get('collector')
    data = raw if isinstance(raw, dict) else {}
    phase = data.get('phase')
    out = {'healthy': False, 'status': 'unavailable', 'reason': 'collector_unavailable',
           'phase': phase if isinstance(phase, str) and phase in _PHASES else None,
           'deadline_at': data.get('deadline_at') if _positive(data.get('deadline_at')) else None,
           'last_completed_at': data.get('last_completed_at')
           if _positive(data.get('last_completed_at')) else None}

    def fail(reason='invalid_collector', status='unavailable'):
        return dict(out, reason=reason, status=status)

    if not data or any(field not in data for field in _FIELDS):
        return out
    if configured is False:
        return fail('invalid_config')
    started, updated = runtime.get('started_at'), data['updated_at']
    completed, deadline, due = (data[key] for key in ('last_completed_at', 'deadline_at', 'next_due_at'))
    enabled, active = data['enabled_targets'], data['active_target']
    budget = _budget(data['request_timeout'], 4)
    if (type(data['version']) is not int or data['version'] != 1 or out['phase'] is None
            or budget is None or _budget(data['poll_seconds'], 3) is None
            or not all(_positive(v) for v in (now, started, updated))
            or not isinstance(enabled, list)
            or not all(isinstance(v, str) and v for v in enabled)
            or len(set(enabled)) != len(enabled)
            or (active is not None and (not isinstance(active, str) or active not in enabled))
            or any(v is not None and not _positive(v) for v in (completed, deadline, due))):
        return fail()
    if started > now or updated > now or updated < started:
        return fail('clock_anomaly')
    if completed is not None and (completed < started or completed > now or completed > updated):
        return fail('clock_anomaly')
    if phase == 'waiting':
        # The actual account/target backoff can be arbitrarily long. Its deadline
        # must nevertheless match the explicitly recorded next scheduled wakeup.
        if (due is None or deadline is None or due < updated - 1
                or abs((deadline - due) - budget) > 1):
            return fail()
    elif phase in ('idle', 'stopped'):
        if deadline is not None or due is not None or active is not None:
            return fail()
    elif deadline is None or not 0 < deadline - updated <= budget + 1:
        return fail()
    if phase == 'stopped':
        return fail('collector_stopped', 'stopped')
    monitored = set(enabled) if configured is None else {key for key, on in configured.items() if on}
    # Config is authoritative for paused/deleted targets. Their historical work
    # cannot supply a failing SLA for the currently monitored set.
    if not monitored:
        return dict(out, healthy=True, status='idle', reason='')
    if not monitored <= set(enabled):
        return fail('configured_targets_mismatch')
    if phase == 'idle':
        return fail('enabled_targets_idle')
    if deadline < now:
        return fail('deadline_exceeded', 'stalled')
    return dict(out, healthy=True, status=phase, reason='')


def _target(state, *, monitored, process, collector, runtime, now, poll_seconds, gap_limit, baseline_after=None):
    state = state if isinstance(state, dict) else {}
    mode = state.get('mode')
    mode = mode if isinstance(mode, str) and mode in _MODES else 'unknown'
    observed, server, active = (state.get(key) for key in ('last_success_at', 'server_at', 'active_at'))
    issue = observation_issue(active, server, observed, now=now, poll_seconds=poll_seconds)
    out = {'recorded_mode': mode, 'effective_mode': 'unknown', 'reason': '',
           'response_freshness': {'': 'fresh', 'stale_response': 'stale',
                                  'clock_anomaly': 'clock_anomaly'}.get(issue, 'unavailable'),
           'last_sample_age_seconds': _age(now, observed),
           'response_age_seconds': _age(now, server)}
    awaiting_turn = (issue == 'stale_response' and gap_limit is not None
                     and _budget(poll_seconds, 3) < out['last_sample_age_seconds'] <= gap_limit
                     and not observation_issue(active, server, observed, now=observed, poll_seconds=poll_seconds))
    if monitored != 'enabled':
        reason = monitored
    elif issue and not awaiting_turn:
        reason = issue
    elif not process['healthy']:
        reason = 'process_unhealthy'
    elif not collector['healthy']:
        reason = 'collector_unhealthy'
    elif mode not in ('recent', 'inactive'):
        reason = mode
    elif (collector['last_completed_at'] is None or observed < runtime['started_at']
          or (_positive(baseline_after) and observed < baseline_after)
          or observed > collector['last_completed_at']):
        reason = 'awaiting_current_sample'
    elif awaiting_turn:
        reason = 'awaiting_scheduled_sample'
    else:
        reason = ''
        out['effective_mode'] = mode
    out['reason'] = reason
    return out


def health_report(snapshot, cfg=None, *, now=None):
    """Pure evaluation of one status snapshot; never trusts a heartbeat alone.

    ``healthy`` = process healthy AND collector scheduling healthy. Targets may
    all be unknown during legitimate login/rate-limit/network backoff. With cfg,
    only currently enabled targets contribute scheduling SLAs; historical rows
    remain visible as paused/not_monitored. Ages describe last successful sample
    and its server response, not the most recent failed request.
    """
    now = time.time() if now is None else now
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    runtime = snapshot.get('runtime')
    runtime = runtime if isinstance(runtime, dict) else {}
    configured = _configured(cfg)
    process = _process(runtime, now)
    collector = _collector(runtime, configured, now)
    raw = runtime.get('collector')
    raw = raw if isinstance(raw, dict) else {}
    enabled = raw.get('enabled_targets')
    enabled = {value for value in enabled if isinstance(value, str) and value} if isinstance(enabled, list) else set()
    states = snapshot.get('targets')
    states = states if isinstance(states, dict) else {}
    targets = {key for key in states if isinstance(key, str)} | enabled
    if isinstance(configured, dict):
        targets |= configured.keys()
    poll = cfg.get('poll_seconds', raw.get('poll_seconds')) if isinstance(cfg, dict) else raw.get('poll_seconds')
    gap_limit = sampling_gap_limit(poll, len(enabled)) if _budget(poll, 3) is not None else None
    records = {}
    baselines = runtime.get('baseline_after')
    baselines = baselines if isinstance(baselines, dict) else {}
    for key in sorted(targets):
        if isinstance(configured, dict):
            monitored = 'enabled' if configured.get(key) else 'paused' if key in configured else 'not_monitored'
        else:
            monitored = 'enabled' if key in enabled else 'not_monitored'
        records[key] = _target(states.get(key), monitored=monitored, process=process,
                               collector=collector, runtime=runtime, now=now, poll_seconds=poll,
                               gap_limit=gap_limit, baseline_after=baselines.get(key))
    return {'healthy': process['healthy'] and collector['healthy'],
            'process': process, 'collector': collector, 'targets': records}


def healthy(snapshot: dict, *, now: float | None = None) -> bool:
    return health_report(snapshot, now=now)['healthy']


def main() -> int:
    try:
        from .paths import installation_root
        from .storage import health_snapshot
        state_dir = Path(os.environ.get("DPM_STATE_DIR", str(installation_root() / "data")))
        result = healthy(health_snapshot(state_dir / "monitor.sqlite3"))
    except Exception:  # noqa: BLE001 -- health probes fail closed without exposing errors
        # Never echo exception text from paths, SQLite or network-adjacent objects.
        result = False
    print("healthy" if result else "unhealthy")
    return 0 if result else 1


if __name__ == "__main__":
    raise SystemExit(main())
