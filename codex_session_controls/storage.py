"""Inventory and retention for the plugin's own files. Never follow rollout paths."""
from __future__ import annotations

from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from . import pirten, state
from .archive import ARCHIVE_VERSION, archive_path
from .history import source_uid_column
from .history_access import readonly
from .memory import retirement_cursor, retirement_marker
from .redaction import redact
from .state import _atomic_write, locked_file, session_path

MIB = 1024 * 1024
DAY = 86400
DEFAULTS = {'days': 90, 'keep': 30, 'snapshots': 20, 'versions': 5,
            'max-mib': 1024, 'archive-mib': 256}
USAGE = ('storage status | list | inspect ID | clean [--dry-run] | optimize | '
         'auto on|off | protect ID | unprotect ID | config ' +
         ' '.join(f'{key} N' for key in DEFAULTS))
_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, KeyError, RecursionError)
# save_handoff replaces ':' and '+' with '_'. Also recognize older dash-separated names.
_VERSION = re.compile(r'\d{4}-\d\d-\d\dT\d\d([_-])\d\d\1\d\d(?:\.\d{1,6})?'
                      r'(?:Z|[_-]\d\d\1\d\d)?(?:-\d+)?\.md', re.ASCII)


def _id(sid: str) -> str:
    if not isinstance(sid, str) or redact(sid) != sid:
        raise ValueError('invalid session ID')
    session_path(sid, Path('.'))
    return sid


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('unsafe storage file')
    return info


def _read(path: Path) -> dict:
    _regular(path)
    obj = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(obj, dict):
        raise ValueError('invalid storage metadata')
    return obj


def _policy(root: Path) -> dict:
    path = root / 'storage.json'
    if not path.exists() and not path.is_symlink():
        return dict(DEFAULTS, auto=False, protected=[], last_run=0)
    policy = _read(path)
    if (type(policy.get('auto')) is not bool or not isinstance(policy.get('protected'), list)
            or type(policy.get('last_run')) is not int or policy['last_run'] < 0
            or any(type(policy.get(key)) is not int or not 1 <= policy[key] <= 2**31-1
                   for key in DEFAULTS)):
        raise ValueError('invalid storage policy, maintenance stopped')
    for sid in policy['protected']:
        _id(sid)
    return policy


def _configure(root: Path, policy: dict, args: list[str]) -> None:
    action = args[0]
    if action == 'auto' and args[1:] in (['on'], ['off']):
        policy['auto'] = args[1] == 'on'
    elif action in ('protect', 'unprotect') and len(args) == 2:
        sid = _id(args[1])
        protected = set(policy['protected'])
        if action == 'protect':
            protected.add(sid)
        else:
            protected.discard(sid)
        policy['protected'] = sorted(protected)
    elif action == 'config' and len(args) >= 3 and len(args) % 2 == 1:
        for key, token in zip(args[1::2], args[2::2]):
            if key not in DEFAULTS or not token.isdecimal() or not 1 <= int(token) <= 2**31-1:
                raise ValueError(USAGE)
            policy[key] = int(token)
    else:
        raise ValueError(USAGE)
    _atomic_write(root / 'storage.json', policy)


def _references(root: Path) -> set[str]:
    path = root / 'history' / 'catalog.sqlite3'
    if (root / 'history').is_symlink() or path.is_symlink():
        raise ValueError('unsafe history catalog')
    _check_sidecars(path)
    if not path.exists():
        return set()
    _database(path)
    with readonly(path) as db:
        _check(db)
        # Even an unresolved grant must keep its endpoints until revoked.
        return {_id(sid) for row in db.execute('SELECT reader, source, via FROM grants')
                for sid in row if sid is not None}


@dataclass
class Session:
    sid: str
    files: dict[Path, os.stat_result] = field(default_factory=dict)
    versions: list[Path] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    end: int = 0
    recent: bool = False
    counts: dict = field(default_factory=dict)
    trim: list[int] = field(default_factory=list)
    expire: str = ''
    archive_bytes: int = 0
    free_bytes: int = 0

    @property
    def size(self) -> int:
        return sum(info.st_size for info in self.files.values())

    def summary(self) -> dict:
        return dict(session_id=self.sid, bytes=self.size, archive_bytes=self.archive_bytes,
                    ended_at=self.end or None, recent=self.recent, protected_by=self.reasons)

    def detail(self, root: Path) -> dict:
        return dict(self.summary(), counts=self.counts, free_page_bytes=self.free_bytes,
                    files={str(path.relative_to(root)): info.st_size for path, info in self.files.items()})


def _owner(parts: tuple[str, ...]) -> str | None:
    """Only exact, plugin-owned paths can be candidates. Never use a path from metadata."""
    name = Path(parts[-1])
    parent = parts[:-1]
    if (parent == ('sessions',) and name.suffix in ('.json', '.sqlite3', '.retired')
            or parent == ('history', 'archives') and name.suffix == '.sqlite3'
            or parent == ('pirten',) and name.suffix == '.json'
            or parent == ('diagnostics',) and name.suffix == '.json'
            or parent in (('handoffs',), ('handoffs', 'drafts')) and name.suffix == '.md'):
        return name.stem
    if len(parent) == 3 and parent[:2] == ('handoffs', 'history') and _VERSION.fullmatch(name.name):
        return parent[2]
    return None


def _scan(root: Path) -> tuple[dict[str, Session], int, int]:
    sessions = {}
    total = archive = 0
    if not root.exists():
        return sessions, total, archive

    def fail(error):
        raise error

    for directory, dirs, names in os.walk(root, onerror=fail):
        here = Path(directory)
        dirs[:] = [name for name in dirs if not (here / name).is_symlink()]
        for filename in names:
            path = here / filename
            parts = path.relative_to(root).parts
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
            sid = _owner(parts)
            if sid is not None and parts[:1] == ('pirten',):
                try:
                    review = pirten.read_log(path)
                    sid = _id(review.get('parent_id'))
                except _ERRORS:
                    sid = None
            if sid is None:
                continue
            try:
                _id(sid)
            except ValueError:
                continue
            item = sessions.setdefault(sid, Session(sid))
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                item.reasons.append('unsafe_file')
                continue
            item.files[path] = info
            if parts[:2] == ('handoffs', 'history'):
                item.versions.append(path)
            if parts[:2] == ('history', 'archives'):
                item.archive_bytes = info.st_size
                archive += info.st_size
    return sessions, total, archive


def _check_sidecars(path: Path) -> None:
    if any(os.path.lexists(str(path) + suffix) for suffix in ('-wal', '-journal', '-shm')):
        raise ValueError('busy database')


def _database(path: Path) -> None:
    _regular(path)
    _check_sidecars(path)
    # Even a mode=ro connection can create -wal and -shm for a closed WAL
    # database. Check the SQLite header first, before opening any connection.
    with path.open('rb') as stream:
        header = stream.read(20)
    if header.startswith(b'SQLite format 3\x00') and header[18:20] != b'\x01\x01':
        raise ValueError('unsupported journal mode')


def _directories(root: Path, sid: str) -> None:
    for path in (root, root / 'sessions', root / 'history', root / 'history/archives', root / 'pirten',
                 root / 'handoffs', root / 'handoffs/drafts', root / 'handoffs/history',
                 root / 'handoffs/history' / sid):
        if os.path.lexists(path) and not stat.S_ISDIR(path.lstat().st_mode):
            raise ValueError('unsafe storage directory')


def _describe(item: Session, root: Path, policy: dict) -> None:
    _directories(root, item.sid)
    base = session_path(item.sid, root)
    if base in item.files:
        settings = _read(base)
        schema = settings.get('schema', 1)
        if (settings.get('session_id') != item.sid or type(schema) is not int
                or not 1 <= schema <= state.SCHEMA):
            raise ValueError('session mismatch')
        if settings.get('fidelity_pending'):
            item.reasons.append('pending_recovery')
    path = base.with_suffix('.sqlite3')
    retired = retirement_marker(path)
    if path not in item.files:
        item.reasons.append('retired' if retired else 'no_index')
        return
    _database(path)
    sources = {}
    with readonly(path) as db:
        row = db.execute('SELECT data FROM metadata WHERE id=1').fetchone()
        meta = json.loads(row[0]) if row else {}
        if not isinstance(meta, dict):
            raise ValueError('invalid metadata')
        for path in item.files:
            if path.parent == root / 'pirten':
                review = pirten.read_log(path)
                if review.get('status') in pirten.PENDING_REVIEWS:
                    item.reasons.append('pirten_pending')
        if meta.get('last_event') == 'SessionEnd' and not meta.get('storage_active'):
            stamp = meta.get('last_event_at')
            if not isinstance(stamp, str):
                raise ValueError('missing end time')
            end = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
            if end.tzinfo is None or end.timestamp() > time.time():
                raise ValueError('invalid end time')
            item.end = int(end.timestamp())
        if item.end <= 0:
            item.end = 0
            item.reasons.append('active_or_unknown')
        handoff = meta.get('handoff_state')
        if (handoff not in (None, 'idle', 'delivered') or meta.get('restore')
                or handoff != 'delivered' and ('handoff_pending_tokens' in meta
                                               or 'handoff_request_notified' in meta)):
            item.reasons.append('pending')
        item.free_bytes = db.execute('PRAGMA freelist_count').fetchone()[0] * db.execute(
            'PRAGMA page_size').fetchone()[0]
        item.counts['messages'] = db.execute('SELECT count(*) FROM messages WHERE body IS NOT NULL').fetchone()[0]
        snapshots = db.execute('SELECT id,reason FROM snapshots ORDER BY id DESC').fetchall()
        item.counts['snapshots'] = len(snapshots)
        item.trim = [key for key, reason in snapshots[policy['snapshots']:]
                     if reason in ('replies', 'context', 'handoff_draft', 'resume', 'compact', 'fidelity')
                     and key != meta.get('handoff_snapshot_id')]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='history_sources'").fetchone():
            for generation, owner, uid in db.execute(f"""SELECT generation,session_id,
                    {source_uid_column(db)} FROM history_sources s"""):
                if owner != item.sid or not uid:
                    raise ValueError('index mismatch')
                sources[generation] = uid
            item.counts['events'] = db.execute('SELECT count(*) FROM history_events').fetchone()[0]
        if not sources and base not in item.files:
            raise ValueError('unknown index owner')
    item.versions.sort(key=lambda p: (item.files[p].st_mtime_ns, p.name), reverse=True)
    item.counts['versions'] = len(item.versions)
    archive = archive_path(root, item.sid)
    _check_sidecars(archive)
    if archive in item.files:
        _database(archive)
        with readonly(archive) as db:
            version = db.execute("SELECT value FROM archive_meta WHERE key='version'").fetchone()
            if not version or version[0] != str(ARCHIVE_VERSION) or not sources:
                raise ValueError('unknown archive')
            for generation, owner, uid in db.execute('SELECT generation,session_id,source_uid FROM archive_sources'):
                if owner != item.sid or not uid or sources.get(generation) != uid:
                    raise ValueError('archive mismatch')
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('incomplete archive')
            item.counts['archived'] = db.execute('SELECT count(*) FROM archive_events').fetchone()[0]
            item.free_bytes += db.execute('PRAGMA freelist_count').fetchone()[0] * db.execute(
                'PRAGMA page_size').fetchone()[0]


def _inventory(root: Path, current: str, policy: dict) -> tuple[list[Session], dict]:
    references = _references(root)
    sessions, total, archive = _scan(root)
    for item in sessions.values():
        if item.sid == current:
            item.reasons.append('current')
        if item.sid in policy['protected']:
            item.reasons.append('manual')
        if item.sid in references:
            item.reasons.append('grant')
        try:
            _describe(item, root, policy)
        except _ERRORS:
            item.end = 0
            item.reasons.append('unavailable')
    ended = sorted((i for i in sessions.values() if i.end), key=lambda i: (i.end, i.sid), reverse=True)
    for item in ended[:policy['keep']]:
        item.recent = True
    managed = sum(i.archive_bytes for i in sessions.values()
                  if 'archived' in i.counts and 'unavailable' not in i.reasons)
    status = dict(total_bytes=total, archive_bytes=archive, managed_archive_bytes=managed, sessions=len(sessions),
                  ended=len(ended), protected=sum(bool(i.reasons) for i in sessions.values()),
                  over_budget_bytes=max(0, total - policy['max-mib'] * MIB),
                  over_archive_budget_bytes=max(0, archive - policy['archive-mib'] * MIB))
    return sorted(sessions.values(), key=lambda i: (-i.size, i.sid)), status


def _paths(item: Session, policy: dict) -> list[Path]:
    if item.expire:
        # Settings retain opt-outs and pinned rules. A small marker fences
        # off retired IDs and the recording interval even after a restart.
        return [p for p in item.files if p.suffix in ('.sqlite3', '.md') or p.parent.name == 'pirten']
    return item.versions[policy['versions']:]


def _plan(sessions: list[Session], policy: dict, status: dict, now: int, optimize: bool) -> list[tuple]:
    actions = []
    # A stray or unverifiable archive must never force a valid one out.
    archive_excess = status['managed_archive_bytes'] - policy['archive-mib'] * MIB
    for item in sorted(sessions, key=lambda obj: (obj.end, obj.sid)):
        if item.reasons:
            continue
        if not optimize and not item.recent and now - item.end >= policy['days'] * DAY:
            if 'archived' not in item.counts:
                item.expire = 'age'
            elif archive_excess > 0:
                item.expire = 'archive_budget'
                archive_excess -= item.archive_bytes
        paths = [] if optimize else _paths(item, policy)
        trim = [] if optimize or item.expire else item.trim
        # Both budgets are soft. Never evict a young or protected session
        # just because an unrelated session or shared store is large.
        vacuum = not item.expire and (optimize or bool(trim) or
                 bool(item.free_bytes and (status['over_budget_bytes'] or status['over_archive_budget_bytes'])))
        if not (paths or trim or vacuum):
            continue
        estimate = sum(item.files[p].st_size for p in paths)
        if vacuum:
            estimate += item.free_bytes
        action = dict(session_id=item.sid, expire=item.expire or None, files=len(paths),
                      snapshots=len(trim), vacuum=vacuum, estimated_bytes=estimate)
        actions.append((item, paths, trim, action))
    return actions


def _unchanged(old: os.stat_result, new: os.stat_result) -> None:
    if (not os.path.samestat(old, new) or new.st_nlink != 1 or not stat.S_ISREG(new.st_mode)
            or (old.st_mtime_ns, old.st_ctime_ns, old.st_size) !=
               (new.st_mtime_ns, new.st_ctime_ns, new.st_size)):
        raise ValueError('session changed during maintenance')


def _guard(root: Path, item: Session) -> None:
    """Recheck the inventory under the session lock before changing any file."""
    _directories(root, item.sid)
    for path, old in item.files.items():
        _unchanged(old, path.lstat())
        if path.suffix == '.sqlite3':
            _check_sidecars(path)
    # A newly created archive, config or marker can change eligibility.
    base = session_path(item.sid, root)
    archive = archive_path(root, item.sid)
    _check_sidecars(archive)
    for path in (base, base.with_suffix('.retired'), archive):
        if path not in item.files and os.path.lexists(path):
            raise ValueError('session changed during maintenance')
    for path in (root / 'pirten').glob('*.json'):
        if path in item.files:
            continue
        try:
            review = pirten.read_log(path)
        except _ERRORS:
            continue  # Unverified files are never part of an expiration plan.
        if review.get('parent_id') == item.sid:
            raise ValueError('session changed during maintenance')


def _unlink(root: Path, item: Session, path: Path) -> None:
    # Resolve each directory without following links. Keep the verified parent
    # open across the final identity check and removal, even if renamed.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        parent = os.open(root, flags)
        stack.callback(os.close, parent)
        for name in path.parent.relative_to(root).parts:
            parent = os.open(name, flags, dir_fd=parent)
            stack.callback(os.close, parent)
        _unchanged(item.files[path], os.stat(path.name, dir_fd=parent, follow_symlinks=False))
        os.unlink(path.name, dir_fd=parent)


def _writer(path: Path):
    return sqlite3.connect(path.absolute().as_uri() + '?mode=rw', uri=True, timeout=0, isolation_level=None)


def _check(db: sqlite3.Connection) -> None:
    if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
        raise ValueError('invalid database')


def _highest_id(db: sqlite3.Connection, table: str) -> int:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
        return 0
    highest = db.execute(f'SELECT coalesce(max(id),0) FROM {table}').fetchone()[0]
    if type(highest) is not int or highest < 0:
        raise ValueError('invalid ID boundary')
    return highest


def _retire(root: Path, item: Session, paths: list[Path]) -> None:
    index = session_path(item.sid, root).with_suffix('.sqlite3')
    marker = index.with_suffix('.retired')
    with ExitStack() as stack:
        db = stack.enter_context(closing(_writer(index)))
        db.execute('BEGIN EXCLUSIVE')
        _check(db)
        prior = retirement_marker(index) or {}
        bounds = dict(session_id=item.sid, retired_at=time.time_ns())
        # Remember the existing cursor fingerprint, never the rollout path.
        # This also excludes already indexed lines with fast sender clocks.
        meta = json.loads(db.execute('SELECT data FROM metadata WHERE id=1').fetchone()[0])
        bounds.update(retirement_cursor(meta.get('cursor')) or retirement_cursor(prior))
        tables = ('messages', 'snapshots', 'history_events')
        for name in tables:
            bounds[name] = max(prior.get(name, 0), _highest_id(db, name))
        # AUTOINCREMENT also covers previously forgotten events and prior retirements.
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
            for name, seq in db.execute('SELECT name, seq FROM sqlite_sequence'):
                if name in tables:
                    if type(seq) is not int or seq < 0:
                        raise ValueError('invalid ID sequence')
                    bounds[name] = max(bounds[name], seq)
        for path in paths:
            if path != index and path.suffix == '.sqlite3':
                archive = stack.enter_context(closing(_writer(path)))
                archive.execute('BEGIN EXCLUSIVE')
                _check(archive)
                # A rebuilt journal may have a lower sequence than displaced
                # archive copies or forgotten rows from a prior generation.
                for name in ('archive_events', 'archive_retained', 'archive_tombstones'):
                    bounds['history_events'] = max(bounds['history_events'], _highest_id(archive, name))
        _guard(root, item)
        _atomic_write(marker, bounds)
        item.files[marker] = _regular(marker)
        _guard(root, item)
        # Keep both exclusive transactions until removal. Leave the index
        # until last so interrupted maintenance can be retried.
        for path in paths:
            if path != index:
                _unlink(root, item, path)
        _unlink(root, item, index)


def _apply(root: Path, item: Session, paths: list[Path], trim: list[int], action: dict) -> None:
    base = session_path(item.sid, root)
    _directories(root, item.sid)
    with ExitStack() as stack:
        stack.enter_context(locked_file(base))
        if (root / 'pirten').exists():
            stack.enter_context(locked_file(root / 'pirten' / 'reviews'))
        _guard(root, item)
        if item.expire:
            _retire(root, item, paths)
            return
        if action['vacuum']:
            for path in item.files:
                if path.suffix != '.sqlite3':
                    continue
                with closing(_writer(path)) as db:
                    _check(db)
                    if trim and path.parent == root / 'sessions':
                        db.execute('BEGIN IMMEDIATE')
                        db.executemany('DELETE FROM snapshots WHERE id=?', ((key,) for key in trim))
                        db.commit()
                    db.execute('VACUUM')
        for path in paths:
            _unlink(root, item, path)


def _require_locking() -> None:
    if (state.fcntl is None or not hasattr(os, 'O_NOFOLLOW') or not hasattr(os, 'O_DIRECTORY')
            or not {os.open, os.stat, os.unlink}.issubset(os.supports_dir_fd)):
        raise ValueError('storage maintenance requires POSIX file locks and directory descriptors')


def _maintain(root: Path, current: str, policy: dict, *, dry: bool, optimize: bool = False) -> dict:
    if not dry:
        _require_locking()
    sessions, status = _inventory(root, current, policy)
    plan = _plan(sessions, policy, status, int(time.time()), optimize)
    actions = []
    failures = 0
    for item, paths, trim, action in plan:
        if not dry:
            try:
                _apply(root, item, paths, trim, action)
                action['result'] = 'done'
            except _ERRORS as exc:
                # A partial run must never be represented as a successful cleanup.
                action.update(result='incomplete', error=type(exc).__name__)
                failures += 1
        actions.append(action)
    result = dict(dry_run=dry, actions=actions, failures=failures,
                  estimated_bytes=sum(a['estimated_bytes'] for a in actions), before=status)
    if not dry:
        _, total, archive = _scan(root)
        result.update(after_bytes=total, reclaimed_bytes=status['total_bytes'] - total,
                      over_budget_bytes=max(0, total - policy['max-mib'] * MIB),
                      over_archive_budget_bytes=max(0, archive - policy['archive-mib'] * MIB))
    return result


def _run(root: Path, current: str, args: list[str]) -> dict:
    if root.is_symlink():
        raise ValueError('unsafe storage root')
    args = args or ['status']
    action = args[0]
    if args in (['status'], ['list'], ['clean', '--dry-run']) or (action == 'inspect' and len(args) == 2):
        policy = _policy(root)
        if action == 'clean':
            return _maintain(root, current, policy, dry=True)
        sessions, status = _inventory(root, current, policy)
        if action == 'list':
            return dict(items=[item.summary() for item in sessions])
        if action == 'inspect':
            sid = _id(args[1])
            for item in sessions:
                if item.sid == sid:
                    return item.detail(root)
            raise ValueError('session not found')
        return dict(status, policy=policy)
    if args == ['auto', 'on']:
        _require_locking()
    with locked_file(root / 'storage.json'):
        policy = _policy(root)
        if args in (['clean'], ['optimize']):
            return _maintain(root, current, policy, dry=False, optimize=action == 'optimize')
        _configure(root, policy, args)
        return dict(policy=policy)


def run(root: Path, current: str, args: list[str]) -> str:
    return json.dumps(_run(root, _id(current), args), ensure_ascii=False)


def automatic(root: Path, current: str) -> None:
    """Best effort, after the ending session has committed and released its lock."""
    path = root / 'storage.json'
    if root.is_symlink() or not path.is_file():
        return
    now = int(time.time())
    policy = _policy(root)
    if not policy['auto'] or now - policy['last_run'] < DAY:
        return
    with locked_file(path):
        policy = _policy(root)
        if not policy['auto'] or now - policy['last_run'] < DAY:
            return
        # Persist the attempt before any removal. A failed policy write
        # must stop cleanup, and an interrupted run must not immediately retry.
        _require_locking()
        policy['last_run'] = now
        policy.pop('last_reclaimed_bytes', None)
        policy.pop('last_failures', None)
        _atomic_write(path, policy)
        report = _maintain(root, current, policy, dry=False)
        policy.update(last_reclaimed_bytes=report['reclaimed_bytes'],
                      last_failures=report['failures'])
        _atomic_write(path, policy)
