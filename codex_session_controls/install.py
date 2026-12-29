"""Install the Codex Session Controls hooks without clobbering other hooks."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
from typing import Any

from .lifecycle import EVENTS
from .state import codex_home, locked_file


def hooks_path(home: Path | None = None) -> Path:
    return (home or codex_home()) / "hooks.json"


def hook_command() -> str:
    hook = Path(__file__).resolve().with_name("hook.py")
    return shlex.join([sys.executable, str(hook)])


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"cannot parse {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"{path} must contain a JSON object")
    return value


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def _matches(handler: Any, command: str) -> bool:
    return isinstance(handler, dict) and handler.get("type") == "command" and handler.get("command") == command


def registered(home: Path | None = None) -> list[str]:
    hooks = _read(hooks_path(home)).get("hooks", {})
    if not isinstance(hooks, dict):
        raise RuntimeError("hooks.json 'hooks' must be an object")
    return [name for name in EVENTS if _contains(hooks.get(name, []))]


def _contains(groups: list) -> bool:
    command = hook_command()
    return any(_matches(handler, command) for group in groups if isinstance(group, dict)
               for handler in group.get("hooks", []))


def install(home: Path | None = None) -> tuple[Path, bool]:
    return _configure(hooks_path(home), True)


def uninstall(home: Path | None = None) -> tuple[Path, bool]:
    return _configure(hooks_path(home), False)


def _configure(path: Path, enabled: bool) -> tuple[Path, bool]:
    with locked_file(path):
        data = _read(path)
        hooks = data.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            raise RuntimeError("hooks.json 'hooks' must be an object")
        changed = False
        for name in EVENTS:
            groups = hooks.get(name, [])
            if not isinstance(groups, list):
                raise RuntimeError(f"hooks.json {name} must be an array")
            original = groups
            if name == "UserPromptSubmit":
                legacy = Path(__file__).resolve().parents[1] / "codex_vcc" / "hook.py"
                groups = _remove(groups, shlex.join([sys.executable, str(legacy)]))
            if enabled and not _contains(groups):
                groups = [*groups, {"hooks": [{"type": "command", "command": hook_command()}]}]
            elif not enabled:
                groups = _remove(groups, hook_command())
            if groups == original:
                continue
            changed = True
            if groups:
                hooks[name] = groups
            else:
                del hooks[name]
        if changed:
            _write(path, data)
        return path, changed


def _remove(groups: list, command: str) -> list:
    kept = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list) or not group["hooks"]:
            kept.append(group)
            continue
        handlers = [item for item in group["hooks"] if not _matches(item, command)]
        if handlers:
            kept.append(dict(group, hooks=handlers))
    return kept
