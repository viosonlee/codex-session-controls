"""Command-line entrypoint for Codex Session Controls."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import sqlite3
import sys

from . import __version__
from .commands import CommandError, execute_command
from .archive import archive_sync
from .install import install, uninstall
from .memory import journal
from .state import load_state, locked_file, session_controls_home, session_path
from .transcript import find_rollout, sync


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codex-session-controls", description="Per-session controls for Codex")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("install", help="merge the session-controls hook into Codex hooks.json")
    sub.add_parser("uninstall", help="remove only the session-controls hook from hooks.json")
    status = sub.add_parser("status", help="show a session state file")
    status.add_argument("session_id", nargs='?', default=os.getenv('CODEX_THREAD_ID'))
    current = sub.add_parser("current", help="run a command in CODEX_THREAD_ID")
    current.add_argument('args', nargs=argparse.REMAINDER)
    sub.add_parser('doctor', help='inspect hook registration and local storage')
    sub.add_parser('benchmark', help='run a synthetic retrieval benchmark')
    mcp = sub.add_parser('mcp', help='serve read-only history tools over MCP stdio')
    mcp.add_argument('session_id', nargs='?', default=os.getenv('CODEX_THREAD_ID'))
    index = sub.add_parser('sync', help='index local history for a client without hooks')
    index.add_argument('session_id', nargs='?', default=os.getenv('CODEX_THREAD_ID'))
    index.add_argument('--transcript', type=Path)
    defaults = sub.add_parser('default', help='show or update defaults for new sessions')
    defaults.add_argument('args', nargs=argparse.REMAINDER)
    command = sub.add_parser("command", help="execute the same command used by :cs")
    command.add_argument("session_id")
    command.add_argument("args", nargs=argparse.REMAINDER)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "install":
        path, changed = install()
        print(f"{'installed' if changed else 'already installed'}: {path}")
        if changed:
            print("Review/trust the hook in Codex with /hooks before using :cs.")
        return 0
    if args.command == "uninstall":
        path, changed = uninstall()
        print(f"{'removed' if changed else 'not installed'}: {path}")
        return 0
    sid = getattr(args, 'session_id', os.getenv('CODEX_THREAD_ID'))
    tokens = getattr(args, 'args', [])
    if args.command in ('default', 'doctor', 'benchmark'):
        sid = sid or 'global'
        tokens = [args.command, *tokens]
    if not sid:
        parser.error('missing CODEX_THREAD_ID, use command SESSION_ID ...')
    try:
        if args.command == 'mcp':
            from .mcp import serve
            return serve(sid, session_controls_home())
        if args.command == 'status':
            print(load_state(sid, session_controls_home()).to_dict())
        elif args.command == 'sync':
            root = session_controls_home()
            with locked_file(session_path(sid, root)):
                state = load_state(sid, root)
                if state.compression.mode == 'native':
                    raise ValueError('session controls paused, use on first')
                path = args.transcript or find_rollout(sid)
                if path is None:
                    raise ValueError('specify a unique rollout with --transcript PATH')
                if not path.is_file():
                    raise ValueError('missing transcript file')
                with journal(sid, root) as memory:
                    if memory.meta.get('last_event') == 'SessionEnd':
                        memory.meta['storage_active'] = True
                    memory.meta['archive_enabled'] = bool(state.archive.enabled)
                    sync(memory, path, sid, handoff=state.handoff)
                    if memory.meta['archive_enabled']:
                        archive_sync(memory, root, sid)
                    memory.checkpoint(state.compression)
            print(execute_command(sid, 'recall stats', root))
        else:
            line = tokens[0] if len(tokens) == 1 else shlex.join(tokens)
            print(execute_command(sid, line, session_controls_home()))
        return 0
    except (CommandError, ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"codex-session-controls: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
