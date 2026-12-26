"""Command-line entrypoint for Codex Session Controls."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

from .commands import CommandError, execute_command
from .install import install, uninstall
from .state import load_state, session_controls_home


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codex-session-controls", description="Per-session controls for Codex")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("install", help="merge the session-controls hook into Codex hooks.json")
    sub.add_parser("uninstall", help="remove only the session-controls hook from hooks.json")
    status = sub.add_parser("status", help="show a session state file")
    status.add_argument("session_id")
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
    if args.command == "status":
        print(load_state(args.session_id, session_controls_home()).to_dict())
        return 0
    if args.command == "command":
        try:
            print(execute_command(args.session_id, " ".join(args.args), session_controls_home()))
        except (CommandError, ValueError, OSError) as exc:
            print(f"codex-session-controls: {exc}", file=sys.stderr)
            return 2
        return 0
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
