"""Read complete new JSONL records from the Codex rollout, when available."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

from .memory import Memory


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


def sync(memory: Memory, path: str | None, session_id: str, *, paused: bool = False) -> None:
    if not path or not Path(path).is_file():
        return
    with Path(path).open('rb') as stream:
        stat = os.fstat(stream.fileno())
        identity = f'{stat.st_dev}:{stat.st_ino}'
        cursor = memory.meta.get('cursor', {})
        if cursor.get('file') != identity or cursor['offset'] > stat.st_size:
            cursor = {'file': identity, 'offset': 0, 'turn': ''}
        if paused:
            cursor['offset'] = stat.st_size
            memory.meta['cursor'] = cursor
            return
        stream.seek(cursor['offset'])
        pending = None
        for line in stream:
            if not line.endswith(b'\n'):
                break
            offset = cursor['offset']
            cursor['offset'] += len(line)
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(entry, dict) or not isinstance(entry.get('payload'), dict):
                continue
            # Local compaction can emit a synthetic assistant response immediately
            # before the compacted marker. It is not a user-facing reply.
            payload = entry['payload']
            if pending and entry.get('type') != 'token_usage_record' and payload.get('type') != 'token_count':
                if entry.get('type') != 'compacted':
                    memory.add(*pending)
                pending = None
            if entry.get('type') == 'session_meta' and payload.get('id', session_id) != session_id:
                raise ValueError('transcript session mismatch')
            kind = payload.get('type')
            if kind == 'task_started' or entry.get('type') == 'turn_context':
                cursor['turn'] = payload.get('turn_id') or ''
            if kind == 'token_count':
                info = payload.get('info')
                if isinstance(info, dict):
                    usage = info.get('last_token_usage')
                    used = usage.get('total_tokens') if isinstance(usage, dict) else None
                    window = info.get('model_context_window')
                    if isinstance(used, int) and isinstance(window, int) and window > 0:
                        memory.meta.update(percent=100 * used // window, remaining=max(0, window-used))
            if entry.get('type') not in ('event_msg', 'response_item'):
                continue
            message = _message(payload)
            if message:
                turn = payload.get('turn_id') or cursor['turn'] or f'offset-{offset}'
                timestamp = entry.get('timestamp')
                values = (*message, turn, timestamp if isinstance(timestamp, str) else '')
                if message[0] == 'assistant':
                    pending = values
                else:
                    memory.add(*values)
        if pending:
            memory.add(*pending)
        memory.meta['cursor'] = cursor
