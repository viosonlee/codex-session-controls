"""Codex command hook entrypoint.

Codex executes this file as a standalone Python process, so bootstrap the
repository root before importing the package.
"""
from __future__ import annotations

import sys


def main() -> int:
    # Ordinary prompts exit before importing JSON or command handling code.
    raw = sys.stdin.buffer.read()
    lowered = raw.lower()
    if not any(marker in lowered for marker in (b":cs", b"/cs", b"!cs", b":vcc", b"/vcc", b"!vcc")):
        print("{}")
        return 0

    import json
    import re
    from pathlib import Path

    if __package__ in {None, ""}:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    from codex_session_controls.commands import CommandError, execute_command, parse_command
    from codex_session_controls.state import session_controls_home

    try:
        event = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, TypeError):
        print("{}")
        return 0
    if not isinstance(event, dict) or event.get("hook_event_name") != "UserPromptSubmit":
        print("{}")
        return 0
    prompt = str(event.get("prompt") or "")
    argline = parse_command(prompt)
    if argline is None:
        print("{}")
        return 0
    session_id = str(event.get("session_id") or "").strip()
    if not session_id:
        print(json.dumps({"decision": "block", "reason": "[cs] missing Codex session id"}))
        return 0
    try:
        message = execute_command(session_id, argline, session_controls_home())
    except (CommandError, ValueError, OSError) as exc:
        message = f"error: {exc}"
    print(json.dumps({"decision": "block", "reason": f"[cs] {message}"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
