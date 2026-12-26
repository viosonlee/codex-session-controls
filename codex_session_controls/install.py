"""Install the Codex Session Controls UserPromptSubmit hook without clobbering other hooks."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
from typing import Any

from .state import codex_home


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


def _is_ours(handler: Any) -> bool:
    return isinstance(handler, dict) and handler.get("type") == "command" and str(handler.get("command", "")) == hook_command()


def install(home: Path | None = None) -> tuple[Path, bool]:
    path = hooks_path(home)
    data = _read(path)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise RuntimeError("hooks.json 'hooks' must be an object")
    groups = hooks.setdefault("UserPromptSubmit", [])
    if not isinstance(groups, list):
        raise RuntimeError("hooks.json UserPromptSubmit must be an array")
    for group in groups:
        handlers = group.get("hooks", []) if isinstance(group, dict) else []
        if any(_is_ours(item) for item in handlers):
            return path, False
    groups.append({"hooks": [{"type": "command", "command": hook_command(), "statusMessage": "Applying session-controls command"}]})
    _write(path, data)
    return path, True


def uninstall(home: Path | None = None) -> tuple[Path, bool]:
    path = hooks_path(home)
    if not path.exists():
        return path, False
    data = _read(path)
    hooks = data.get("hooks", {})
    groups = hooks.get("UserPromptSubmit", []) if isinstance(hooks, dict) else []
    changed = False
    kept_groups = []
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            kept_groups.append(group)
            continue
        handlers = group.get("hooks", [])
        if not isinstance(handlers, list):
            kept_groups.append(group)
            continue
        kept = [handler for handler in handlers if not _is_ours(handler)]
        changed = changed or len(kept) != len(handlers)
        if kept:
            updated = dict(group)
            updated["hooks"] = kept
            kept_groups.append(updated)
        elif handlers:
            changed = True
    if changed:
        hooks["UserPromptSubmit"] = kept_groups
        if not kept_groups:
            hooks.pop("UserPromptSubmit", None)
        _write(path, data)
    return path, changed
