"""Reconcile the thread meter with local Magpie usage for a configured group of providers."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from time import time

from .memory import Memory
from .transcript import _after_resume, _guard


def _providers(root: Path) -> frozenset[str]:
    """Gateway accounting is opt-in and independent of model automation."""
    path = root / 'magpie.json'
    try:
        if path.is_symlink() or not path.is_file():
            return frozenset()
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):
        return frozenset()
    names = data.get('providers') if isinstance(data, dict) else None
    if not isinstance(names, list) or not all(
            isinstance(name, str) and name and name.isprintable() and '/' not in name
            and not any(ch.isspace() for ch in name) for name in names):
        return frozenset()
    return frozenset(names)


def matches(provider: object, model: object, providers: frozenset[str]) -> bool:
    if isinstance(model, str) and '/' in model:
        prefix, name = model.split('/', 1)
        return prefix in providers and bool(name.strip())
    return isinstance(provider, str) and provider in providers


def estimate(meta: dict) -> int | None:
    local = meta.get('model_requests')
    usage = meta.get('magpie_usage')
    if not usage:
        return local
    # The normal stream is mirrored in the rollout. A cancelled response
    # can also have made it into the thread before the client disconnected.
    extra = usage['children'] + usage['cancelled']
    return max(usage['main'], (local or 0) - usage['overlap']) + extra


def _request(row: dict, sid: str, retired: dict | None, providers: frozenset[str]) -> tuple | None:
    if (not isinstance(row, dict) or row.get('session') != sid
            or row.get('native_session') not in (None, '', sid)
            or row.get('agent', 'codex') != 'codex'
            or row.get('ep', '/v1/responses') != '/v1/responses'
            or not isinstance(row.get('provider'), str) or row['provider'] not in providers
            or row.get('kind') not in (None, '', 'collab_spawn', 'guardian')):
        return None
    if retired and not _after_resume(row.get('t'), retired['at'], until=time()):
        return None
    status = row.get('status')
    if row.get('upstream_status', status) != 200 or status not in (200, 499):
        return None
    if status == 499 and row.get('err_type') != 'agent_canceled':
        return None
    if row.get('kind') == 'guardian':
        kind = 'guardian'
    elif status == 499:
        kind = 'cancelled'
    else:
        kind = 'children' if row.get('kind') == 'collab_spawn' else 'main'
    response = row.get('response_id')
    response_hash = (sha256(('response:' + response).encode('utf-8', 'surrogatepass')).digest()
                     if isinstance(response, str) and response else None)
    # Different routes can legitimately reuse a response ID.
    for field in ('route_id', 'rid', 'response_id'):
        value = row.get(field)
        if type(value) in (str, int) and value:
            key = sha256(f'{field}:{value}'.encode('utf-8', 'surrogatepass')).digest()
            return key, response_hash, kind
    return None


def _read(memory: Memory, sid: str, stream, providers: frozenset[str], group: str) -> None:
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode):
        return
    identity = [info.st_dev, info.st_ino]
    cursor = memory.meta.get('magpie_cursor', {})
    offset = cursor.get('offset', 0)
    if (cursor.get('file') != identity or not 0 <= offset <= info.st_size
            or cursor.get('guard') != _guard(stream, offset)):
        offset = 0
    stream.seek(offset)
    needle = sid.encode()
    db = memory.db
    db.execute('''CREATE TABLE IF NOT EXISTS handoff_gateway_requests (
        digest BLOB PRIMARY KEY, response BLOB, kind TEXT NOT NULL) WITHOUT ROWID''')
    # Advance only through complete records. Keep the digest set on rotation.
    while offset < info.st_size:
        line = stream.readline(info.st_size - offset)
        if not line.endswith(b'\n'):
            break
        offset += len(line)
        if needle not in line:
            continue
        try:
            request = _request(json.loads(line), sid, memory.meta.get('retirement'), providers)
        except (ValueError, RecursionError):
            continue
        if request:
            db.execute('INSERT OR IGNORE INTO handoff_gateway_requests VALUES (?,?,?)', request)
    memory.meta['magpie_cursor'] = dict(file=identity, offset=offset, guard=_guard(stream, offset), group=group)


def refresh(memory: Memory, sid: str, provider: object = None) -> None:
    """Read only local usage metadata. Keep the rollout meter independent."""
    meta = memory.meta
    override = os.getenv('CODEX_SESSION_CONTROLS_MAGPIE_USAGE')
    db_path = getattr(memory, 'session_db_path', None)
    providers = _providers(db_path.parent.parent) if db_path and override != '0' else frozenset()
    if isinstance(provider, str):
        if provider in providers:
            meta['magpie_provider'] = provider
        else:
            meta.pop('magpie_provider', None)
    if not matches(meta.get('magpie_provider'), meta.get('model'), providers):
        meta.pop('magpie_usage', None)
        return
    # A changed provider group must not inherit routes or skip eligible rows
    # from the previous configuration, even when the log has rotated.
    group = sha256(json.dumps(sorted(providers)).encode()).hexdigest()
    cursor = meta.get('magpie_cursor')
    # Upgrade an unversioned cursor in place to retain already counted routes.
    if cursor and cursor.setdefault('group', group) != group:
        memory.db.execute('DELETE FROM handoff_gateway_requests')
        meta.pop('magpie_cursor', None)
        meta.pop('magpie_usage', None)
    config = Path(os.getenv('XDG_CONFIG_HOME') or Path.home() / '.config')
    path = Path(override) if override else config / 'magpie' / 'usage.jsonl'
    if not path.is_absolute():
        return
    try:
        with open(path, 'rb', opener=lambda p, flags: os.open(
                p, flags | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))) as stream:
            _read(memory, sid, stream, providers, group)
    except OSError:
        # Missing or rotated gateway logs must not interrupt normal hooks.
        pass
    if 'magpie_cursor' not in meta:
        return
    counts = dict(main=0, children=0, cancelled=0, guardian=0, overlap=0)
    counts.update(memory.db.execute('SELECT kind, count(*) FROM handoff_gateway_requests GROUP BY kind'))
    if meta.get('model_requests'):
        counts['overlap'] = memory.db.execute('''SELECT count(DISTINCT g.response)
            FROM handoff_gateway_requests g JOIN handoff_responses r ON g.response=r.digest
            WHERE g.kind IN ('children', 'cancelled')''').fetchone()[0]
    if any(counts.values()):
        meta['magpie_usage'] = counts
