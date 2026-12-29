"""Small read-only MCP stdio adapter for the history query layer.

The adapter deliberately exposes only history reads.  It delegates parsing,
pagination, source verification, redaction and cross-session authorization to
``history_query.run`` so MCP and the CLI cannot drift into separate policy
implementations.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any, BinaryIO

from . import __version__
from .history_query import run

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "codex-session-controls-history", "version": __version__}


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
        **({"required": required} if required else {}),
    }


TOOLS = [
    {
        "name": "history_ask",
        "description": "Find verified historical evidence for a question.",
        "inputSchema": _schema({"question": {"type": "string"},
                                 "limit": {"type": "integer", "minimum": 1, "maximum": 25},
                                 "session": {"type": "string"}}, ["question"]),
    },
    {
        "name": "history_search",
        "description": "Search verified historical event text with paging.",
        "inputSchema": _schema({"query": {"type": "string"},
                                 "cursor": {"type": "integer", "minimum": 0},
                                 "limit": {"type": "integer", "minimum": 1, "maximum": 25},
                                 "session": {"type": "string"}}, ["query"]),
    },
    {
        "name": "history_show",
        "description": "Read one verified historical event by reference and page.",
        "inputSchema": _schema({"id": {"type": ["integer", "string"]},
                                 "cursor": {"type": "integer", "minimum": 0},
                                 "limit": {"type": "integer", "minimum": 1, "maximum": 8000},
                                 "session": {"type": "string"}}, ["id"]),
    },
    {
        "name": "history_range",
        "description": "Read a bounded event range from one session.",
        "inputSchema": _schema({"first": {"type": ["integer", "string"]},
                                 "last": {"type": ["integer", "string"]},
                                 "cursor": {"type": "integer", "minimum": 0},
                                 "limit": {"type": "integer", "minimum": 1, "maximum": 25},
                                 "session": {"type": "string"}}, ["first", "last"]),
    },
    {
        "name": "history_files",
        "description": "List file operations evidenced by historical tool calls.",
        "inputSchema": _schema({"path": {"type": "string"},
                                 "cursor": {"type": "integer", "minimum": 0},
                                 "limit": {"type": "integer", "minimum": 1, "maximum": 25},
                                 "session": {"type": "string"}}),
    },
    {
        "name": "history_tools",
        "description": "List historical tool calls and results.",
        "inputSchema": _schema({"cursor": {"type": "integer", "minimum": 0},
                                 "limit": {"type": "integer", "minimum": 1, "maximum": 25},
                                 "session": {"type": "string"}}),
    },
    {
        "name": "history_errors",
        "description": "List historical tool results with verified failure evidence.",
        "inputSchema": _schema({"cursor": {"type": "integer", "minimum": 0},
                                 "limit": {"type": "integer", "minimum": 1, "maximum": 25},
                                 "session": {"type": "string"}}),
    },
    {
        "name": "history_stats",
        "description": "Report indexed history coverage and source quality.",
        "inputSchema": _schema({"session": {"type": "string"}}),
    },
    {
        "name": "history_sessions",
        "description": "List the current session and explicitly authorized sources.",
        "inputSchema": _schema({}),
    },
]

_TOOL_NAMES = {item["name"] for item in TOOLS}


def _integer(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def _arguments(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("tool arguments must be an object")
    return value


def _option(args: dict[str, Any], name: str, *, maximum: int) -> int | None:
    value = args.get(name)
    if value is None:
        return None
    number = _integer(value, name)
    if number < 0 or number > maximum or (name == "limit" and number == 0):
        raise ValueError(f"{name} is out of range")
    return number


def _append_options(parts: list[str], args: dict[str, Any], *, selected: str | None = None,
                    show: bool = False) -> None:
    cursor = _option(args, "cursor", maximum=2**63 - 1)
    limit = _option(args, "limit", maximum=8000 if show else 25)
    if cursor is not None:
        parts.extend(("--cursor", str(cursor)))
    if limit is not None:
        parts.extend(("--limit", str(limit)))
    if selected is not None:
        parts.extend(("--session", selected))


def _command(name: str, args: dict[str, Any]) -> list[str]:
    session = args.get("session")
    if session is not None and (not isinstance(session, str) or not session):
        raise ValueError("session must be a non-empty string")
    if name == "history_ask":
        question = args.get("question")
        if not isinstance(question, str) or not question.strip():
            raise ValueError("question must be a non-empty string")
        parts = ["ask", question]
        _append_options(parts, args, selected=session)
        return parts
    if name == "history_search":
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        parts = ["search", query]
        _append_options(parts, args, selected=session)
        return parts
    if name == "history_show":
        value = args.get("id")
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            raise ValueError("id must be an integer or session reference")
        parts = ["show", str(value)]
        _append_options(parts, args, selected=session, show=True)
        return parts
    if name == "history_range":
        first, last = args.get("first"), args.get("last")
        if not isinstance(first, (str, int)) or isinstance(first, bool):
            raise ValueError("first must be an integer or session reference")
        if not isinstance(last, (str, int)) or isinstance(last, bool):
            raise ValueError("last must be an integer or session reference")
        parts = ["range", str(first), str(last)]
        _append_options(parts, args, selected=session)
        return parts
    actions = {
        "history_files": "files", "history_tools": "tools", "history_errors": "errors",
        "history_stats": "stats", "history_sessions": "sessions",
    }
    parts = [actions[name]]
    if name == "history_files" and "path" in args:
        if not isinstance(args["path"], str):
            raise ValueError("path must be a string")
        parts = ["file", args["path"]]
    if name not in {"history_stats", "history_sessions"}:
        _append_options(parts, args, selected=session)
    elif session is not None and name == "history_stats":
        parts.extend(("--session", session))
    return parts


def _text_result(value: Any) -> dict[str, Any]:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return {"content": [{"type": "text", "text": text}], "structuredContent": value}


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def handle_request(request: dict[str, Any], session_id: str, root: Path,
                   cwd: Path | None = None) -> dict[str, Any] | None:
    """Handle one JSON-RPC request.  Notifications return ``None``."""
    if not isinstance(request, dict):
        raise ValueError("request must be an object")
    request_id = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}
    if not isinstance(method, str) or not isinstance(params, dict):
        if request_id is None:
            return None
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32600, "message": "invalid request"}}
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method != "tools/call":
        if request_id is None:
            return None
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32601, "message": f"method not found: {method}"}}
    if request_id is None:
        return None
    name = params.get("name")
    if name not in _TOOL_NAMES:
        return {"jsonrpc": "2.0", "id": request_id,
                "result": _tool_error(f"unknown read-only history tool: {name}")}
    try:
        command = _command(name, _arguments(params.get("arguments")))
        value = json.loads(run(session_id, command, root, cwd or Path.cwd()))
        return {"jsonrpc": "2.0", "id": request_id, "result": _text_result(value)}
    except (ValueError, TypeError, OSError, json.JSONDecodeError) as exc:
        return {"jsonrpc": "2.0", "id": request_id, "result": _tool_error(str(exc))}


def _read_message(stream: BinaryIO) -> tuple[dict[str, Any], bool] | None:
    first = stream.readline()
    if not first:
        return None
    framed = first.lower().startswith(b"content-length:")
    if framed:
        try:
            length = int(first.split(b":", 1)[1].strip())
        except (ValueError, IndexError):
            raise ValueError("invalid Content-Length")
        while True:
            header = stream.readline()
            if not header or header in (b"\r\n", b"\n"):
                break
        body = stream.read(length)
    else:
        body = first
    value = json.loads(body)
    return (value, framed) if isinstance(value, dict) else None


def _write_message(stream: BinaryIO, value: dict[str, Any], framed: bool) -> None:
    body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framed:
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def serve(session_id: str, root: Path, *, reader: BinaryIO | None = None,
          writer: BinaryIO | None = None, cwd: Path | None = None) -> int:
    """Reply using the request's framing until stdin closes."""
    source = reader or sys.stdin.buffer
    target = writer or sys.stdout.buffer
    while True:
        message = _read_message(source)
        if message is None:
            return 0
        request, framed = message
        try:
            response = handle_request(request, session_id, root, cwd)
        except (ValueError, TypeError, OSError, json.JSONDecodeError) as exc:
            response = {"jsonrpc": "2.0", "id": request.get("id"),
                        "error": {"code": -32600, "message": str(exc)}}
        if response is not None:
            _write_message(target, response, framed)
