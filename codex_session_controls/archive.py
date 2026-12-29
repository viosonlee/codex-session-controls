"""Optional, redacted copies of indexed history events.

The rollout remains the preferred source.  This store is deliberately separate
from the session index so enabling it is an explicit choice and deleting an
event can leave a durable tombstone behind.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from .history_access import readonly
from .redaction import REDACTION_VERSION, redact
from .state import session_path
from .transcript import _content_text as _rollout_content_text

ARCHIVE_VERSION = 1


def archive_path(root: Path, session_id: str) -> Path:
    # session_path performs the same strict ID validation used by the index.
    session_path(session_id, root)
    return root / 'history' / 'archives' / f'{session_id}.sqlite3'


def _connect(path: Path) -> sqlite3.Connection:
    if path.is_symlink():
        raise OSError('archive path must not be a symlink')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    db = sqlite3.connect(path, timeout=3)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS archive_meta (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS archive_sources (
            generation INTEGER PRIMARY KEY, session_id TEXT NOT NULL,
            source_uid TEXT NOT NULL, file TEXT NOT NULL, path TEXT NOT NULL,
            start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS archive_events (
            id INTEGER PRIMARY KEY, generation INTEGER NOT NULL,
            offset INTEGER NOT NULL, end_offset INTEGER NOT NULL,
            line_sha256 TEXT NOT NULL, field TEXT NOT NULL, integrity TEXT NOT NULL,
            kind TEXT NOT NULL, created TEXT, turn_id TEXT, call_id TEXT,
            tool_name TEXT, text TEXT NOT NULL, redacted INTEGER NOT NULL DEFAULT 0,
            text_sha256 TEXT NOT NULL,
            record_sha256 TEXT NOT NULL,
            FOREIGN KEY(generation) REFERENCES archive_sources(generation)
        );
        CREATE TABLE IF NOT EXISTS archive_tombstones (
            id INTEGER PRIMARY KEY, forgotten_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS archive_kind ON archive_events(kind, id);
    ''')
    db.execute('INSERT OR IGNORE INTO archive_meta VALUES (?,?)',
               ('version', str(ARCHIVE_VERSION)))
    db.execute('INSERT OR IGNORE INTO archive_meta VALUES (?,?)',
               ('redaction_version', str(REDACTION_VERSION)))
    columns = {row[1] for row in db.execute('PRAGMA table_info(archive_events)')}
    if 'redacted' not in columns:
        db.execute('ALTER TABLE archive_events ADD COLUMN redacted INTEGER NOT NULL DEFAULT 0')
    return db


def _canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':')).encode('utf-8')


def _record_hash(value: dict[str, Any]) -> str:
    return sha256(_canonical(value)).hexdigest()


def _content_text(payload: dict[str, Any], field: str) -> str:
    if field in ('message', 'content'):
        if field == 'message':
            value = payload.get('message')
            return value if isinstance(value, str) else ''
        value = payload.get('content')
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return _rollout_content_text(payload, value)
        return ''
    value = payload.get(field)
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ''.join(part.get('text', '') for part in value
                       if isinstance(part, dict)
                       and part.get('type') in ('input_text', 'output_text', 'text')
                       and isinstance(part.get('text'), str))
    if value is None:
        return ''
    return json.dumps(value, ensure_ascii=False)


def _source_stream(row: sqlite3.Row):
    path = Path(row['path'])
    try:
        stream = path.open('rb')
        info = os.fstat(stream.fileno())
        if f'{info.st_dev}:{info.st_ino}' != row['file']:
            stream.close()
            return None
        return stream
    except OSError:
        return None


def _read_event(stream, row: sqlite3.Row) -> tuple[str, bool] | None:
    try:
        stream.seek(row['offset'])
        raw = stream.read(row['end_offset'] - row['offset'])
        if not raw.endswith(b'\n') or sha256(raw).hexdigest() != row['line_sha256']:
            return None
        entry = json.loads(raw)
        payload = entry.get('payload') if isinstance(entry, dict) else None
        if not isinstance(payload, dict):
            return None
        body = _content_text(payload, row['field'])
        safe = redact(body)
        return safe, safe != body
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def _row_value(row: sqlite3.Row, text: str, redacted: bool) -> dict[str, Any]:
    return {
        'id': row['id'], 'generation': row['generation'], 'offset': row['offset'],
        'end_offset': row['end_offset'], 'line_sha256': row['line_sha256'],
        'field': row['field'], 'integrity': row['integrity'], 'kind': row['kind'],
        'created': row['created'], 'turn_id': row['turn_id'], 'call_id': row['call_id'],
        'tool_name': row['tool_name'], 'text': text, 'redacted': int(redacted),
        'text_sha256': sha256(text.encode('utf-8')).hexdigest(),
    }


def archive_sync(memory, root: Path, session_id: str, *, rebuild: bool = False) -> int:
    """Copy newly indexed events whose source lines still verify.

    The caller owns the session journal transaction.  No archive is created
    unless the caller explicitly enabled the archive policy.
    """
    if not memory.meta.get('archive_enabled'):
        return 0
    path = archive_path(root, session_id)
    with closing(_connect(path)) as archive:
        if rebuild:
            archive.execute('DELETE FROM archive_events')
            archive.execute('DELETE FROM archive_sources')
        rows = memory.db.execute('''
            SELECT e.*, s.session_id, s.file, s.path, s.start_offset,
                   s.end_offset AS source_end, s.source_uid
            FROM history_events e JOIN history_sources s ON s.generation=e.generation
            WHERE s.session_id=? ORDER BY e.id
        ''', (session_id,)).fetchall()
        tombstones = {row[0] for row in archive.execute('SELECT id FROM archive_tombstones')}
        existing = set() if rebuild else {
            row[0] for row in archive.execute('SELECT id FROM archive_events')
        }
        rows = [row for row in rows if row['id'] not in tombstones and row['id'] not in existing]
        streams: dict[int, Any] = {}
        copied = 0
        try:
            for row in rows:
                stream = streams.get(row['generation'])
                if stream is None and row['generation'] not in streams:
                    stream = streams[row['generation']] = _source_stream(row)
                    if stream is not None:
                        archive.execute('''INSERT OR REPLACE INTO archive_sources
                            (generation,session_id,source_uid,file,path,start_offset,end_offset)
                            VALUES (?,?,?,?,?,?,?)''',
                            (row['generation'], session_id, row['source_uid'], row['file'],
                             row['path'], row['start_offset'], row['source_end']))
                if stream is None:
                    continue
                event = _read_event(stream, row)
                if event is None:
                    continue
                # The archive never retains the unmasked source. The marker
                # records whether the stored copy was changed by redaction.
                raw_text, redacted = event
                value = _row_value(row, raw_text, redacted)
                value['record_sha256'] = _record_hash(value)
                archive.execute('''INSERT OR REPLACE INTO archive_events
                    (id,generation,offset,end_offset,line_sha256,field,integrity,kind,
                     created,turn_id,call_id,tool_name,text,redacted,text_sha256,record_sha256)
                    VALUES (:id,:generation,:offset,:end_offset,:line_sha256,:field,
                     :integrity,:kind,:created,:turn_id,:call_id,:tool_name,:text,
                     :redacted,:text_sha256,:record_sha256)''', value)
                copied += 1
        finally:
            for stream in streams.values():
                if stream is not None:
                    stream.close()
        archive.commit()
        return copied


def _valid_archive_row(row: sqlite3.Row, source: sqlite3.Row | None = None,
                       session_id: str | None = None) -> bool:
    if source is None:
        return False
    if session_id is not None and source['session_id'] != session_id:
        return False
    if (source['generation'] != row['generation']
            or not source['start_offset'] <= row['offset'] < row['end_offset']
            or row['end_offset'] > source['end_offset']):
        return False
    value = {key: row[key] for key in (
        'id', 'generation', 'offset', 'end_offset', 'line_sha256', 'field',
        'integrity', 'kind', 'created', 'turn_id', 'call_id', 'tool_name', 'text',
        'redacted', 'text_sha256')}
    return (sha256(row['text'].encode('utf-8')).hexdigest() == row['text_sha256']
            and _record_hash(value) == row['record_sha256'])


class ArchiveReader:
    """One read-only snapshot for fallback reads from a single source in one query."""

    def __init__(self, stack: ExitStack, root: Path, session_id: str):
        self.session_id = session_id
        self.db = None
        path = archive_path(root, session_id)
        try:
            if path.is_file() and not path.is_symlink():
                self.db = stack.enter_context(readonly(path))
        except (OSError, sqlite3.Error):
            pass

    def read(self, event_id: int, generation: int | None = None,
             *, indexed: sqlite3.Row | None = None) -> dict[str, Any] | None:
        if self.db is None:
            return None
        try:
            row = self.db.execute('SELECT * FROM archive_events WHERE id=?', (event_id,)).fetchone()
            if not row or (generation is not None and row['generation'] != generation):
                return None
            # Rebuilding a session index can reuse both generation and event numbers.
            if indexed is not None and any(row[k] != indexed[k] for k in (
                    'offset', 'end_offset', 'line_sha256', 'field', 'kind')):
                return None
            source = self.db.execute('SELECT * FROM archive_sources WHERE generation=?',
                                     (row['generation'],)).fetchone()
            if not _valid_archive_row(row, source, self.session_id):
                return None
            return dict(row)
        except (OSError, sqlite3.Error, ValueError, KeyError, IndexError, TypeError, AttributeError):
            return None


def read_event(root: Path, session_id: str, event_id: int,
               generation: int | None = None) -> dict[str, Any] | None:
    with ExitStack() as stack:
        return ArchiveReader(stack, root, session_id).read(event_id, generation)


def purge(memory, ids: list[int]) -> None:
    """Delete copies and retain tombstones for a session journal."""
    path = getattr(memory, 'session_db_path', None)
    if not path or path.parent.name != 'sessions' or not ids:
        return
    root = path.parent.parent
    archive = archive_path(root, path.stem)
    if not archive.is_file():
        return
    with closing(_connect(archive)) as db, db:
        db.executemany('INSERT OR REPLACE INTO archive_tombstones VALUES (?,datetime(\'now\'))',
                       ((int(key),) for key in ids))
        db.executemany('DELETE FROM archive_events WHERE id=?', ((int(key),) for key in ids))


def clean(memory, root: Path, session_id: str) -> dict[str, int]:
    path = archive_path(root, session_id)
    if not path.is_file():
        return {'removed': 0, 'remaining': 0}
    active = {row[0] for row in memory.db.execute('SELECT id FROM history_events')}
    with closing(_connect(path)) as db, db:
        rows = db.execute('SELECT id FROM archive_events').fetchall()
        stale = [row[0] for row in rows if row[0] not in active]
        db.executemany('DELETE FROM archive_events WHERE id=?', ((key,) for key in stale))
        db.execute('DELETE FROM archive_sources WHERE NOT EXISTS '
                   '(SELECT 1 FROM archive_events WHERE generation=archive_sources.generation)')
        count = db.execute('SELECT count(*) FROM archive_events').fetchone()[0]
    return {'removed': len(stale), 'remaining': count}


def status(root: Path, session_id: str) -> dict[str, Any]:
    path = archive_path(root, session_id)
    if not path.is_file():
        return {'enabled': False, 'exists': False, 'events': 0, 'valid': True, 'path': str(path)}
    try:
        with closing(sqlite3.connect(path)) as db:
            db.row_factory = sqlite3.Row
            count = db.execute('SELECT count(*) FROM archive_events').fetchone()[0]
            sources = {row['generation']: row for row in
                       db.execute('SELECT * FROM archive_sources')}
            bad = sum(not _valid_archive_row(row, sources.get(row['generation']))
                      for row in db.execute('SELECT * FROM archive_events'))
            tombstones = db.execute('SELECT count(*) FROM archive_tombstones').fetchone()[0]
        return {'enabled': True, 'exists': True, 'events': count, 'tombstones': tombstones,
                'valid': bad == 0, 'invalid': bad, 'path': str(path)}
    except (sqlite3.Error, KeyError, TypeError):
        return {'enabled': True, 'exists': True, 'events': 0, 'valid': False, 'invalid': 'database',
                'path': str(path)}
