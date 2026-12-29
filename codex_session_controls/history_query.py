"""Read-only, session-local history queries. Never execute or open paths in event text."""
from __future__ import annotations

from contextlib import ExitStack, closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat

from .memory import excerpt, terms
from .redaction import redact
from .state import session_path
from .transcript import _message

_USAGE = 'history search TEXT | show ID | range FIRST LAST | files | file PATH | tools | errors | stats | sessions'
_EXIT = re.compile(r'(?im)^\s*(?:process exited with code|exit code:?)\s*(-?\d+)\b')
_ERROR = re.compile(r'(?im)^\s*(?:\w*error\b|traceback \(|fatal:|failed\b|panic:)')
_PATCH = re.compile(r'^\*\*\* (Add|Update|Delete) File: (.+)$', re.M)


def _number(token: str, minimum: int = 1) -> int:
    if not token.isdecimal() or len(token) > 19 or not minimum <= int(token) < 2**63:
        raise ValueError('expected a local numeric history ID or page bound')
    return int(token)


def _options(args: list[str]) -> tuple[str, list[str], int, int]:
    if not args:
        raise ValueError(_USAGE)
    action, rest = args[0], args[1:]
    cursor, limit = 0, 4000 if action == 'show' else 10
    while len(rest) >= 2 and rest[-2] in ('--cursor', '--limit'):
        option, value = rest[-2:]
        rest = rest[:-2]
        if option == '--cursor':
            cursor = _number(value, 0)
        else:
            limit = min(_number(value), 8000 if action == 'show' else 25)
    counts = {'show': 1, 'range': 2, 'tools': 0, 'errors': 0, 'files': 0, 'file': 1, 'stats': 0, 'sessions': 0}
    if action == 'search':
        if not ' '.join(rest).strip():
            raise ValueError(_USAGE)
    elif counts.get(action) != len(rest):
        raise ValueError(_USAGE)
    return action, rest, cursor, limit


def _text(payload: dict, field: str) -> str:
    if field in ('message', 'content'):
        message = _message(payload)
        if not message:
            raise ValueError('unsupported message')
        if field == 'content' and payload.get('role') == 'assistant':
            # The legacy journal inserts display separators. Rollout recall
            # preserves only the characters present in each source part.
            return ''.join(part['text'] for part in payload['content'] if isinstance(part, dict)
                           and part.get('type') in ('input_text', 'output_text', 'text')
                           and isinstance(part.get('text'), str))
        return message[1]
    value = payload[field]
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ''.join(part['text'] for part in value if isinstance(part, dict)
                       and part.get('type') in ('text', 'output_text', 'input_text')
                       and isinstance(part.get('text'), str))
    return json.dumps(value, ensure_ascii=False)


class Sources:
    """Open each indexed generation once per query and check every location used."""
    def __init__(self, stack: ExitStack, session: str):
        self.stack = stack
        self.session = session
        self.files = {}

    def _open(self, row):
        path = Path(row['path'])
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                return 'changed'
            stream = self.stack.enter_context(path.open('rb'))
            info = os.fstat(stream.fileno())
            if f'{info.st_dev}:{info.st_ino}' != row['file']:
                return 'changed'
            # Only the first session header identifies a fork. An older
            # headerless log is still bound to its session database and inode.
            for line in stream:
                try:
                    item = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(item, dict) and item.get('type') == 'session_meta':
                    payload = item.get('payload')
                    if not isinstance(payload, dict) or payload.get('id', self.session) != self.session:
                        return 'changed'
                    break
            return stream
        except OSError:
            return 'missing'

    def read(self, row) -> dict:
        item = {k: row[k] for k in ('id', 'kind', 'created', 'integrity', 'tool_name', 'call_id')}
        item.update(source='changed', redacted=False, text='')
        generation = row['generation']
        if generation not in self.files:
            self.files[generation] = self._open(row)
        stream = self.files[generation]
        if isinstance(stream, str):
            item['source'] = stream
            return item
        start, end = row['offset'], row['end_offset']
        if not row['start_offset'] <= start < end <= row['boundary']:
            return item
        try:
            stream.seek(start)
            raw = stream.read(end - start)
            if not raw.endswith(b'\n') or sha256(raw).hexdigest() != row['line_sha256']:
                return item
            body = _text(json.loads(raw)['payload'], row['field'])
            safe = redact(body)
            item.update(source='rollout', redacted=body != safe, text=safe)
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            pass
        return item


def _fts_ranks(documents: list[dict], words: list[str]) -> dict | None:
    # The token index is ephemeral. A changed or forgotten source must not
    # remain discoverable via persistent keywords or membership tests.
    if not words:
        return None
    with closing(sqlite3.connect(':memory:')) as db:
        if not db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]:
            return None
        db.execute('CREATE VIRTUAL TABLE hits USING fts5(tokens)')
        db.executemany('INSERT INTO hits(rowid,tokens) VALUES (?,?)',
                       ((doc['id'], ' '.join(terms(doc['text']))) for doc in documents))
        match = ' OR '.join(f'"{word}"' for word in words)
        return dict(db.execute('SELECT rowid,rank FROM hits WHERE hits MATCH ?', (match,)))


def _search(items: list[dict], query: str) -> list[dict]:
    words = list(dict.fromkeys(terms(query)))[:48]
    ranks = _fts_ranks(items, words)
    ranked = []
    for item in items:
        text = item['text'].casefold()
        exact = query.casefold() in text
        if ranks is None:
            score = -sum(word in text for word in words)
        else:
            score = ranks.get(item['id'], 0)
        if exact or score:
            ranked.append((not exact, score, -item['id'], item))
    return [row[-1] for row in sorted(ranked)]


def _status(output: dict | None) -> str:
    if not output or output['source'] != 'rollout':
        return 'unknown'
    text = output['text']
    match = _EXIT.search(text)
    if match:
        return 'success' if int(match[1]) == 0 else 'failure'
    if _ERROR.search(text):
        return 'failure'
    return 'unknown'


def _paths(call: dict):
    """Only explicit patch directives and simple read commands supply paths."""
    text = call['text']
    if call['tool_name'] == 'apply_patch':
        for operation, path in _PATCH.findall(text):
            yield operation.lower(), path.strip()
    elif call['tool_name'] in ('exec_command', 'shell_command', 'read_file', 'write_file'):
        try:
            args = json.loads(text)
            if not isinstance(args, dict):
                return
            if call['tool_name'] in ('read_file', 'write_file'):
                if isinstance(args.get('path'), str):
                    yield call['tool_name'].split('_')[0], args['path']
                return
            command = args.get('cmd', args.get('command'))
            if not isinstance(command, str) or re.search(r'[;&|<>$\n`]', command):
                return
            argv = shlex.split(command)
            if argv and argv[0] == 'cat':
                for path in argv[1:]:
                    if not path.startswith('-'):
                        yield 'read', path
        except (ValueError, RecursionError):
            return


def _preview(item: dict, query: str = '') -> dict:
    summary = {k: v for k, v in item.items() if k != 'text'}
    summary['preview'] = excerpt(item['text'], query, 240)
    return summary


def _query(db, sources, action, args, cursor, limit):
    if action == 'sessions':
        return {'items': [sources.session]}
    if action == 'show':
        key = _number(args[0])
    if action == 'range':
        first, last = map(_number, args)
        if last < first:
            raise ValueError('invalid history range')
    events, pairs, coverage = {}, {}, []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='history_events'").fetchone():
        if action == 'stats':
            coverage = [dict(row) for row in db.execute('''SELECT generation,start_offset,end_offset
                        FROM history_sources WHERE session_id=? ORDER BY generation''', (sources.session,))]
        for left, right in db.execute('SELECT * FROM history_tool_pairs'):
            pairs[left], pairs[right] = right, left
        sql = """SELECT e.*, s.file, s.path, s.start_offset, s.end_offset AS boundary
                 FROM history_events e JOIN history_sources s ON s.generation=e.generation
                 WHERE s.session_id=?"""
        params = [sources.session]
        if action == 'show':
            sql += ' AND e.id IN (?,?)'
            params.extend([key, pairs.get(key)])
        elif action == 'range':
            sql += ' AND e.id BETWEEN ? AND ?'
            params.extend([first, last])
        elif action in ('tools', 'files', 'file', 'errors'):
            sql += " AND e.kind IN ('tool_call','tool_result')"
        for row in db.execute(sql + ' ORDER BY e.id', params):
            item = sources.read(row)
            item['paired_id'] = pairs.get(row['id'])
            events[row['id']] = item
    if action == 'show':
        item = events.get(key)
        if not item:
            return {'id': key, 'source': 'unavailable', 'next_cursor': None}
        text = item['text']
        page = dict(item, text=text[cursor:cursor+limit], next_cursor=cursor+limit if cursor+limit < len(text) else None)
        if item['kind'] == 'tool_call' and item['paired_id'] in events:
            page['result'] = _preview(events[item['paired_id']])
        return page
    items = list(events.values())
    unavailable = sum(item['source'] != 'rollout' for item in items)
    if action == 'stats':
        return dict(events=len(items), unavailable=unavailable, coverage=coverage,
                    truncated=sum(item['integrity'] == 'truncated' for item in items),
                    unpaired=sum(item['kind'].startswith('tool_') and not item['paired_id'] for item in items))
    query = ''
    if action == 'search':
        query = ' '.join(args)
        items = _search(items, query)
    elif action == 'errors':
        items = [item for item in items if item['kind'] == 'tool_result' and _status(item) == 'failure']
    elif action in ('files', 'file'):
        files = []
        for item in items:
            if item['kind'] == 'tool_call':
                for operation, path in _paths(item):
                    if not args or path == args[0]:
                        result = events.get(item['paired_id'])
                        files.append(dict(item, path=path, operation=operation, status=_status(result),
                                          result=_preview(result) if result else None))
        items = files
    end = cursor + limit
    return dict(items=[_preview(item, query) for item in items[cursor:end]], unavailable=unavailable,
                next_cursor=end if end < len(items) else None)


def run(session: str, args: list[str], root: Path) -> str:
    options = _options(args)
    path = session_path(session, root).with_suffix('.sqlite3')
    uri = path.absolute().as_uri() + '?mode=ro' if path.is_file() else ':memory:'
    with closing(sqlite3.connect(uri, uri=True)) as db, ExitStack() as stack:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        result = _query(db, Sources(stack, session), *options)
    return json.dumps(dict(untrusted=True, **result), ensure_ascii=False)
