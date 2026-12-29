"""Standalone Codex command hook. Keep ordinary turns running on local errors."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codex_session_controls.commands import CommandError, execute_command, parse_command
from codex_session_controls.lifecycle import EVENTS, handle
from codex_session_controls.state import record_hook_failure, session_controls_home


def dispatch(event: dict) -> dict:
    name = event.get('hook_event_name')
    if name not in EVENTS:
        return {}
    args = parse_command(str(event.get('prompt') or '')) if name == 'UserPromptSubmit' else None
    sid = str(event.get('session_id') or '').strip()
    try:
        if not sid:
            raise ValueError('missing Codex session id')
        if args is None:
            return handle(dict(event, session_id=sid), session_controls_home())
        message = execute_command(sid, args, session_controls_home(), cwd=Path(event.get('cwd') or Path.cwd()),
                                  transcript_path=event.get('transcript_path'))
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
