"""Local Paseo agent binding, in-session reminders and independent launches."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

ROOT = Path(__file__).resolve().parent


def _agent_files(home: str | None, agent: str) -> list[Path]:
    if not home or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', agent):
        return []
    return list((Path(home) / 'agents').glob(f'*/{agent}.json'))


def _matches_session(data: dict, agent: str, session_id: str) -> bool:
    return (data.get('id') == agent and data.get('provider') == 'codex'
            and (data.get('runtimeInfo') or {}).get('sessionId') == session_id
            and (data.get('persistence') or {}).get('sessionId') == session_id)


def steer(session_id: str, prompt: str) -> str | None:
    """A missing or unverified running agent leaves the local Codex transport available."""
    home = os.getenv('PASEO_HOME')
    agent = os.getenv('PASEO_AGENT_ID', '')
    paths = _agent_files(home, agent)
    if len(paths) != 1:
        return None
    data = json.loads(paths[0].read_text(encoding='utf-8'))
    if data.get('lastStatus') != 'running' or not _matches_session(data, agent, session_id):
        return None
    subprocess.run(['paseo', 'send', agent, '--home', home, '--behavior', 'steer', '--no-wait',
                    '--prompt', prompt], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, check=True, timeout=6)
    return 'paseo'


def launch_source(session_id: str, cwd: Path) -> dict:
    """Missing metadata allows fallback. A conflicting binding blocks both backends."""
    workspace = os.getenv('PASEO_WORKSPACE_ID')
    if not workspace:
        return {}
    agent = os.getenv('PASEO_AGENT_ID', '')
    paths = _agent_files(os.getenv('PASEO_HOME'), agent)
    if not paths:
        return {}
    if len(paths) != 1:
        raise ValueError('ambiguous Paseo binding')
    data = json.loads(paths[0].read_bytes())
    if (data.get('workspaceId') != workspace or not _matches_session(data, agent, session_id)
            or not data.get('cwd') or Path(data['cwd']).resolve() != cwd):
        raise ValueError('Paseo session or workspace mismatch')
    runtime, config = data['runtimeInfo'], data.get('config') or {}
    return dict(source=agent, workspace=workspace, session=session_id,
                model=runtime.get('model') or config.get('model'),
                effort=runtime.get('thinkingOptionId') or config.get('thinkingOptionId'),
                mode=runtime.get('modeId') or config.get('modeId'))


def launch(job: dict, source: dict, *, probe: bool = False) -> str:
    cli, node = shutil.which('paseo'), shutil.which('node')
    if not source or not cli or not node:
        return 'unavailable'
    if not probe and not job.get('model'):
        return 'blocked'
    try:
        pid = json.loads((Path(os.environ['PASEO_HOME']) / 'paseo.pid').read_bytes())
        socket = Path(pid['ownerEndpoint'])
        if not socket.is_absolute() or not socket.is_socket():
            return 'unavailable'
        if socket.stat().st_uid != os.getuid():
            return 'blocked'
        request = dict(source, **job, probe=probe, cli=cli, socket=str(socket), server=pid['serverId'])
    except (OSError, KeyError, TypeError, ValueError):
        return 'unavailable'
    try:
        # Allow time to observe a cold provider's prompt_started receipt.
        # A timeout only ends observation. Never submit a second launch.
        result = subprocess.run([node, str(ROOT / 'paseo_launch.mjs')], input=json.dumps(request).encode(),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=15 if probe else 45, cwd=ROOT)
    except FileNotFoundError:
        return 'unavailable'
    except (subprocess.TimeoutExpired, OSError):
        return 'unknown'
    if result.returncode == 0:
        outcome = result.stdout.strip().decode('ascii', errors='replace')
        if outcome in ('unavailable', 'blocked', 'ready', 'created', 'sent', 'delivery_unknown'):
            return outcome
    return 'unknown'
