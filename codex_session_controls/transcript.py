"""Read complete new JSONL records from the Codex rollout, when available."""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from time import time
from typing import BinaryIO, Iterator

from .history import History, Record
from .handoff import observe_handoff_tokens
from .memory import Memory, journal
from .redaction import redact
from .state import HandoffPolicy, codex_home, load_state, matching_model_prefixes


def find_rollout(session_id: str) -> Path | None:
    logs = list((codex_home() / 'sessions').rglob(f'rollout-*-{session_id}.jsonl'))
    return logs[0] if len(logs) == 1 else None


def resume_recording(session_id: str, root: Path, path: str | None, *,
                     handoff: HandoffPolicy | None = None) -> None:
    # A paused turn may be interrupted before Stop advances the cursor. Do this
    # while the policy is still locked and before publishing the enabled state.
    with journal(session_id, root) as memory:
        rollout = path or memory.meta.get('cursor', {}).get('path') or find_rollout(session_id)
        # The byte offset applies only to this file. A replacement rollout must
        # also exclude pre-resume history even when it copies the entire session.
        memory.meta['resumed_at'] = time()
        memory.meta.pop('injected', None)
        memory.meta.pop('restore', None)
        memory.meta.pop('compacting', None)
        if rollout and Path(rollout).is_file():
            # Recording can be paused while automatic handoff is still active.
            sync(memory, rollout, session_id, paused=True, handoff=handoff)
        else:
            memory.meta.pop('cursor', None)


def _after_resume(timestamp: str | None, resumed_at: float, *, until: float | None = None) -> bool:
    if not isinstance(timestamp, str):
        return False
    try:
        value = datetime.fromisoformat(timestamp.replace('Z', '+00:00')).timestamp()
        return resumed_at < value and (until is None or value <= until)
    except (ValueError, OverflowError, OSError):
        return False


def _media_wrapper(content: list, index: int, text: str, kinds: list | None) -> bool:
    if isinstance(kinds, list) and index < len(kinds):
        return kinds[index] in ('images.wrapper', 'audio.wrapper', 'user.image_preparation_error',
                                'user.audio_preparation_error')
    # Older logs label local media with adjacent text parts.
    before = content[index - 1] if index else None
    after = content[index + 1] if index + 1 < len(content) else None
    if isinstance(after, dict) and after.get('type') in ('input_image', 'input_audio'):
        return bool(re.fullmatch(r'<(?:image|audio)(?: [^>]*)?>', text))
    return (isinstance(before, dict) and before.get('type') in ('input_image', 'input_audio')
            and text in ('</image>', '</audio>'))


def _content_text(payload: dict, content: list, separator: str = '') -> str:
    metadata = payload.get('internal_chat_message_metadata_passthrough') or {}
    kinds = metadata.get('content_item_kinds') if isinstance(metadata, dict) else None
    parts = []
    for index, part in enumerate(content):
        if not isinstance(part, dict) or part.get('type') not in ('input_text', 'output_text', 'text'):
            continue
        text = part.get('text')
        if not isinstance(text, str):
            continue
        if payload.get('role') == 'user' and _media_wrapper(content, index, text, kinds):
            continue
        parts.append(text)
    return separator.join(parts)


def _message(payload: dict) -> tuple[str, str] | None:
    kind = payload.get('type')
    if payload.get('phase') in ('analysis', 'reasoning'):
        return None
    if kind in ('user_message', 'agent_message'):
        role = 'user' if kind == 'user_message' else 'assistant'
        body = payload.get('message')
    elif kind == 'message':
        role = payload.get('role')
        content = payload.get('content')
        if role not in ('user', 'assistant') or not isinstance(content, list):
            return None
        body = _content_text(payload, content)
    else:
        return None
    if not isinstance(body, str) or not body.strip():
        return None
    if payload.get('phase') == 'commentary':
        return ('commentary', body) if role == 'assistant' else None
    if role == 'user' and (body.lstrip().startswith(('<environment_context>', '<turn_aborted>', '<permissions instructions>',
                                                     '# AGENTS.md instructions', '<skill>', '<user_instructions>'))
                           or re.match(r'^\s*[:/!]cs(?:\s|$)', body, re.I)):
        return None
    return role, body


def event_text(payload: dict, field: str) -> str:
    """Decode the original text parts identically before recall or archive redaction."""
    if field in ('message', 'content'):
        message = _message(payload)
        if not message:
            raise ValueError('unsupported message')
        return message[1]
    value = payload[field]
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return _content_text(payload, value)
    return json.dumps(value, ensure_ascii=False)


def _guard(stream: BinaryIO, offset: int) -> str:
    """Detect common in-place rewrites without re-reading the full prefix on append."""
    stream.seek(0)
    head = stream.read(min(offset, 4096))
    stream.seek(max(len(head), offset - 4096))
    return sha256(head + stream.read(offset - stream.tell())).hexdigest()


def _extend_prefix(prefix: str, checksum: str) -> str:
    # Hash a fixed-size pair, independent of the boundaries between syncs.
    return sha256(bytes.fromhex(prefix + checksum)).hexdigest()


def _verified_copy(stream: BinaryIO, offset: int, expected: str | None) -> bool:
    """Only a replacement needs a full replay to verify the old byte range."""
    if not expected:
        return False
    stream.seek(0)
    prefix = ''
    while stream.tell() < offset:
        line = stream.readline(offset - stream.tell())
        if not line.endswith(b'\n'):
            return False
        prefix = _extend_prefix(prefix, sha256(line).hexdigest())
    return prefix == expected


def _cursor(memory: Memory, stream: BinaryIO, path: Path, size: int, identity: str) -> dict:
    previous = memory.meta.get('cursor')
    cursor = previous.copy() if isinstance(previous, dict) else {}
    offset = cursor.setdefault('offset', 0)
    # Older writers can move the journal cursor while preserving extra keys.
    # Never apply a checksum or a history generation to a different boundary.
    if cursor.get('guard_offset') != offset:
        cursor.pop('guard', None)
        cursor.pop('prefix', None)
        cursor.pop('history_generation', None)
        if offset:
            cursor['history_start'] = offset
    changed = offset > size or ('guard' in cursor and cursor['guard'] != _guard(stream, offset))
    if not changed and cursor.get('file') != identity and _verified_copy(stream, offset, cursor.get('prefix')):
        cursor['file'] = identity
    if changed or cursor.get('file') != identity:
        unknown_prefix = cursor.get('history_start')
        cursor = {'file': identity, 'offset': 0, 'turn': ''}
        if unknown_prefix:
            # The original collection gap cannot be located in a different file.
            cursor['history_start'] = size
        if memory.meta.get('resumed_at'):
            # A partial record present now may finish on a later sync.
            cursor['resume_limit'] = size
    cursor['path'] = str(path.absolute())
    return cursor


def _entries(stream: BinaryIO, cursor: dict, session_id: str, *, model_only: bool = False,
             retired: dict | None = None) -> Iterator[Record]:
    # A legacy or paused cursor may be past the first session_meta. Only that
    # header identifies this file. Forks can contain additional parent headers.
    start = cursor['offset']
    verified_end = 0
    if retired:
        # A replaced file or a newly enabled usage meter can replay the entire
        # rollout. Only accept undated records from subsequent live appends.
        if not start:
            size = os.fstat(stream.fileno()).st_size
            cursor.setdefault('retired_limit', size)
            end = retired['offset']
            if 0 < end <= size and _guard(stream, end) == retired['guard']:
                verified_end = end
        now = time()
    if start and 'seen_meta' not in cursor:
        stream.seek(0)
        # The first header can start before the pause boundary and finish
        # afterwards. Check its owner even though that line won't be indexed.
        while stream.tell() < start:
            line = stream.readline()
            if not line.endswith(b'\n'):
                break
            try:
                candidate = json.loads(line)
            except (ValueError, RecursionError):
                continue
            payload = candidate.get('payload') if isinstance(candidate, dict) else None
            if not isinstance(payload, dict) or candidate.get('type') != 'session_meta':
                continue
            if payload.get('id', session_id) != session_id:
                raise ValueError('transcript session mismatch')
            cursor['seen_meta'] = True
            break
    stream.seek(start)
    if start:
        # Resume may have placed the cursor in the middle of a paused line.
        stream.seek(start - 1)
        if stream.read(1) != b'\n':
            if not stream.readline().endswith(b'\n'):
                return
            cursor['offset'] = stream.tell()
    cursor.setdefault('seen_meta', False)
    for line in stream:
        if not line.endswith(b'\n'):
            break
        end = stream.tell()
        offset = end - len(line)
        cursor['offset'] = end
        # The independent model cursor needs neither message bodies nor the
        # history prefix. Avoid decoding tool results on the PostToolUse path.
        if (model_only and b'"session_meta"' not in line and b'\\u' not in line
                and (offset < cursor.get('live_until', 0) or b'"turn_context"' not in line)):
            continue
        checksum = sha256(line).hexdigest()
        prefix = cursor.get('prefix')
        if prefix is not None:
            cursor['prefix'] = _extend_prefix(prefix, checksum)
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get('payload'), dict):
            continue
        if entry.get('type') == 'session_meta' and not cursor['seen_meta']:
            if entry['payload'].get('id', session_id) != session_id:
                raise ValueError('transcript session mismatch')
            cursor['seen_meta'] = True
        if retired and entry.get('type') != 'session_meta':
            if offset < verified_end:
                continue
            stamp = entry.get('timestamp')
            if (stamp is not None or offset < cursor.get('retired_limit', 0)) and not _after_resume(
                    stamp, retired['at'], until=now):
                continue
        yield Record(offset, end, checksum, entry, prefix)


def _model_identity(value: object, prefixes: list[str]) -> tuple[str, list[str]] | None:
    """Match before masking. Return only the safe name and configured matches."""
    if isinstance(value, str) and value.isprintable() and value.strip():
        return redact(value), matching_model_prefixes(value, prefixes)
    return None


def cached_model(meta: dict, prefixes: list[str]) -> tuple[str, list[str]] | None:
    identity = _model_identity(meta.get('model'), prefixes)
    if not identity or not prefixes or '[REDACTED]' not in identity[0]:
        return identity
    # Never match the mask itself. A hidden match is evidence only for
    # the exact prefix that matched, even after editing or reordering the list.
    name = identity[0]
    visible = name.partition('[REDACTED]')[0]
    hashes = meta.get('handoff_prefix_hashes', [meta.get('handoff_prefix_hash')])
    if meta.get('handoff_auto_match') is not True or not isinstance(hashes, list):
        hashes = []
    return name, [p for p in prefixes if visible.startswith(p) or sha256(p.encode()).hexdigest() in hashes]


def _local_context(memory: Memory, session_id: str, entry: dict, inherited: bool, turn_id: str) -> bool:
    payload = entry['payload']
    owners = [payload.get(key) for key in ('thread_id', 'session_id') if payload.get(key)]
    if any(owner != session_id for owner in owners):
        return False
    turn = payload.get('turn_id')
    if turn and (not isinstance(turn, str) or memory.is_prior_handoff_turn(turn)):
        return False
    if inherited and not owners and not (turn_id and turn == turn_id):
        return False
    # A delayed or previously partial context can have no turn ID. Use the
    # same strict timestamp boundary as the journal's handoff evidence.
    if 'handoff_material_baseline_id' in memory.meta and isinstance(entry.get('timestamp'), str):
        if memory.db.execute('SELECT julianday(?) < julianday(?)', (
                entry['timestamp'], memory.meta.get('handoff_epoch_started_at'))).fetchone()[0]:
            return False
    return True


def model_rollout(meta: dict, path: str | Path | None) -> str | Path | None:
    # Tool hooks can observe a newer rollout without moving the history cursor.
    cursor = meta.get('model_cursor')
    return path or (cursor.get('path') if isinstance(cursor, dict) else None) or meta.get('cursor', {}).get('path')


def launch_context(memory: Memory, session_id: str, path: str | Path | None, turn_id: str) -> dict:
    """Read the last local model/effort pair only when launching, without advancing cursors."""
    context = {}
    if path:
        inherited = False
        with Path(path).open('rb') as stream:
            for record in _entries(stream, {'offset': 0}, session_id, model_only=True,
                                   retired=memory.meta.get('retirement')):
                entry = record.entry
                payload = entry['payload']
                if entry.get('type') == 'session_meta':
                    inherited = bool(payload.get('forked_from_id') or payload.get('id', session_id) != session_id)
                    source = payload.get('source')
                    if payload.get('id') == session_id and isinstance(source, dict) and 'subagent' in source:
                        raise ValueError('cannot launch from a subagent')
                elif entry.get('type') == 'turn_context' and _local_context(
                        memory, session_id, entry, inherited, turn_id):
                    context = {key: payload.get(key) for key in ('model', 'effort', 'sandbox_policy')}
    return context


def handoff_model(memory: Memory, session_id: str, path: str | Path | None,
                  model: object, turn_id: str = '', *, prefixes: list[str]) -> tuple[str, list[str]] | None:
    """Prefer the live model. Only newer, local turn contexts may supersede it."""
    live = _model_identity(model, prefixes)
    cached = cached_model(memory.meta, prefixes)
    if not path:
        if live:
            # A session can start before Codex supplies a transcript path.
            memory.meta['model_cursor'] = {}
        return live or cached
    path = Path(path).absolute()
    previous = memory.meta.get('model_cursor')
    cursor = previous.copy() if isinstance(previous, dict) else {}
    if cursor.get('path', str(path)) != str(path):
        cursor, cached = {}, None
    try:
        if not path.is_file():
            if 'file' in cursor:
                cached = None
            memory.meta['model_cursor'] = {'path': str(path)}
            return live or cached
        with path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            identity = f'{stat.st_dev}:{stat.st_ino}'
            offset = cursor.get('offset')
            if (type(offset) is not int or cursor.get('file') != identity
                    or not 0 <= offset <= stat.st_size or cursor.get('guard') != _guard(stream, offset)
                    or (offset == stat.st_size and cursor.get('mtime_ns', stat.st_mtime_ns) != stat.st_mtime_ns)):
                # A live event can precede creation of its first rollout.
                if 'file' in cursor or previous is None:
                    cached = None
                cursor = {'file': identity, 'offset': 0}
            elif offset and 'seen_meta' not in cursor:
                # Earlier live-model cursors skipped the headers. Recover fork
                # boundaries once without reapplying the older model names.
                cursor.update(offset=0, live_until=offset)
            # Even live events must retain fork boundaries for the next hook.
            # A context that was already partial at that point is also older.
            if live:
                cursor['live_until'] = stat.st_size
            for record in _entries(stream, cursor, session_id, model_only=True, retired=memory.meta.get('retirement')):
                entry = record.entry
                payload = entry['payload']
                if entry.get('type') == 'session_meta':
                    if payload.get('forked_from_id') or payload.get('id'):
                        cursor['inherited'] = bool(payload.get('forked_from_id') or payload.get('id') != session_id)
                elif (entry.get('type') == 'turn_context' and record.offset >= cursor.get('live_until', 0)
                      and _local_context(memory, session_id, entry, cursor.get('inherited', False), turn_id)):
                    cached = _model_identity(payload.get('model'), prefixes) or cached
            if cursor['offset'] >= cursor.get('live_until', 0):
                cursor.pop('live_until', None)
            cursor.update(path=str(path), mtime_ns=stat.st_mtime_ns)
            cursor['guard'] = _guard(stream, cursor['offset'])
            memory.meta['model_cursor'] = cursor
            return live or cached
    except (OSError, ValueError):
        # A wrong owner or unreadable file supplies no identity. The live
        # model and manual commands stay usable; sync still verifies ownership.
        memory.meta.pop('model_cursor', None)
        return live


# A labelled local observation takes precedence over an inherited total.
_FOREIGN, _LOCAL, _IDENTIFIED = range(3)
_REQUEST_METER_VERSION = 3


def _usage_total(usage: dict | None) -> bytes | None:
    total = usage.get('total_tokens') if isinstance(usage, dict) else None
    return sha256(f'total:{total}'.encode()).digest() if type(total) is int and total > 0 else None


def _count_response(memory: Memory, record: Record, session_id: str) -> bool:
    """Count local evidence once. Return False for foreign usage, including its context sample."""
    entry = record.entry
    payload = entry['payload']
    detailed = entry.get('type') == 'token_usage_record'
    response = None
    if detailed:
        total = _usage_total(payload.get('thread_token_usage'))
        value = payload.get('response_id')
        if isinstance(value, str) and value:
            response = sha256(('response:' + value).encode('utf-8', 'surrogatepass')).digest()
    elif entry.get('type') == 'event_msg' and payload.get('type') == 'token_count':
        info = payload.get('info')
        total = _usage_total(info.get('total_token_usage')) if isinstance(info, dict) else None
    else:
        return True

    db, meta = memory.db, memory.meta
    owner = payload.get('thread_id') or payload.get('session_id')
    foreign = bool(owner and owner != session_id)
    if not total and (not response or foreign):
        return not foreign

    # Retain links even after promoting an anonymous total to a response ID.
    digest = response or total
    if total and response and not foreign:
        linked = db.execute('INSERT OR IGNORE INTO handoff_usage_links(total, kind, response) VALUES (?, ?, ?)',
                            (total, _IDENTIFIED, response))
        if not linked.rowcount:
            return True
        # Preserve the original ID digest for the first total, including IDs
        # recorded before this upgrade or previously seen without a total.
        if db.execute('SELECT 1 FROM handoff_usage_links WHERE response=? AND total!=?',
                      (response, total)).fetchone():
            digest = sha256(response + total).digest()
    elif total:
        if detailed or owner:
            db.execute('INSERT OR IGNORE INTO handoff_usage_links(total, kind, response) VALUES (?, ?, ?)',
                       (total, _FOREIGN if foreign else _LOCAL, b'' if foreign else b'local'))
        # Explicit local evidence wins a collision with a parent's total.
        best = db.execute('SELECT max(kind) FROM handoff_usage_links WHERE total=?', (total,)).fetchone()[0]
        if best == _IDENTIFIED or (foreign and best == _LOCAL):
            return not foreign
        foreign = best == _FOREIGN

    if total and (response or foreign):
        # A preceding anonymous sample is now accounted for or disowned.
        removed = db.execute('DELETE FROM handoff_responses WHERE digest=?', (total,))
        if removed.rowcount:
            meta['model_requests'] -= 1
    if foreign:
        if meta.get('model_requests') == 0:
            meta.pop('model_requests')
            meta.pop('request_source', None)
        return False
    if detailed:
        meta['request_source'] = 'token_usage_record'
    else:
        meta.setdefault('request_source', 'token_count')
    inserted = db.execute('INSERT OR IGNORE INTO handoff_responses VALUES (?)', (digest,))
    meta['model_requests'] = meta.get('model_requests', 0) + inserted.rowcount
    return True


def _metered_entries(memory: Memory, stream: BinaryIO, cursor: dict, session_id: str,
                     policy: HandoffPolicy | None, *, enabling: bool = False) -> Iterator[Record]:
    enabled = policy is not None and (policy.enabled or memory.meta['handoff_state'] == 'armed')
    retired = memory.meta.get('retirement')
    if not (enabled or enabling):
        if memory.meta.pop('request_metered', None) == _REQUEST_METER_VERSION:
            # Remember where counting stopped. A model switch back should only
            # replay the disabled interval, even after many ordinary syncs.
            pause = {key: cursor[key] for key in ('file', 'offset', 'seen_meta') if key in cursor}
            pause['guard'] = _guard(stream, cursor['offset'])
            memory.meta['request_pause'] = pause
        yield from _entries(stream, cursor, session_id, retired=retired)
        return
    version = memory.meta.get('request_metered')
    if version != _REQUEST_METER_VERSION:
        # Additive upgrade from the original ID-only meter. Preserve digests
        # even when part of the old rollout is no longer available.
        db = memory.db
        db.execute('CREATE TABLE IF NOT EXISTS handoff_responses (digest BLOB PRIMARY KEY) WITHOUT ROWID')
        db.execute("""CREATE TABLE IF NOT EXISTS handoff_usage_links (
            total BLOB, response BLOB, kind INTEGER, PRIMARY KEY(total, response)) WITHOUT ROWID""")
        # Live hooks may have written links before the ownership column was
        # introduced. Preserve their keys and classify the two non-ID markers.
        if 'kind' not in {col[1] for col in db.execute('PRAGMA table_info(handoff_usage_links)')}:
            db.execute('ALTER TABLE handoff_usage_links ADD COLUMN kind INTEGER')
            db.execute('''UPDATE handoff_usage_links SET kind =
                          CASE response WHEN ? THEN ? WHEN ? THEN ? ELSE ? END''',
                       (b'', _FOREIGN, b'local', _LOCAL, _IDENTIFIED))
        db.execute('CREATE INDEX IF NOT EXISTS handoff_usage_by_id ON handoff_usage_links(response)')
        paused = memory.meta.pop('request_pause', None)
        replay = {'offset': 0}
        if (version is None and isinstance(paused, dict) and paused.get('file') == cursor['file']
                and type(paused.get('offset')) is int and 0 <= paused['offset'] <= cursor['offset']
                and paused.get('guard') == _guard(stream, paused['offset'])):
            replay = paused
        if replay['offset'] < cursor['offset']:
            # A reset at the old meter's last observation must also cover
            # recovered samples in that same prefix.
            at_reset = (version is True and memory.meta.get('request_reset_at') ==
                        memory.meta.get('model_requests', 0))
            for record in _entries(stream, replay, session_id, retired=retired):
                if record.end_offset > cursor['offset']:
                    break
                _count_response(memory, record, session_id)
                if record.end_offset == cursor['offset']:
                    break
            if at_reset:
                memory.meta['request_reset_at'] = memory.meta.get('model_requests', 0)
        memory.meta['request_metered'] = _REQUEST_METER_VERSION

    # An unlabelled sample can immediately precede its owner. Resolve that
    # pair before exposing a parent's context peak to the token guard.
    pending = None
    for record in _entries(stream, cursor, session_id, retired=retired):
        local = _count_response(memory, record, session_id)
        if pending is not None:
            if local or _count_response(memory, pending, session_id):
                yield pending
            pending = None
        if local:
            if record.entry['payload'].get('type') == 'token_count':
                pending = record
            else:
                yield record
    if pending is not None:
        yield pending


def _update_usage(memory: Memory, info: dict | None, handoff: HandoffPolicy | None = None) -> None:
    if not isinstance(info, dict):
        return
    usage = info.get('last_token_usage')
    used = usage.get('total_tokens') if isinstance(usage, dict) else None
    window = info.get('model_context_window')
    if isinstance(used, int) and used >= 0:
        memory.meta['last_total_tokens'] = used
    if isinstance(window, int) and window > 0:
        memory.meta['last_context_window'] = window
    # Codex may omit one value on a later token_count record. Reuse the most
    # recent value so the handoff threshold remains evaluable.
    current_used = memory.meta.get('last_total_tokens')
    current_window = memory.meta.get('last_context_window')
    if isinstance(current_used, int) and isinstance(current_window, int) and current_window > 0:
        memory.meta.update(percent=100 * current_used // current_window,
                           remaining=max(0, current_window-current_used))
    if handoff is not None and type(used) is int and used >= 0:
        observe_handoff_tokens(memory.meta, handoff)


def sync_usage(memory: Memory, path: str | Path | None, handoff: HandoffPolicy | None = None,
               *, session_id: str = '', enabling: bool = False) -> None:
    """Read new token samples without advancing the message or history cursor."""
    if not path or not Path(path).is_file():
        return
    if not session_id and getattr(memory, 'session_db_path', None):
        session_id = memory.session_db_path.stem
    try:
        with Path(path).open('rb') as stream:
            stat = os.fstat(stream.fileno())
            identity = f'{stat.st_dev}:{stat.st_ino}'
            previous = memory.meta.get('usage_cursor') or memory.meta.get('cursor') or {}
            offset = previous.get('offset') if isinstance(previous, dict) else None
            cursor = {'file': identity, 'offset': 0}
            if (type(offset) is int and previous.get('file') == identity and 0 <= offset <= stat.st_size
                    and ('guard' not in previous or previous['guard'] == _guard(stream, offset))):
                cursor['offset'] = offset
                if 'seen_meta' in previous:
                    cursor['seen_meta'] = previous['seen_meta']
                if 'retired_limit' in previous:
                    cursor['retired_limit'] = previous['retired_limit']
            for record in _metered_entries(memory, stream, cursor, session_id, handoff, enabling=enabling):
                payload = record.entry['payload']
                if payload.get('type') == 'token_count':
                    _update_usage(memory, payload.get('info'), handoff)
            cursor['guard'] = _guard(stream, cursor['offset'])
            memory.meta['usage_cursor'] = cursor
    except OSError:
        return


def is_review_reply(meta: dict, turn: str) -> bool:
    """An in-progress reminder leaves the first task reply eligible for recall and handoff."""
    turns = meta.get('pirten_review_turns', {})
    return turn in turns and 'early_review' not in turns[turn].values()


def sync(memory: Memory, path: str | Path | None, session_id: str, *, paused: bool = False,
         handoff: HandoffPolicy | None = None, meter_reviews: bool = False) -> None:
    if not path or not Path(path).is_file():
        return
    db_path = getattr(memory, 'session_db_path', None)
    if db_path is not None:
        try:
            memory.meta['archive_enabled'] = bool(load_state(
                session_id, db_path.parent.parent).archive.enabled) and not paused
        except (OSError, ValueError, TypeError):
            pass
    with Path(path).open('rb') as stream:
        stat = os.fstat(stream.fileno())
        identity = f'{stat.st_dev}:{stat.st_ino}'
        cursor = _cursor(memory, stream, Path(path), stat.st_size, identity)
        if paused:
            sync_usage(memory, path, handoff, session_id=session_id, enabling=meter_reviews)
            cursor.pop('history_generation', None)
            cursor.pop('prefix', None)
            cursor['offset'] = stat.st_size
            cursor['turn'] = memory.meta.get('paused_turn', '')
            if not cursor.get('seen_meta'):
                cursor.pop('seen_meta', None)
            cursor['guard'] = _guard(stream, cursor['offset'])
            cursor['guard_offset'] = cursor['offset']
            memory.meta['cursor'] = cursor
            return
        # PostToolUse may have observed part of this batch already. Do not
        # replay those samples with a newer context window or reset guard.
        usage = memory.meta.pop('usage_cursor', {})
        observed = usage.get('offset') if isinstance(usage, dict) else None
        if (type(observed) is not int or usage.get('file') != identity or not 0 <= observed <= stat.st_size
                or usage.get('guard') != _guard(stream, observed)):
            observed = 0
        history = None
        if os.environ.get('CODEX_SESSION_CONTROLS_HISTORY') != '0':
            start = max(cursor.get('history_start', 0), cursor['offset'])
            if not start:
                cursor['prefix'] = ''
            history = History(memory.db, cursor, session_id, start)

        def save_message(record: Record, role: str, body: str, turn: str) -> None:
            timestamp = record.entry.get('timestamp')
            payload = record.entry['payload']
            review_turns = memory.meta.get('pirten_review_turns', {})
            review_hashes = review_turns.get(turn, {}) if turn else {}
            review_input = role == 'user' and turn in review_turns and (
                sha256(body.encode()).hexdigest() in review_hashes or body.lstrip().startswith('<hook_prompt'))
            if role == 'user' and not review_input:
                review_turns.pop(turn, None)
            label = 'pirten_review' if review_input or role == 'assistant' and is_review_reply(memory.meta, turn) else ''
            legacy_body = None
            if (role == 'assistant' and payload['type'] == 'message'
                    and len(payload['content']) > 1 and memory.meta['legacy_message_boundary']):
                legacy_body = _content_text(payload, payload['content'], '\n')
            key = memory.add(role, body, turn, timestamp if isinstance(timestamp, str) else '',
                             label=label, return_existing=history is not None, legacy_body=legacy_body)
            if history and key is not None:
                history.message(record, turn, role, body, key)

        pending = None
        for record in _metered_entries(memory, stream, cursor, session_id, handoff, enabling=meter_reviews):
            entry = record.entry
            timestamp = entry.get('timestamp')
            if (record.offset < cursor.get('resume_limit', 0)
                    and not _after_resume(timestamp, memory.meta['resumed_at'])):
                continue
            payload = entry['payload']
            kind = payload.get('type')
            # Older rollouts put an unphased synthetic response immediately
            # before the compacted marker, sometimes across two sync calls.
            if pending and entry.get('type') != 'token_usage_record' and kind != 'token_count':
                if entry.get('type') != 'compacted':
                    save_message(*pending)
                pending = None
            if entry.get('type') == 'compacted':
                memory.meta.pop('compacting', None)
            if kind == 'task_started' or entry.get('type') == 'turn_context':
                cursor['turn'] = payload.get('turn_id') or ''
                memory.mark_turn_started(cursor['turn'])
            if kind == 'turn_aborted':
                aborted_turn = payload.get('turn_id') or cursor.get('turn') or ''
                memory.mark_turn_aborted(aborted_turn)
                cursor['turn'] = ''
                if history:
                    history.attempt = cursor['history_attempt'] = record.end_offset
            if kind == 'task_complete':
                memory.mark_turn_completed(payload.get('turn_id') or cursor.get('turn'))
                memory.meta.get('pirten_review_turns', {}).pop(payload.get('turn_id') or cursor.get('turn'), None)
                cursor['turn'] = ''
            if kind == 'token_count' and record.end_offset > observed:
                _update_usage(memory, payload.get('info'), handoff)
            if entry.get('type') not in ('event_msg', 'response_item'):
                continue
            metadata = entry.get('metadata')
            if isinstance(metadata, dict) and metadata.get('compaction_output'):
                continue
            # Keep a missing turn ID distinguishable from an exact ID. The
            # handoff policy can then disclose that the count is an estimate
            # over assistant messages instead of claiming exact turns.
            turn = payload.get('turn_id') or cursor.get('turn') or ''
            if turn and turn == memory.meta.get('paused_turn'):
                continue
            message = _message(payload)
            if not message:
                if history:
                    history.tool(record, turn)
                continue
            if message[0] == 'commentary':
                if history:
                    history.message(record, turn, *message)
                continue
            values = (record, *message, turn)
            if (message[0] == 'assistant' and entry['type'] == 'response_item'
                    and payload.get('phase') != 'final_answer'):
                pending = values
            else:
                save_message(*values)
        if pending:
            if memory.meta.get('compacting'):
                # Re-read the candidate with its marker instead of indexing a partial result.
                cursor['offset'] = pending[0].offset
                cursor['prefix'] = pending[0].prefix_before
            else:
                save_message(*pending)
        if history:
            history.finish(cursor['offset'])
        else:
            cursor.pop('history_generation', None)
            cursor.pop('prefix', None)
            cursor['history_start'] = stat.st_size
        if cursor['offset'] >= cursor.get('resume_limit', 0):
            cursor.pop('resume_limit', None)
        cursor['guard'] = _guard(stream, cursor['offset'])
        cursor['guard_offset'] = cursor['offset']
        memory.meta['cursor'] = cursor
        if memory.meta.get('archive_enabled') and getattr(memory, 'session_db_path', None):
            from .archive import archive_sync
            archive_sync(memory, memory.session_db_path.parent.parent, session_id)
