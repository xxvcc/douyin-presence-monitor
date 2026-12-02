"""Private, bounded JSON logs. No root logger changes or third-party dependencies.

One handler owns all three streams so failures are rate limited once, not once
per destination. Files are reopened on each write: rotation never leaves stale
file descriptors in the collector or sender threads. Only our exact namespace
is ever considered for retention. Logging must not stop presence collection.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import errno
import fcntl
import heapq
import json
import logging
import math
import os
from pathlib import Path
import re
import stat
import sys
import threading
import time
import uuid
from typing import Any

REDACTED = '[REDACTED]'
_STREAMS = ('app', 'error', 'audit')
_OWN_FILE = re.compile(r'^(app|error|audit)\.log(?:\.\d{8}T\d{12}Z\.[0-9a-f]{16})?$')
_SECRET_KEY = re.compile(r'^(?:authorization|proxy_authorization|cookie|set_cookie|sessionid|sessionid_ss|session_id|douyin_session|telegram_token|bot_token|access_token|refresh_token|token|password|passwd|secret|api_key|credentials)$', re.I)
_PATTERNS = (
    # Whole headers may hold several credentials; hiding the complete value is deliberate.
    (re.compile(r'''(?i)\b((?:proxy[-_ ]?)?authorization|set-cookie|cookie)["']?\s*[=:]\s*[^\r\n]+'''), r'\1: ' + REDACTED),
    (re.compile(r'(?i)(https?://)[^\s/@]+@'), r'\1' + REDACTED + '@'),
    (re.compile(r'(?i)(https?://[^\s/]+/(?:file/)?bot)[^/\s\"\'<>]+'), r'\1' + REDACTED),
    (re.compile(r'(?<![\w])\d{5,}:[A-Za-z0-9_-]{20,}'), REDACTED),
    (re.compile(r'''(?ix)(["']?\b(?:sessionid(?:_ss)?|session_id|douyin_session|telegram_token|bot_token|access_token|refresh_token|password|passwd|secret|api_key|token)\b["']?\s*[:=]\s*)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s;,}\]]+)'''), r'\1' + REDACTED),
    (re.compile(r'(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+'), r'\1 ' + REDACTED),
)
_SETUP_LOCK = threading.RLock()

from .paths import managed_path


def _text(value):
    try:
        return str(value)
    except Exception:
        return '<unprintable>'


def redact(value, secrets=()) -> Any:
    """Return JSON-safe data; scrub keys, strings, tracebacks, cycles and objects.

    Exact values are replaced longest-first, including occurrences within larger
    strings. Register runtime credential values even when they are not in a
    recognizable cookie/URL. This function never mutates the input.
    """
    if isinstance(secrets, str):
        secrets = (secrets,)
    exact = sorted({s for s in secrets if isinstance(s, str) and s}, key=len, reverse=True)
    seen = set()

    def text(s):
        for secret in exact:
            s = s.replace(secret, REDACTED)
        for pattern, replacement in _PATTERNS:
            s = pattern.sub(replacement, s)
        return s

    def walk(obj, depth=0):
        if isinstance(obj, str):
            return text(obj)
        if obj is None or isinstance(obj, (bool, int)):
            return obj
        if isinstance(obj, float):
            return obj if math.isfinite(obj) else text(str(obj))
        if isinstance(obj, bytes):
            return text(obj.decode('utf-8', errors='replace'))
        if depth > 30:
            return '<max-depth>'
        if isinstance(obj, (dict, list, tuple, set, frozenset)):
            if id(obj) in seen:
                return '<cycle>'
            seen.add(id(obj))
            try:
                if isinstance(obj, dict):
                    return {text(_text(k)): REDACTED if _SECRET_KEY.fullmatch(_text(k).replace('-', '_')) else walk(v, depth + 1)
                            for k, v in obj.items()}
                return [walk(v, depth + 1) for v in obj]
            finally:
                seen.remove(id(obj))
        return text(_text(obj))

    return walk(value)


@contextmanager
def _private_directory_fd(path):
    """Walk without following *any* untrusted component, then pin the directory.

    Only managed_path's explicit trusted aliases are expanded. All creation,
    permission changes and writer operations use descriptors, so a parent rename
    or symlink substitution cannot redirect them to an external directory.
    """
    path = managed_path(path)
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError('log directory components must be real directories') from None
                raise
            os.close(fd)
            fd = child
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            raise ValueError('log directory must be private (0700)')
        yield fd
    finally:
        os.close(fd)


def _private_dir(path):
    path = managed_path(path)
    with _private_directory_fd(path):
        return path


def _owned_private(fd, directory_fd):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError('log path is not a private regular file')
    owner = os.fstat(directory_fd)
    if (info.st_uid, info.st_gid) != (owner.st_uid, owner.st_gid):
        os.fchown(fd, owner.st_uid, owner.st_gid)
    os.fchmod(fd, 0o600)
    return info


@contextmanager
def _writer_lock(directory_fd):
    """Stable independent flock: never rotate, prune or unlink .writer.lock.

    Publish a pre-owned inode, already locked, rather than exposing a transient
    root:root 0600 lock to the daemon. Readers wait for staging-link cleanup
    before checking the link count. No permissions are widened for sharing.
    """
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open('.writer.lock', flags, dir_fd=directory_fd)
    except FileNotFoundError:
        stage = '.writer-stage-' + uuid.uuid4().hex
        staging_fd = os.open(stage, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
        try:
            _owned_private(staging_fd, directory_fd)
            fcntl.flock(staging_fd, fcntl.LOCK_EX)
            try:
                os.link(stage, '.writer.lock', src_dir_fd=directory_fd,
                        dst_dir_fd=directory_fd, follow_symlinks=False)
            except FileExistsError:
                pass
        finally:
            try:
                os.unlink(stage, dir_fd=directory_fd)
            finally:
                os.close(staging_fd)
        fd = os.open('.writer.lock', flags, dir_fd=directory_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError('writer lock is not a regular file')
        fcntl.flock(fd, fcntl.LOCK_EX)
        info = os.fstat(fd)
        if info.st_nlink == 2:
            # A writer may have died after publishing the lock but before
            # removing its staging name. Only this exact inode/name is ours.
            for name in os.listdir(directory_fd):
                if re.fullmatch(r'\.writer-stage-[0-9a-f]{32}', name):
                    try:
                        stage = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if os.path.samestat(stage, info):
                        os.unlink(name, dir_fd=directory_fd)
                        break
        _owned_private(fd, directory_fd)
        yield
    finally:
        os.close(fd)


def _append_private(path, data, *, directory_fd=None):
    if directory_fd is None:
        path = Path(path)
        with _private_directory_fd(path.parent) as directory_fd, _writer_lock(directory_fd):
            return _append_private(path.name, data, directory_fd=directory_fd)
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                 0o600, dir_fd=directory_fd)
    try:
        info = _owned_private(fd, directory_fd)
        if info.st_size and os.pread(fd, 1, info.st_size - 1) != b'\n':
            # A disk-full/crash may have left a partial JSON line. Delimit it so
            # a later healthy record remains independently parseable.
            data = b'\n' + data
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError('short log write')
            view = view[written:]
    finally:
        os.close(fd)


def _level(value):
    if isinstance(value, str):
        value = logging.getLevelNamesMapping().get(value.upper())
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError('invalid logging level')
    return value


def _since(value):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        result = float(value)
    elif isinstance(value, str):
        try:
            if value == 'today':
                result = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            else:
                dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
                result = dt.astimezone().timestamp()
        except (ValueError, OverflowError):
            raise ValueError('since must be today or ISO8601') from None
    else:
        raise ValueError('invalid since value')
    if not math.isfinite(result):
        raise ValueError('invalid since value')
    return result


class _JSONHandler(logging.Handler):
    _dpm_handler = True

    def __init__(self, directory, secrets, retention_days, max_bytes, total_bytes):
        super().__init__()
        self.directory = managed_path(directory)
        self.secrets = tuple(secrets) if not isinstance(secrets, str) else (secrets,)
        self.retention_days = retention_days
        self.max_bytes = max_bytes
        self.total_bytes = total_bytes
        self._last_fallback = float('-inf')
        self._suppressed = 0

    def _fallback(self, entry):
        now = time.monotonic()
        if now - self._last_fallback < 60:
            self._suppressed += 1
            return
        self._last_fallback = now
        fallback = {**entry, 'logging_fallback': True, 'suppressed': self._suppressed}
        self._suppressed = 0
        try:
            # No raw OSError, path or exception from the logger itself is disclosed.
            sys.stderr.write(json.dumps(fallback, ensure_ascii=False, allow_nan=False) + '\n')
            sys.stderr.flush()
        except Exception:
            pass  # Closed stderr must not turn a disk failure into a collector failure.

    def _files(self, directory_fd):
        result = []
        for name in os.listdir(directory_fd):
            if _OWN_FILE.fullmatch(name):
                try:
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    result.append((name, info))
        return result

    def _prune(self, now, directory_fd):
        files = self._files(directory_fd)
        cutoff = now - timedelta(days=self.retention_days).total_seconds()
        for name, info in files:
            if info.st_mtime < cutoff:
                os.unlink(name, dir_fd=directory_fd)
        files = sorted(self._files(directory_fd), key=lambda pair: (pair[1].st_mtime_ns, pair[0]))
        total = sum(info.st_size for _, info in files)
        for name, info in files:
            if total <= self.total_bytes:
                break
            os.unlink(name, dir_fd=directory_fd)
            total -= info.st_size

    def _write(self, stream, data, now, directory_fd):
        name = stream + '.log'
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        except FileNotFoundError:
            info = None
        else:
            try:
                # Validate and fix ownership through the inode, never a path
                # chmod that could follow an external symlink during rotation.
                info = _owned_private(fd, directory_fd)
            finally:
                os.close(fd)
        if info is not None:
            old_day = datetime.fromtimestamp(info.st_mtime).astimezone().date()
            new_day = datetime.fromtimestamp(now).astimezone().date()
            if info.st_size and (info.st_size + len(data) + 1 > self.max_bytes or old_day != new_day):
                suffix = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.' + uuid.uuid4().hex[:16]
                os.replace(name, name + '.' + suffix, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        _append_private(name, data, directory_fd=directory_fd)

    def emit(self, record):
        entry: dict[str, Any] = {'timestamp': datetime.fromtimestamp(record.created).astimezone().isoformat(timespec='milliseconds'),
                 'level': record.levelname, 'logger': record.name, 'message': '<unformattable>'}
        try:
            try:
                entry['message'] = record.getMessage()
            except Exception:
                entry['message'] = _text(record.msg)
            fields = getattr(record, 'fields', {})
            entry['fields'] = fields if isinstance(fields, dict) else {'value': fields}
            if record.exc_info:
                entry['exception'] = logging.Formatter().formatException(record.exc_info)
            elif record.exc_text:
                entry['exception'] = record.exc_text
            if record.stack_info:
                entry['stack'] = record.stack_info
            entry = redact(entry, self.secrets)
            data = (json.dumps(entry, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
            if len(data) > min(self.max_bytes, self.total_bytes):
                self._fallback({**entry, 'logging_reason': 'record_exceeds_size_limit'})
                return
            with _private_directory_fd(self.directory) as directory_fd, _writer_lock(directory_fd):
                now = time.time()
                self._prune(now, directory_fd)
                try:
                    self._write('app', data, now, directory_fd)
                    if record.levelno >= logging.WARNING:
                        self._write('error', data, now, directory_fd)
                    if record.name == 'douyin_monitor.audit' or record.name.startswith('douyin_monitor.audit.'):
                        self._write('audit', data, now, directory_fd)
                finally:
                    # Even a short/disk-full write must not bypass the disk cap.
                    self._prune(now, directory_fd)
        except Exception:
            self._fallback(redact(entry, self.secrets))


def setup_logging(log_dir, *, secrets=(), retention_days=14, max_bytes=10485760,
                  total_bytes=104857600, level='INFO'):
    """Configure only the package logger; repeat calls replace our own handler.

    Disk unavailability is handled lazily on emit, with a once/minute stderr
    fallback (captured by journald under systemd). Foreign handlers are retained.
    A record larger than max_bytes goes to the same rate-limited fallback rather
    than breaking the disk cap. Archive retention uses filesystem mtime.
    """
    for name, value in (('retention_days', retention_days), ('max_bytes', max_bytes), ('total_bytes', total_bytes)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(name + ' must be a positive integer')
    level = _level(level)
    try:
        _private_dir(log_dir)
    except OSError:
        pass  # Emit reports disk failures through the rate-limited fallback.
    with _SETUP_LOCK:
        logger = logging.getLogger('douyin_monitor')
        for handler in list(logger.handlers):
            if getattr(handler, '_dpm_handler', False):
                logger.removeHandler(handler)
                handler.close()
        logger.addHandler(_JSONHandler(log_dir, secrets, retention_days, max_bytes, total_bytes))
        logger.setLevel(level)
        logger.propagate = False
        return logger


def prune_logs(now):
    """Enforce retention during idle maintenance, even with no new log records."""
    for handler in logging.getLogger('douyin_monitor').handlers:
        if isinstance(handler, _JSONHandler):
            handler.acquire()
            try:
                with _private_directory_fd(handler.directory) as fd, _writer_lock(fd):
                    handler._prune(now, fd)
            except (OSError, ValueError):
                handler._fallback({'level': 'WARNING', 'message': 'log_retention_failed'})
            finally:
                handler.release()


def _matching_line(line, minimum, target, cutoff):
    try:
        item = json.loads(line)
        if not isinstance(item, dict) or 'timestamp' not in item:
            return None
        if minimum is not None and _level(item.get('level', 'NOTSET')) < minimum:
            return None
        fields = item.get('fields', {})
        if target is not None and (not isinstance(fields, dict) or fields.get('target') != target):
            return None
        stamp = _since(item['timestamp'])
        if stamp is not None and (cutoff is None or stamp >= cutoff):
            return stamp, item
    except (ValueError, TypeError, OverflowError, RecursionError):
        pass
    return None


class _LogReader:
    """Track sealed archives by name and pin the live inode across rotations."""

    def __init__(self, log_dir, stream, level, target, since, limit):
        if stream not in _STREAMS:
            raise ValueError('stream must be app, error or audit')
        if type(limit) is not int or not 1 <= limit <= 10000:
            raise ValueError('limit must be between 1 and 10000')
        self.directory = managed_path(log_dir)
        self.name = stream + '.log'
        self.filters = (_level(level) if level is not None else None, target, _since(since))
        self.archives = set()
        self.active = None

    def close(self):
        if self.active is not None:
            self.active.close()
            self.active = None

    def _open(self, path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError as error:
            if error.errno == errno.ELOOP:
                return None
            raise
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            os.close(fd)
            return None
        return os.fdopen(fd, 'rb')

    def _records(self, file):
        # Limit this pass to a snapshot of the file size. An active writer
        # cannot delay the initial tail indefinitely or expose a partial line.
        end = os.fstat(file.fileno()).st_size
        if file.tell() > end:
            file.seek(0)
        while file.tell() < end:
            start = file.tell()
            line = file.readline(end - start)
            if not line.endswith(b'\n'):
                file.seek(start)
                return
            record = _matching_line(line, *self.filters)
            if record is not None:
                yield record

    def records(self):
        if self.directory.is_symlink():
            raise ValueError('log directory must not be a symlink')
        # Open the current file before listing archives. If it rotates during
        # discovery its descriptor remains readable and is recognized below.
        current = self._open(self.directory / self.name)
        old = self.active
        self.active = current
        try:
            if old is not None:
                yield from self._records(old)
                if current is not None and os.path.samestat(os.fstat(old.fileno()), os.fstat(current.fileno())):
                    current.seek(old.tell())
            try:
                names = {p.name for p in self.directory.iterdir()
                         if p.name.startswith(self.name + '.') and _OWN_FILE.fullmatch(p.name)}
            except FileNotFoundError:
                names = set()
            self.archives.intersection_update(names)
            pinned = [os.fstat(f.fileno()) for f in (old, current) if f is not None]
            # Archive names carry the UTC rotation timestamp.
            for name in sorted(names - self.archives):
                archive = self._open(self.directory / name)
                if archive is None:
                    continue
                with archive:
                    info = os.fstat(archive.fileno())
                    if not any(os.path.samestat(info, previous) for previous in pinned):
                        yield from self._records(archive)
                self.archives.add(name)
            if current is not None:
                yield from self._records(current)
        finally:
            if old is not None:
                old.close()


def _initial_records(reader, limit):
    # Sequence is the tie breaker for equal timestamps, including duplicate rows.
    newest = heapq.nlargest(limit, enumerate(reader.records()),
                            key=lambda entry: (entry[1][0], entry[0]))
    return [item for _, (_, item) in reversed(newest)]


def read_logs(log_dir, *, stream='app', level=None, target=None, since=None, limit=100):
    """Read the newest matching records in chronological order, including rotations."""
    reader = _LogReader(log_dir, stream, level, target, since, limit)
    try:
        return _initial_records(reader, limit)
    finally:
        reader.close()


def follow_logs(log_dir, *, stream='app', level=None, target=None, since=None, limit=100):
    """Apply limit to the initial tail, then stream each new matching record."""
    reader = _LogReader(log_dir, stream, level, target, since, limit)
    try:
        yield from _initial_records(reader, limit)
        while True:
            time.sleep(1)
            for _, item in reader.records():
                yield item
    finally:
        reader.close()
