"""Read complete new JSONL records from the Codex rollout, when available."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import BinaryIO, Iterator

from .memory import Memory
from .state import codex_home


def find_rollout(session_id: str) -> Path | None:
    logs = list((codex_home() / 'sessions').rglob(f'rollout-*-{session_id}.jsonl'))
    return logs[0] if len(logs) == 1 else None


def _message(payload: dict) -> tuple[str, str] | None:
    kind = payload.get('type')
    if payload.get('phase') == 'commentary':
        return None
    if kind in ('user_message', 'agent_message'):
        role = 'user' if kind == 'user_message' else 'assistant'
        body = payload.get('message')
    elif kind == 'message':
        role = payload.get('role')
        content = payload.get('content')
        if role not in ('user', 'assistant') or not isinstance(content, list):
            return None
        body = '\n'.join(part['text'] for part in content if isinstance(part, dict)
                         and part.get('type') in ('input_text', 'output_text', 'text') and isinstance(part.get('text'), str))
    else:
        return None
    if not isinstance(body, str) or not body.strip():
        return None
    if role == 'user' and (body.lstrip().startswith(('<environment_context>', '<turn_aborted>', '<permissions instructions>',
                                                     '# AGENTS.md instructions', '<skill>', '<user_instructions>'))
                           or re.match(r'^\s*[:/!](cs|vcc)(?:\s|$)', body, re.I)):
        return None
    return role, body


def _entries(stream: BinaryIO, cursor: dict, session_id: str) -> Iterator[tuple[int, dict]]:
    # A legacy or paused cursor may be past the first session_meta. Only that
    # header identifies this file. Forks can contain additional parent headers.
    start = cursor['offset']
    if start and not cursor.get('seen_meta'):
        current = stream.tell()
        stream.seek(0)
        for line in stream:
            try:
                candidate = json.loads(line)
            except (ValueError, RecursionError):
                continue
            payload = candidate.get('payload') if isinstance(candidate, dict) else None
            if candidate.get('type') != 'session_meta' or not isinstance(payload, dict):
                continue
            if payload.get('id', session_id) != session_id:
                raise ValueError('transcript session mismatch')
            cursor['seen_meta'] = True
            break
        stream.seek(current)
    if 'seen_meta' in cursor:
        stream.seek(start)
    cursor.setdefault('seen_meta', False)
    for line in stream:
        if not line.endswith(b'\n'):
            break
        end = stream.tell()
        offset = end - len(line)
        cursor['offset'] = max(start, end)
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
            if end < start:
                stream.seek(start)
        if offset >= start:
            yield offset, entry


def _update_usage(memory: Memory, info: dict | None) -> None:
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


def sync_usage(memory: Memory, path: str | Path | None) -> None:
    """Read only token-count records while local recording is paused."""
    if not path or not Path(path).is_file():
        return
    try:
        with Path(path).open('rb') as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                payload = entry.get('payload') if isinstance(entry, dict) else None
                if not isinstance(payload, dict) or payload.get('type') != 'token_count':
                    continue
                _update_usage(memory, payload.get('info'))
    except OSError:
        return


def sync(memory: Memory, path: str | Path | None, session_id: str, *, paused: bool = False) -> None:
    if not path or not Path(path).is_file():
        return
    with Path(path).open('rb') as stream:
        stat = os.fstat(stream.fileno())
        identity = f'{stat.st_dev}:{stat.st_ino}'
        cursor = memory.meta.get('cursor', {})
        if not isinstance(cursor, dict):
            cursor = {}
        cursor.setdefault('offset', 0)
        if cursor.get('file') != identity or cursor['offset'] > stat.st_size:
            cursor = {'file': identity, 'offset': 0, 'turn': ''}
        cursor['path'] = str(Path(path).absolute())
        if paused:
            cursor['offset'] = stat.st_size
            cursor['turn'] = memory.meta.get('paused_turn', '')
            memory.meta['cursor'] = cursor
            return
        pending = None
        for offset, entry in _entries(stream, cursor, session_id):
            timestamp = entry.get('timestamp')
            payload = entry['payload']
            kind = payload.get('type')
            # Older rollouts put an unphased synthetic response immediately
            # before the compacted marker, sometimes across two sync calls.
            if pending and entry.get('type') != 'token_usage_record' and kind != 'token_count':
                if entry.get('type') != 'compacted':
                    memory.add(*pending)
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
            if kind == 'task_complete':
                memory.mark_turn_completed(payload.get('turn_id') or cursor.get('turn'))
                cursor['turn'] = ''
            if kind == 'token_count':
                _update_usage(memory, payload.get('info'))
            if entry.get('type') not in ('event_msg', 'response_item'):
                continue
            metadata = entry.get('metadata')
            if isinstance(metadata, dict) and metadata.get('compaction_output'):
                continue
            message = _message(payload)
            if not message:
                continue
            # Keep a missing turn ID distinguishable from an exact ID. The
            # handoff policy can then disclose that the count is an estimate
            # over assistant messages instead of claiming exact turns.
            turn = payload.get('turn_id') or cursor['turn'] or ''
            values = (*message, turn, timestamp if isinstance(timestamp, str) else '')
            if (message[0] == 'assistant' and entry['type'] == 'response_item'
                    and payload.get('phase') != 'final_answer'):
                pending = values
                pending_offset = offset
            else:
                memory.add(*values)
        if pending:
            if memory.meta.get('compacting'):
                # Re-read the candidate with its marker instead of indexing a partial result.
                cursor['offset'] = pending_offset
            else:
                memory.add(*pending)
        memory.meta['cursor'] = cursor
