"""Native launches use a fresh CLI. No hook pipes or source thread ids survive."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def environment() -> dict:
    return {k: v for k, v in os.environ.items() if not k.startswith('PASEO_') and k not in (
        'CODEX_SESSION_ID', 'CODEX_THREAD_ID', 'CODEX_TOOL_CALL_ID', 'CODEX_INTERNAL_ORIGINATOR_OVERRIDE')}


def command(job: dict) -> list[str]:
    args = ['codex']
    if job['prompt']:
        args += ['exec', '--json']
    args += ['--cd', job['cwd'], '--sandbox', job['sandbox']]
    if job['model']:
        args += ['--model', job['model']]
    if job['effort']:
        args += ['-c', 'model_reasoning_effort=' + json.dumps(job['effort'])]
    if job['prompt']:
        return [*args, '-']
    # A blank interactive session needs a real terminal. Never issue a placeholder turn.
    if os.getenv('TMUX') and shutil.which('tmux'):
        return ['tmux', 'new-window', '-c', job['cwd'], *args]
    if os.getenv('DISPLAY') or os.getenv('WAYLAND_DISPLAY'):
        for terminal, flag in (('gnome-terminal', '--'), ('xfce4-terminal', '-x'),
                               ('konsole', '-e'), ('xterm', '-e')):
            if shutil.which(terminal):
                return [terminal, flag, *args]
    return []


def start(job: dict) -> str:
    if not shutil.which('codex'):
        return 'unavailable'
    args = command(job)
    if not args:
        return 'no_terminal'
    # A separate reader drains JSON events through turn completion even after Stop exits.
    worker = [sys.executable, '-I', '-B', str(Path(__file__).resolve())]
    env = dict(environment(), CODEX_SESSION_CONTROLS_LAUNCH_DEPTH=str(job['depth']))
    try:
        child = subprocess.Popen(worker, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True, env=env)
    except OSError:
        return 'unavailable'
    try:
        with child.stdin:
            child.stdin.write(json.dumps(job).encode())
    except OSError:
        return 'unknown'
    return 'queued'


def monitor(job: dict, report) -> None:
    args = command(job)
    if not args:
        report('no_terminal')
        return
    if not job['prompt']:
        with subprocess.Popen(args, stdin=subprocess.DEVNULL) as process:
            try:
                result = process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                result = None
            report('terminal_requested' if not result else 'failed')
        return
    target = None
    done = False
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        with process.stdin:
            process.stdin.write(job['prompt'].encode('utf-8'))
        for line in process.stdout:
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            if event.get('type') == 'thread.started' and not target:
                sid = event.get('thread_id')
                if isinstance(sid, str) and re.fullmatch(r'[a-zA-Z0-9._-]{1,128}', sid):
                    target = sid
                    report('running', target)
            elif event.get('type') == 'turn.completed':
                done = True
        code = process.wait()
    report('completed' if done and not code else 'failed', target)


def main() -> None:
    from codex_session_controls.launcher import save_result
    job = json.load(sys.stdin.buffer)

    def report(status, target=None):
        save_result(job, 'native', status, target)

    try:
        monitor(job, report)
    except (OSError, ValueError, subprocess.SubprocessError):
        report('unknown')


if __name__ == '__main__':
    main()
