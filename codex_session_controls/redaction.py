"""Best-effort masking for handoff evidence and assistant output, not the journal."""
from __future__ import annotations

import re
from typing import Any


# Bump when a change can invalidate already-derived keywords or saved replies.
REDACTION_VERSION = 2

_SECRET_PATTERNS = (
    re.compile(r"\b(?:sk|rk|pk|ghp|github_pat|xox[baprs]|AIza)[-_][A-Za-z0-9._-]{12,}\b", re.I),
    re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.I),
    # Include prefixed keys and quoted values with spaces or escaped quotes.
    # A legacy excerpt may end before the closing quote.
    re.compile(r'''(?<!\w)["']?(?:\w+_)?(?:password|passwd|secret|token|api[_ -]?key)["']?\s*[:=]\s*'''
               r'''(?:"(?:\\.|[^"\\\n])*(?:"|$)|'(?:\\.|[^'\\\n])*(?:'|$)|[^\s,;]+)''', re.I | re.M),
)


def has_current_redaction(material: dict) -> bool:
    # JSON true compares equal to 1 in Python but is not a version number.
    version = material.get("redaction_version")
    return type(version) is int and version == REDACTION_VERSION


def redact(value: str) -> str:
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub("[REDACTED]", value)
    return value


def redact_legacy_assistant(value: str) -> str:
    """Old journals inserted newlines between parts, even inside a field or value."""
    safe = redact(value)
    if '\n' not in value:
        return safe
    joined = value.replace('\n', '')
    # Real newlines can precede a split field. Joining every line would
    # erase the leading word boundary. Probe only a bounded prefix per line
    # to avoid rescanning an entire multiline response for each break.
    probe_size = 256
    start = 0
    for line in value.split('\n'):
        if start and line and len(line) < probe_size:
            prefix = joined[start:start + probe_size]
            for pattern in _SECRET_PATTERNS:
                match = pattern.match(prefix)
                if match and match.end() > len(line):
                    return '[REDACTED]'
        start += len(line)
    if safe != value and '[REDACTED]\n' in safe:
        return '[REDACTED]'
    masked = redact(joined)
    if masked != joined and masked != safe.replace('\n', ''):
        return masked if safe == value else '[REDACTED]'
    return safe


def redact_fields(value: Any, *, legacy: bool = False) -> Any:
    """Mask strings before JSON encoding, without modifying the source object."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_fields(item, legacy=legacy) for item in value]
    if isinstance(value, dict):
        if legacy and value.get('role') == 'assistant' and isinstance(value.get('text'), str):
            value = dict(value, text=redact_legacy_assistant(value['text']))
        return {key: redact_fields(item, legacy=legacy) for key, item in value.items()}
    return value
