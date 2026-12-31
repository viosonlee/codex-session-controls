"""Standalone Codex command hook. Keep ordinary turns running on local errors."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shlex
import sqlite3
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codex_session_controls.commands import CommandError, execute_command, parse_command
from codex_session_controls.lifecycle import EVENTS, handle
from codex_session_controls.state import record_hook_failure, session_controls_home


def _history_consent(prompt: str) -> tuple[str, str] | None:
    """Only a standalone instruction in the live user prompt can change access."""
    source = r'[ \t]*([A-Za-z0-9][A-Za-z0-9._-]*)[ \t]*'
    for action, pattern in (
        ('grant', rf'(?:我|请)?授权当前会话(?:读取|访问)(?:旧)?会话{source}的历史(?:记录)?'),
        ('revoke', rf'请?撤销当前会话对(?:旧)?会话{source}的历史授权'),
    ):
        match = re.fullmatch(pattern + r'[。！!]?', prompt.strip())
        if match:
            return action, match[1]
    return None


def dispatch(event: dict) -> dict:
    name = event.get('hook_event_name')
    if name not in EVENTS:
        return {}
    prompt = str(event.get('prompt') or '') if name == 'UserPromptSubmit' else ''
    args = parse_command(prompt)
    if args and (new := re.fullmatch(r'new\s+(.+)', args, re.I | re.S)):
        # The composer contains plain text, including quotes, code and newlines.
        task = new[1]
        if _history_consent(task):
            return {'decision': 'block', 'reason': '[cs] change history access in the target session'}
        args = shlex.join(['new', task])
    consent = _history_consent(prompt) if prompt and args is None else None
    if consent:
        action, source = consent
        args = f'history {action} {source}'
    sid = str(event.get('session_id') or '').strip()
    try:
        if not sid:
            raise ValueError('missing Codex session id')
        if args is None:
            return handle(dict(event, session_id=sid), session_controls_home())
        message = execute_command(sid, args, session_controls_home(), cwd=Path(event.get('cwd') or Path.cwd()),
                                  transcript_path=event.get('transcript_path'), model=event.get('model'),
                                  effort=event.get('effort') or event.get('reasoning_effort'),
                                  turn_id=event.get('turn_id') or '')
        if consent:
            if action == 'grant':
                message = (f'已授权当前会话读取会话 {source} 的已索引历史及后续追加记录。'
                           f'可发送「撤销当前会话对会话 {source} 的历史授权」。')
            else:
                message = f'当前会话对会话 {source} 的历史授权已撤销。已复制的内容仍会保留。'
    except (CommandError, ValueError, TypeError, AttributeError, OverflowError, OSError, RuntimeError, sqlite3.Error) as exc:
        if args is None:
            # A journal error may have rolled back all metadata for this event.
            # Never put tool input, exception messages or transcript data in diagnostics.
            category = type(exc).__name__
            print(f'[cs] {name}: {category}', file=sys.stderr)
            try:
                record_hook_failure(sid, session_controls_home(), name, category)
            except (OSError, ValueError):
                pass
            return {}
        message = f'error: {exc}'
    return {'decision': 'block', 'reason': f'[cs] {message}'}


def main() -> int:
    try:
        event = json.loads(sys.stdin.buffer.read())
    except (ValueError, RecursionError):
        event = None
    print(json.dumps(dispatch(event) if isinstance(event, dict) else {}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
