"""Explicit, per-reader history grants. The catalog never stores rollout paths or text."""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
from functools import cache, partial
import json
from pathlib import Path
import sqlite3
from typing import NamedTuple

from .memory import shared_path
from .redaction import redact
from .state import locked_file, session_path

_USAGE = 'history grant SOURCE [--via PARENT | --scope lineage|project|global] | revoke SOURCE'
DENIED = 'history access denied; the source cannot be verified for this session'


class Grant(NamedTuple):
    db: sqlite3.Connection
    via: str | None
    scope: str


@contextmanager
def readonly(path: Path):
    with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        yield db


def _project(root: Path, cwd: Path) -> str:
    return shared_path('project', root, cwd).stem


def _source(stack: ExitStack, root: Path, sid: str, project: str | None):
    """Validate the exact read transaction that will serve the request."""
    path = session_path(sid, root).with_suffix('.sqlite3')
    if not path.is_file() or path.is_symlink():
        raise ValueError(DENIED)
    info = path.stat()
    db = stack.enter_context(readonly(path))
    if db.execute("""SELECT count(*) FROM sqlite_master WHERE type='table'
                     AND name IN ('history_sources','history_events')""").fetchone()[0] != 2:
        raise ValueError(DENIED)
    first = db.execute('SELECT * FROM history_sources ORDER BY generation LIMIT 1').fetchone()
    if not first or first['session_id'] != sid:
        raise ValueError(DENIED)
    if project:
        row = db.execute('SELECT data FROM metadata WHERE id=1').fetchone()
        meta = json.loads(row[0]) if row else None
        cwd = meta.get('cwd') if isinstance(meta, dict) else None
        if not isinstance(cwd, str) or not cwd or _project(root, Path(cwd)) != project:
            raise ValueError(DENIED)
    # An in-place rebuild can reuse both inode and event numbers. Older
    # indexes predate the generation UID and retain their legacy identity.
    uid = first['source_uid'] if 'source_uid' in first.keys() else 'legacy'
    return db, f'{info.st_dev}:{info.st_ino}:{uid}'


def _verify_lineage(catalog, lookup, reader, source, via, identity):
    """Each hop needs a direct parent and that parent's grant for this exact source."""
    seen = {reader, source}
    while via is not None:
        if not isinstance(via, str) or via in seen:
            raise ValueError(DENIED)
        seen.add(via)
        link = catalog.execute("""
            SELECT parent.identity, ancestor.via FROM grants parent
            JOIN grants ancestor ON ancestor.reader=parent.source
            WHERE parent.reader=? AND parent.source=? AND parent.via IS NULL
              AND parent.scope='lineage' AND ancestor.scope='lineage'
              AND ancestor.source=? AND ancestor.identity=?""",
            (reader, via, source, identity)).fetchone()
        if not link or lookup(via, None)[1] != link['identity']:
            raise ValueError(DENIED)
        reader, via = via, link['via']


def _add(db, root, cwd, reader, source, via, scope):
    if db.execute("""WITH RECURSIVE ancestors(id) AS (
            SELECT ? UNION SELECT source FROM grants JOIN ancestors ON reader=ancestors.id)
            SELECT 1 FROM ancestors WHERE id=?""", (source, reader)).fetchone():
        raise ValueError('history cycle rejected')
    project = _project(root, cwd) if scope == 'project' else None
    with ExitStack() as stack:
        lookup = partial(_source, stack, root)
        try:
            _, identity = lookup(source, project)
            _verify_lineage(db, lookup, reader, source, via, identity)
        except (OSError, sqlite3.Error) as exc:
            raise ValueError(DENIED) from exc
        previous = db.execute('SELECT * FROM grants WHERE reader=? AND source=?', (reader, source)).fetchone()
        if previous:
            if (previous['via'], previous['scope'], previous['project'], previous['identity']) != (
                    via, scope, project, identity):
                raise ValueError('revoke the existing history grant before changing it')
            return
        db.execute('INSERT INTO grants VALUES (?,?,?,?,?,?)', (reader, source, via, scope, project, identity))


def change(reader: str, args: list[str], root: Path, cwd: Path) -> str:
    if not args or args[0] not in ('grant', 'revoke'):
        raise ValueError(_USAGE)
    action = args[0]
    scope, via = 'lineage', None
    if len(args) == 4 and action == 'grant' and args[2] == '--via':
        via = args[3]
    elif len(args) == 4 and action == 'grant' and args[2] == '--scope':
        scope = args[3]
    elif len(args) != 2:
        raise ValueError(_USAGE)
    if scope not in ('lineage', 'project', 'global'):
        raise ValueError(_USAGE)
    source = args[1]
    for sid in (reader, source, via):
        if sid is not None:
            session_path(sid, root)
            if redact(sid) != sid:
                raise ValueError('invalid session ID')
    path = root / 'history' / 'catalog.sqlite3'
    # A grant cannot arrive between the cleanup eligibility check and retirement.
    with locked_file(root / 'storage.json'), ExitStack() as stack:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        db = stack.enter_context(closing(sqlite3.connect(path)))
        stack.enter_context(db)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        # An inherited grant requires both links. Revoking either deletes
        # dependents atomically, even if the parent is later bound again.
        db.execute("""CREATE TABLE IF NOT EXISTS grants (
            reader TEXT NOT NULL, source TEXT NOT NULL, via TEXT, scope TEXT NOT NULL,
            project TEXT, identity TEXT NOT NULL, PRIMARY KEY(reader,source),
            FOREIGN KEY(reader,via) REFERENCES grants(reader,source) ON DELETE CASCADE,
            FOREIGN KEY(via,source) REFERENCES grants(reader,source) ON DELETE CASCADE)""")
        if action == 'revoke':
            db.execute('DELETE FROM grants WHERE reader=? AND source=?', (reader, source))
        else:
            _add(db, root, cwd, reader, source, via, scope)
    return json.dumps(dict(action=action, source=source, granted=action == 'grant'), ensure_ascii=False)


@contextmanager
def access(reader: str, root: Path, cwd: Path, only: str | None = None):
    """Each page and each prompt gets fresh authorization and source snapshots."""
    path = root / 'history' / 'catalog.sqlite3'
    grants = {}
    if only == reader or not path.is_file():
        yield grants
        return
    with ExitStack() as stack:
        try:
            catalog = stack.enter_context(readonly(path))
            rows = catalog.execute("""SELECT source,via,scope,project,identity FROM grants
                                      WHERE reader=? ORDER BY rowid""", (reader,)).fetchall()
        except (OSError, sqlite3.Error):
            # A missing or damaged catalog must not disable local rules or recall.
            rows = []
        # Dependencies share this query's snapshots but never become implicit grants.
        lookup = cache(partial(_source, stack, root))
        for row in rows:
            sid, via, scope = row['source'], row['via'], row['scope']
            if only and sid != only:
                continue
            if via is not None and scope != 'lineage':
                continue
            if scope not in ('lineage', 'project', 'global') or not isinstance(sid, str):
                continue
            try:
                if scope == 'project' and _project(root, cwd) != row['project']:
                    continue
                _verify_lineage(catalog, lookup, reader, sid, via, row['identity'])
                db, identity = lookup(sid, row['project'])
            except (OSError, ValueError, sqlite3.Error):
                continue
            if identity == row['identity']:
                grants[sid] = Grant(db, via, scope)
        yield grants
