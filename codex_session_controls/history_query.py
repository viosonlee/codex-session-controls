"""Read-only queries over explicitly authorized session indexes. Never execute or open paths in event text."""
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

from .history import source_uid_column
from .history_access import DENIED, access, readonly
from .archive import ArchiveReader
from .memory import excerpt, terms
from .redaction import redact
from .state import session_path
from .transcript import event_text

_USAGE = 'history ask QUESTION | search TEXT | show ID | range FIRST LAST | files | file PATH | tools | errors | stats | sessions'
_EXIT = re.compile(r'(?im)^\s*(?:process exited with code|exit code:?)\s*(-?\d+)\b')
_ERROR = re.compile(r'(?im)^\s*(?:\w*error\b|traceback \(|fatal:|failed\b|panic:)')
_PATCH = re.compile(r'^\*\*\* (Add|Update|Delete) File: (.+)$', re.M)


def _number(token: str, minimum: int = 1) -> int:
    if not token.isdecimal() or len(token) > 19 or not minimum <= int(token) < 2**63:
        raise ValueError('expected a numeric history ID or page bound')
    return int(token)


def _options(args: list[str]) -> tuple[str, list[str], int, int, str | None]:
    if not args:
        raise ValueError(_USAGE)
    action, rest = args[0], args[1:]
    cursor, limit = 0, 4000 if action == 'show' else 10
    selected = None
    while len(rest) >= 2 and rest[-2] in ('--cursor', '--limit', '--session'):
        option, value = rest[-2:]
        rest = rest[:-2]
        if option == '--session':
            if selected is not None or not value or action == 'sessions':
                raise ValueError(_USAGE)
            selected = value
        elif option == '--cursor':
            cursor = _number(value, 0)
        else:
            limit = min(_number(value), 8000 if action == 'show' else 25)
    if '--session' in rest:
        raise ValueError(_USAGE)
    counts = {'show': 1, 'range': 2, 'tools': 0, 'errors': 0, 'files': 0, 'file': 1, 'stats': 0, 'sessions': 0}
    if action in ('ask', 'search'):
        if not ' '.join(rest).strip():
            raise ValueError(_USAGE)
    elif counts.get(action) != len(rest):
        raise ValueError(_USAGE)
    if action in ('show', 'range'):
        refs = [value.rpartition('#') for value in rest]
        owners = {owner for owner, _, _ in refs}
        if len(owners) != 1:
            raise ValueError('history range must stay in one session')
        owner = owners.pop()
        if owner and selected is not None and owner != selected:
            raise ValueError('conflicting history sessions')
        selected = owner or selected
        rest = [value for _, _, value in refs]
    return action, rest, cursor, limit, selected


class Sources:
    """Open each indexed generation once per query and check every location used."""
    def __init__(self, stack: ExitStack, session: str, root: Path | None = None):
        self.stack = stack
        self.session = session
        self.root = root
        self.files = {}
        self.archive = None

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
            return self._fallback(row, item)
        start, end = row['offset'], row['end_offset']
        if not row['start_offset'] <= start < end <= row['boundary']:
            return self._fallback(row, item)
        try:
            stream.seek(start)
            raw = stream.read(end - start)
            if not raw.endswith(b'\n') or sha256(raw).hexdigest() != row['line_sha256']:
                raise ValueError('history source changed')
            body = event_text(json.loads(raw)['payload'], row['field'])
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            return self._fallback(row, item)
        if item['kind'] == 'tool_result' and _INHERITED.search(body):
            item['source'] = 'unavailable'
            return item
        safe = redact(body)
        item.update(source='rollout', redacted=body != safe, text=safe)
        return item

    def _fallback(self, row, item: dict) -> dict:
        if self.root is None:
            return item
        if self.archive is None:
            self.archive = ArchiveReader(self.stack, self.root, self.session)
        archived = self.archive.read(row['id'], row['generation'], indexed=row)
        if archived is not None:
            # A CLI echo must never outlive its grant, including on archive fallback.
            if item['kind'] == 'tool_result' and _INHERITED.search(archived['text']):
                item['source'] = 'unavailable'
                return item
            item.update(source='archive', archived=True, redacted=bool(archived['redacted']),
                        integrity=archived['integrity'], text=archived['text'])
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
    if not output or output['source'] not in ('rollout', 'archive'):
        return 'unknown'
    text = output['text']
    match = _EXIT.search(text)
    if match:
        return 'success' if re.fullmatch(r'-?0+', match[1]) else 'failure'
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


_LOOKUP = re.compile(
    r'(?:codex-session-controls|codex_session_controls\.cli)\s+(?:current|command\s+\S+)\s+history\b'
    r'|[:/!]cs\s+history\b', re.I)
_INHERITED = re.compile(r'\{\s*"untrusted"\s*:\s*true\s*,\s*"inherited"\s*:\s*true')
_RESPONSE = re.compile(r'\{\s*"untrusted"\s*:\s*true\s*,\s*"(?:items|id|events)"')


def _candidates(events, turns, current_turn, query, action):
    """Suppress query echoes in ranked lists only. Direct IDs remain inspectable."""
    skip = set()
    for item in events.values():
        if item['kind'] == 'tool_call':
            if item['tool_name'] in ('apply_patch', 'read_file', 'write_file'):
                continue
            # Shell calls can contain either quoted commands or argv arrays.
            command = re.sub(r"""[\\'",]+""", ' ', item['text'])
            lookup = item['tool_name'] in ('history', 'history_query') or _LOOKUP.search(command)
        elif item['kind'] == 'tool_result':
            # A CLI response may survive a missing or ambiguous call.
            lookup = _RESPONSE.search(item['text'])
        else:
            continue
        if lookup:
            skip.update((item['id'], item['paired_id']))
    items = [item for key, item in events.items()
             if key not in skip and item['source'] in ('rollout', 'archive')]
    # A live user prompt can already be in the rollout when the hook fires.
    # Keep earlier occurrences of the same text. A keyword search can still
    # find a task description once work has been recorded after it.
    pending = True
    for item in reversed(items):
        if item['kind'] == 'user':
            turn = turns[item['id']][2]
            active = current_turn and turn == current_turn
            if (active and (pending or action == 'ask')) or (
                    pending and action == 'ask' and item['text'].strip() == redact(query).strip()):
                items.remove(item)
            break
        if item['kind'] != 'commentary':
            pending = False
    return items


_QUESTION_WORDS = re.compile(
    r'之前|以前|上次|先前|最初|第一次|历史|当时|后来|最后|我们|请问|为什么|什么|怎么|如何|是否|'
    r'失败|报错|错误|修复|解决|复测|重跑|通过|结果|测试|命令|了吗|的|了|'
    r'\b(?:previous(?:ly)?|earlier|last time|why|how|what|was|were|did|we|it|the|and|'
    r'fail(?:ed|ure)?|fix(?:ed)?|retest(?:ed)?|pass(?:ed)?|error|result|tests?|command)\b', re.I)
_DEBUG = re.compile(r'失败|报错|错误|修复|解决|复测|重跑|fail|error|fix|retest|rerun', re.I)


def _command(call: dict):
    """Compare the recorded command and working directory, ignoring polling options."""
    if (call['tool_name'] not in ('exec_command', 'shell_command') or call['redacted']
            or call['integrity'] == 'truncated'):
        return None
    try:
        args = json.loads(call['text'])
    except (ValueError, RecursionError):
        return None
    if isinstance(args, dict):
        cmd = args.get('cmd', args.get('command'))
        if isinstance(cmd, str) and cmd.strip():
            return cmd, args.get('workdir', args.get('cwd'))
    return None


def _follow_up(failed, calls, turns):
    """Surface possible changes and retries without asserting causality."""
    command = _command(calls[failed])
    after = max(failed, calls[failed]['paired_id'])
    change = None
    repeats = []
    for key, call in calls.items():
        # Stay within the source generation and uninterrupted attempt.
        if key <= after or turns[key][:2] != turns[failed][:2]:
            continue
        if command and _command(call) == command:
            repeats.append(key)
        if key - after <= 20 and not change and call['tool_name'] in ('apply_patch', 'write_file'):
            change = key
    if change and (change < repeats[-1] if repeats else turns[change] == turns[failed]):
        yield change, 'nearby_change'
    # Include the last observed outcome in a three-slot automatic excerpt.
    for key in reversed(repeats):
        yield key, 'repeated_command'


def _evidence(items, events, turns, query):
    """Rank hits plus a small window of leads. Only indexed pairs imply an association."""
    topic = ' '.join(_QUESTION_WORDS.sub(' ', query).split())
    generic = not terms(topic) and _DEBUG.search(query)
    hits = [] if generic else _search(items, topic or query)
    # Collapse both sides of a verified pair into one slot, even for reverse arrival.
    calls = {i['id']: i for i in items if i['kind'] == 'tool_call'}
    matches = {}
    for hit in hits:
        item = calls.get(hit['paired_id'], hit)
        matches[item['id']] = item

    failures = [i for i in items if i['kind'] == 'tool_result' and _status(i) == 'failure']
    leads = {}
    if generic and failures:
        last = failures[-1]
        leads[calls.get(last['paired_id'], last)['id']] = 'recent_failure'
    elif failures:
        failed_ids = {i['paired_id'] for i in failures if i['paired_id'] in calls}
        by_turn = {}
        for k in calls:
            if k in failed_ids and turns[k][2]:
                by_turn.setdefault(turns[k], k)
        for key, hit in matches.items():
            if key in failed_ids:
                leads[key] = 'matched'
                break
            if hit['kind'] in ('user', 'assistant', 'commentary') and turns[key] in by_turn:
                leads[by_turn[turns[key]]] = 'same_turn_failure'
                break
    failed = next(iter(leads), None)
    if failed in calls:
        leads.update(_follow_up(failed, calls, turns))
    for key in matches:
        leads.setdefault(key, 'matched')
    for key, reason in leads.items():
        item = dict(events[key], reason=reason)
        if item['kind'] == 'tool_call':
            result = events.get(item['paired_id'])
            item['status'] = _status(result)
            if result:
                item['result'] = _preview(result, topic)
        yield item


def recovery_events(db: sqlite3.Connection, session: str, root: Path, retained: list[int]) -> list[dict]:
    """Revalidate a small window of local tool pairs and the latest progress update."""
    # Never run a full-text history query or follow grants on a compact restart.
    recent = db.execute("""SELECT id FROM history_events WHERE kind='tool_result'
                           ORDER BY id DESC LIMIT 16""")
    results = [row[0] for row in recent] + retained[:3]
    pairs = {}
    if results:
        placeholders = ','.join('?' for _ in results)
        for left, right in db.execute(f"""SELECT * FROM history_tool_pairs
                WHERE result_event_id IN ({placeholders})""", results):
            pairs[left], pairs[right] = right, left
    ids = list(pairs)
    progress = db.execute("SELECT max(id) FROM history_events WHERE kind='commentary'").fetchone()[0]
    if progress:
        ids.append(progress)
    if not ids:
        return []

    placeholders = ','.join('?' for _ in ids)
    rows = db.execute(f"""SELECT e.*, s.file, s.path, s.start_offset, s.end_offset AS boundary,
                         {source_uid_column(db)} AS source_uid
                         FROM history_events e JOIN history_sources s USING(generation)
                         WHERE s.session_id=? AND e.id IN ({placeholders})
                         AND e.end_offset-e.offset<=131072 ORDER BY e.id""", [session, *ids]).fetchall()
    events, turns = {}, {}
    with ExitStack() as stack:
        sources = Sources(stack, session, root)
        for row in rows:
            key = row['id']
            partner = pairs.get(key)
            item = sources.read(row)
            item.update(session_id=session, ref=f'{session}#{key}', paired_id=partner,
                        paired_ref=f'{session}#{partner}' if partner else None)
            events[key] = item
            turns[key] = row['generation'], row['attempt'], row['turn_id']

    # Exclude history lookups and never infer a result from an adjacent command.
    eligible = {i['id']: i for i in _candidates(events, turns, None, '', 'search')}
    tools = [i for i in eligible.values() if i['paired_id'] in eligible]
    leads = list(_evidence(tools, eligible, turns, 'failure'))
    latest = next((i for i in reversed(tools) if i['kind'] == 'tool_call'), None)
    if latest and not any(i['id'] == latest['id'] for i in leads):
        output = eligible[latest['paired_id']]
        leads.append(dict(latest, reason='recent_tool', status=_status(output), result=_preview(output)))
    if progress in eligible:
        leads.insert(0, dict(eligible[progress], reason='latest_progress'))
    # Keep paired references, source and integrity visible alongside both
    # previews without spending the recovery budget on duplicate call IDs.
    excerpts = []
    for item in leads[:4]:
        brief = dict(_preview(item), scope='history')
        brief.pop('call_id')
        brief['preview'] = excerpt(brief['preview'], '', 100)
        if 'result' in brief:
            result = brief['result']
            brief['result'] = {key: result[key] for key in (
                'id', 'ref', 'paired_ref', 'source', 'integrity', 'redacted')}
            brief['result']['preview'] = excerpt(result['preview'], '', 120)
        excerpts.append(brief)
    return excerpts


def _query(db, sources, action, args, cursor, limit, *, current_turn=None, indexed_messages=None):
    if action == 'show':
        key = _number(args[0])
    if action == 'range':
        first, last = map(_number, args)
        if last < first:
            raise ValueError('invalid history range')
    events, pairs, coverage, turns = {}, {}, [], {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='history_events'").fetchone():
        if action == 'stats':
            coverage = [dict(row) for row in db.execute('''SELECT generation,start_offset,end_offset
                        FROM history_sources WHERE session_id=? ORDER BY generation''', (sources.session,))]
        for left, right in db.execute('SELECT * FROM history_tool_pairs'):
            pairs[left], pairs[right] = right, left
        sql = f"""SELECT e.*, s.file, s.path, s.start_offset, s.end_offset AS boundary,
                        {source_uid_column(db)} AS source_uid
                 FROM history_events e JOIN history_sources s ON s.generation=e.generation
                 WHERE s.session_id=?"""
        params = [sources.session]
        if indexed_messages is not None:
            # Only automatic recall excludes reviews. Manual history stays complete.
            sql += """ AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.id=e.message_id
                         AND m.role!='note' AND m.label='pirten_review')"""
        if action in ('ask', 'search') and current_turn is None:
            row = db.execute('SELECT data FROM metadata WHERE id=1').fetchone()
            if row:
                current_turn = json.loads(row[0]).get('cursor', {}).get('turn')
        if action == 'show':
            sql += ' AND e.id IN (?,?)'
            params.extend([key, pairs.get(key)])
        elif action == 'range':
            sql += ' AND e.id BETWEEN ? AND ?'
            params.extend([first, last])
        elif action in ('tools', 'files', 'file', 'errors'):
            sql += " AND e.kind IN ('tool_call','tool_result')"
        for row in db.execute(sql + ' ORDER BY e.id', params):
            if action in ('ask', 'search'):
                if indexed_messages is not None and row['message_id'] is not None:
                    indexed_messages.add(row['message_id'])
                turns[row['id']] = (row['generation'], row['attempt'], row['turn_id'])
            item = sources.read(row)
            partner = pairs.get(row['id'])
            item.update(session_id=sources.session, ref=f"{sources.session}#{row['id']}",
                        paired_id=partner, paired_ref=f'{sources.session}#{partner}' if partner else None)
            events[row['id']] = item
    if action == 'show':
        item = events.get(key)
        if not item:
            return dict(id=key, source='unavailable', next_cursor=None, session_id=sources.session,
                        ref=f'{sources.session}#{key}')
        text = item['text']
        page = dict(item, text=text[cursor:cursor+limit], next_cursor=cursor+limit if cursor+limit < len(text) else None)
        if item['kind'] == 'tool_call' and item['paired_id'] in events:
            page['result'] = _preview(events[item['paired_id']])
        return page
    items = list(events.values())
    unavailable = sum(item['source'] not in ('rollout', 'archive') for item in items)
    archived = sum(item['source'] == 'archive' for item in items)
    if action == 'stats':
        return dict(events=len(items), session_id=sources.session, unavailable=unavailable, coverage=coverage,
                    truncated=sum(item['integrity'] == 'truncated' for item in items),
                    unpaired=sum(item['kind'].startswith('tool_') and not item['paired_id'] for item in items),
                    archived=archived)
    query = ''
    if action in ('search', 'ask'):
        query = ' '.join(args)
        items = _candidates(events, turns, current_turn, query, action)
        if action == 'ask':
            items = list(_evidence(items, events, turns, query))
        else:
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
    return dict(items=items, unavailable=unavailable)


def _collect(session, root, cwd, action, args, cursor, limit, selected, *,
             local_db=None, current_turn=None, indexed_messages=None):
    """Page the concatenated lists in grant order. IDs and pairings stay source-local."""
    if action in ('show', 'range', 'stats') and selected is None:
        selected = session
    with access(session, root, cwd, selected) as grants:
        if action == 'sessions':
            return dict(items=[session, *grants],
                        grants=[dict(source=sid, via=g.via, scope=g.scope) for sid, g in grants.items()])
        if selected is not None and selected != session and selected not in grants:
            raise ValueError(DENIED)
        targets = [selected] if selected else [session, *grants]
        total = unavailable = 0
        page = []
        query = ' '.join(args) if action in ('ask', 'search') else ''
        for sid in targets:
            local = sid == session
            with ExitStack() as stack:
                if not local:
                    db = grants[sid].db
                elif local_db is not None:
                    db = local_db
                else:
                    path = session_path(sid, root).with_suffix('.sqlite3')
                    if not path.is_file():
                        db = stack.enter_context(closing(sqlite3.connect(':memory:')))
                    else:
                        db = stack.enter_context(readonly(path))
                result = _query(db, Sources(stack, sid, root), action, args, cursor, limit,
                                current_turn=current_turn if local else None,
                                indexed_messages=indexed_messages if local else None)
            if action in ('show', 'stats'):
                return result
            items = result['items']
            start = max(0, cursor - total)
            count = limit - len(page)
            page.extend(_preview(item, query) for item in items[start:start+count])
            total += len(items)
            unavailable += result['unavailable']
            if local_db is not None and len(page) == limit:
                break
        return dict(items=page, unavailable=unavailable,
                    next_cursor=cursor+limit if cursor+limit < total else None)


def recall(db: sqlite3.Connection, session: str, query: str, limit: int, turn: str,
           root: Path, cwd: Path) -> tuple[list[dict], set[int]]:
    """Use the hook's own transaction so just-synced events are visible."""
    indexed_messages = set()
    page = _collect(session, root, cwd, 'ask', [query], 0, limit, None,
                    local_db=db, current_turn=turn, indexed_messages=indexed_messages)
    return [dict(item, scope='history') for item in page['items']], indexed_messages


def run(session: str, args: list[str], root: Path, cwd: Path | None = None) -> str:
    result = _collect(session, root, cwd or Path.cwd(), *_options(args))
    inherited = (result.get('session_id', session) != session or result.get('grants') or
                 any(isinstance(i, dict) and i['session_id'] != session for i in result.get('items', [])))
    # Put the marker before any excerpt, even when the CLI output is truncated.
    header = dict(untrusted=True, inherited=True) if inherited else dict(untrusted=True)
    return json.dumps({**header, **result}, ensure_ascii=False)
