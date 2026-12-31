"""Persistent per-Codex-session settings."""
from __future__ import annotations
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Any, Callable, Iterator
try:
    import fcntl
except ImportError:
    fcntl = None

from .redaction import redact

SCHEMA = 5
DEFAULT_KEEP = 20
DEFAULT_REPLIES = 75
DEFAULT_CONTEXT = 80
DEFAULT_RULE_LIMIT = 10
DEFAULT_HANDOFF_TOKEN_THRESHOLD = 250_000
DEFAULT_HANDOFF_TURN_THRESHOLD = 90
DEFAULT_HANDOFF_RESERVE_TOKENS = 12_000
DEFAULT_HANDOFF_RESERVE_TURNS = 1
DEFAULT_HANDOFF_MAX_ATTEMPTS = 1
DEFAULT_HANDOFF_REQUEST_THRESHOLD = 100
DEFAULT_HANDOFF_RESERVE_REQUESTS = 10
PIRTEN_MAX_ATTEMPTS = 16


def normalize_model_prefixes(value: object) -> list[str] | None:
    """Validate the whole rule. Only an empty list clears it."""
    if not isinstance(value, list):
        return None
    for prefix in value:
        if (not isinstance(prefix, str) or not prefix or not prefix.isprintable()
                or any(ch.isspace() for ch in prefix) or redact(prefix) != prefix):
            return None
    return list(dict.fromkeys(value))


def matching_model_prefixes(model: object, prefixes: list[str]) -> list[str]:
    """Use the same case-sensitive model rule for all automatic actions."""
    if not isinstance(model, str) or not model.isprintable() or not model.strip():
        return []
    return [prefix for prefix in prefixes if model.startswith(prefix)]


@dataclass
class Compression:
    mode: str = "hybrid"
    reply_threshold: int = DEFAULT_REPLIES
    keep_replies: int = DEFAULT_KEEP
    context_percent: int = DEFAULT_CONTEXT


@dataclass
class HandoffPolicy:
    """Policy for producing one final, copyable session handoff."""

    enabled: bool = False
    token_threshold: int = DEFAULT_HANDOFF_TOKEN_THRESHOLD
    turn_threshold: int = DEFAULT_HANDOFF_TURN_THRESHOLD
    reserve_tokens: int = DEFAULT_HANDOFF_RESERVE_TOKENS
    reserve_turns: int = DEFAULT_HANDOFF_RESERVE_TURNS
    max_attempts: int = DEFAULT_HANDOFF_MAX_ATTEMPTS
    request_threshold: int = DEFAULT_HANDOFF_REQUEST_THRESHOLD
    reserve_requests: int = DEFAULT_HANDOFF_RESERVE_REQUESTS
    # An explicit handoff on/off overrides the model rule for this session.
    mode: str = "auto"
    model_prefixes: list[str] = field(default_factory=list)
    # Sending a handoff to another model turn is a separate opt-in on upgrades.
    auto_launch: str = "off"
    launch_mode: str = "auto"
    counts: str = "reply"

    @property
    def model_prefix(self) -> str:
        """Keep the original single-prefix status format."""
        return ",".join(self.model_prefixes)

    def reserve_error(self) -> str | None:
        errors = []
        if self.reserve_turns >= self.turn_threshold:
            errors.append('reserve-turns must be less than turn')
        if self.reserve_tokens >= self.token_threshold:
            errors.append('reserve-tokens must be less than token')
        if self.reserve_requests >= self.request_threshold:
            errors.append('reserve-requests must be less than request')
        if errors:
            return ', '.join(errors) + '. Correct with :cs handoff config before :cs handoff on'
        return None

    def token_cutoff(self, window: int | None) -> int:
        limit = self.token_threshold
        if isinstance(window, int) and window > 0:
            limit = min(limit, window)
        return max(1, limit - self.reserve_tokens)

    @property
    def turn_cutoff(self) -> int:
        return max(1, self.turn_threshold - self.reserve_turns)

    @property
    def request_cutoff(self) -> int:
        return max(1, self.request_threshold - self.reserve_requests)


@dataclass
class ArchivePolicy:
    """Optional, redacted copies of verified history events."""

    enabled: bool = False


@dataclass
class PirtenPolicy:
    mode: str = "auto"
    max_attempts: int = PIRTEN_MAX_ATTEMPTS
    include_subagents: bool = True
    block_subagents: bool = True

    @classmethod
    def from_dict(cls, raw: object) -> PirtenPolicy:
        if not isinstance(raw, dict):
            return cls()
        mode = raw.get("mode", "auto")
        attempts = raw.get("max_attempts", PIRTEN_MAX_ATTEMPTS)
        if type(attempts) is not int:
            attempts = 0
        return cls(
            mode=mode if mode in ("auto", "on", "off") else "off",
            max_attempts=max(0, min(attempts, PIRTEN_MAX_ATTEMPTS)),
            include_subagents=raw.get("include_subagents", True) is True,
            block_subagents=raw.get("block_subagents", True) is True,
        )

    def limit(self, root: Path, *, child: bool = False) -> int:
        enabled = os.getenv("CODEX_SESSION_CONTROLS_PIRTEN", "1").strip().lower()
        if (enabled not in ("1", "on", "true", "yes") or self.mode == "off"
                or child and not self.include_subagents or (root / "pirten.off").exists()):
            return 0
        try:
            ceiling = int(os.getenv("CODEX_SESSION_CONTROLS_PIRTEN_MAX", PIRTEN_MAX_ATTEMPTS))
        except ValueError:
            return 0
        return max(0, min(ceiling, self.max_attempts, PIRTEN_MAX_ATTEMPTS))

@dataclass
class Rule:
    id: int
    text: str
    created_at: str
    updated_at: str

@dataclass
class SessionState:
    schema: int = SCHEMA
    session_id: str = ""
    updated_at: str = ""
    compression: Compression = field(default_factory=Compression)
    handoff: HandoffPolicy = field(default_factory=HandoffPolicy)
    archive: ArchivePolicy = field(default_factory=ArchivePolicy)
    recall: bool = True
    rules: list[Rule] = field(default_factory=list)
    recall_mode: str = "auto"
    scope: str = "session"
    fidelity: bool = False
    fidelity_pending: bool = False
    pirten: PirtenPolicy = field(default_factory=PirtenPolicy)
    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["schema"] = SCHEMA
        return value

def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()

def codex_home(environ: dict[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    return Path(env.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()

def session_controls_home(environ: dict[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    explicit = env.get("CODEX_SESSION_CONTROLS_HOME") or env.get("VCC_HOME")
    if explicit:
        return Path(explicit).expanduser()
    home = codex_home(env)
    current = home / "session-controls"
    legacy = home / "vcc"
    return legacy if legacy.exists() and not current.exists() else current


# Kept for compatibility with early local builds.
def vcc_home(environ: dict[str, str] | None = None) -> Path:
    return session_controls_home(environ)

def _safe_session_id(session_id: str) -> str:
    value = "".join(ch for ch in session_id if ch.isalnum() or ch in "._-")
    if not value or value != session_id or value in {".", ".."}:
        raise ValueError("invalid Codex session id")
    return value

def session_path(session_id: str, root: Path | None = None) -> Path:
    return (root or session_controls_home()) / "sessions" / f"{_safe_session_id(session_id)}.json"


def record_hook_failure(session_id: str, root: Path, event: str, category: str) -> None:
    path = root / 'diagnostics' / session_path(session_id, root).name
    _atomic_write(path, dict(event=event, category=category, at=utc_now()))


def last_hook_failure(session_id: str, root: Path) -> dict | None:
    return _read_json(root / 'diagnostics' / session_path(session_id, root).name)


def defaults_path(root: Path | None = None) -> Path:
    return (root or session_controls_home()) / "defaults.json"

def _default_dict() -> dict[str, Any]:
    return SessionState().to_dict()

def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    return value if isinstance(value, dict) else None

def _positive_int(value: Any, default_value: int) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default_value
    return result if result > 0 else default_value

def _nonnegative_int(value: Any, default_value: int) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default_value
    return result if result >= 0 else default_value


def _bool(value: Any, default_value: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "on", "1"}:
            return True
        if lowered in {"false", "no", "off", "0"}:
            return False
    return default_value


def _percent(value: Any, default_value: int) -> int:
    return min(_positive_int(value, default_value), 100)

def _normalize(raw: dict[str, Any], session_id: str, *, defaults: bool = False) -> SessionState:
    compression_raw = raw.get("compression")
    if not isinstance(compression_raw, dict):
        compression_raw = {}
    mode = compression_raw.get("mode", "native")
    if mode not in ("native", "replies", "context", "hybrid"):
        mode = "native"
    compression = Compression(
        mode=mode,
        reply_threshold=_positive_int(compression_raw.get("reply_threshold"), DEFAULT_REPLIES),
        keep_replies=_nonnegative_int(compression_raw.get("keep_replies"), DEFAULT_KEEP),
        context_percent=_percent(compression_raw.get("context_percent"), DEFAULT_CONTEXT),
    )
    handoff_raw = raw.get("handoff")
    if not isinstance(handoff_raw, dict):
        handoff_raw = {}
    handoff_enabled = _bool(handoff_raw.get("enabled"), False)
    raw_schema = _positive_int(raw.get('schema'), 0)
    if raw_schema < 4:
        handoff_enabled = False
    handoff_mode = handoff_raw.get("mode")
    if handoff_mode not in ("auto", "manual"):
        # Legacy session files cannot distinguish a deliberate off from the
        # old default. Preserve both switch positions. A defaults file with
        # the old built-in off value still lets new sessions follow the model.
        handoff_mode = "auto" if defaults and not handoff_enabled else "manual"
    raw_prefixes = handoff_raw.get("model_prefixes")
    if "model_prefixes" not in handoff_raw:
        # A comma in a previously saved single prefix was literal.
        legacy = handoff_raw.get("model_prefix")
        raw_prefixes = [legacy] if legacy else []
    model_prefixes = normalize_model_prefixes(raw_prefixes) or []
    if handoff_mode == "auto" and (defaults or not model_prefixes):
        # A cached match is only meaningful within a session with a configured rule.
        handoff_enabled = False
    handoff = HandoffPolicy(
        enabled=handoff_enabled,
        mode=handoff_mode,
        model_prefixes=model_prefixes,
        auto_launch=handoff_raw.get("auto_launch") if handoff_raw.get("auto_launch") in ("auto", "on") else "off",
        launch_mode=handoff_raw.get("launch_mode") if handoff_raw.get("launch_mode") in ("native", "paseo") else "auto",
        counts="hook" if handoff_raw.get("counts") == "hook" else "reply",
        token_threshold=_positive_int(handoff_raw.get("token_threshold"), DEFAULT_HANDOFF_TOKEN_THRESHOLD),
        turn_threshold=_positive_int(handoff_raw.get("turn_threshold"), DEFAULT_HANDOFF_TURN_THRESHOLD),
        reserve_tokens=_nonnegative_int(handoff_raw.get("reserve_tokens"), DEFAULT_HANDOFF_RESERVE_TOKENS),
        reserve_turns=_nonnegative_int(handoff_raw.get("reserve_turns"), DEFAULT_HANDOFF_RESERVE_TURNS),
        max_attempts=_positive_int(handoff_raw.get("max_attempts"), DEFAULT_HANDOFF_MAX_ATTEMPTS),
        request_threshold=_positive_int(handoff_raw.get("request_threshold"), DEFAULT_HANDOFF_REQUEST_THRESHOLD),
        reserve_requests=_nonnegative_int(handoff_raw.get("reserve_requests"), DEFAULT_HANDOFF_RESERVE_REQUESTS),
    )
    # An older writer could save reserves that made the first Stop trigger.
    # Preserve the values for inspection and correction without arming them.
    if handoff.reserve_error():
        handoff.enabled = False
    archive_raw = raw.get("archive")
    if not isinstance(archive_raw, dict):
        archive_raw = {}
    archive = ArchivePolicy(enabled=_bool(archive_raw.get("enabled"), False))
    rules: list[Rule] = []
    raw_rules = raw.get("rules", [])
    if isinstance(raw_rules, list):
        for item in raw_rules[:DEFAULT_RULE_LIMIT]:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text", "")).strip()
            if not text:
                continue
            rules.append(Rule(
                id=_positive_int(item.get("id"), len(rules) + 1),
                text=text,
                created_at=str(item.get("created_at") or utc_now()),
                updated_at=str(item.get("updated_at") or item.get("created_at") or utc_now()),
            ))
    return SessionState(
        schema=SCHEMA,
        session_id=session_id,
        updated_at=str(raw.get("updated_at") or utc_now()),
        compression=compression,
        handoff=handoff,
        archive=archive,
        pirten=PirtenPolicy.from_dict(raw.get("pirten")),
        recall=bool(raw.get("recall", True)),
        rules=rules,
        recall_mode=raw.get("recall_mode") if raw.get("recall_mode") in ("auto", "passive", "deep") else "auto",
        scope=raw.get("scope") if raw.get("scope") in ("project", "global") else "session",
        fidelity=raw.get("fidelity") is True,
        fidelity_pending=raw.get("fidelity_pending") is True,
    )

def _defaults(state: SessionState) -> dict[str, Any]:
    return {"schema": SCHEMA, "compression": asdict(state.compression), "recall": state.recall,
            "recall_mode": state.recall_mode, "scope": state.scope, "pirten": asdict(state.pirten),
            "handoff": asdict(state.handoff), "archive": asdict(state.archive), "rules": []}


def load_defaults(root: Path | None = None) -> dict[str, Any]:
    state = _normalize(_read_json(defaults_path(root)) or _default_dict(), "defaults", defaults=True)
    return _defaults(state)

def load_state(session_id: str, root: Path | None = None) -> SessionState:
    path = session_path(session_id, root)
    raw = _read_json(path)
    state = _normalize(raw or load_defaults(root), session_id)
    if raw is not None and raw.get("schema") != SCHEMA:
        _atomic_write(path, state.to_dict())
    return state

def _atomic_write(path: Path, value: dict[str, Any]) -> None:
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

def save_state(state: SessionState, root: Path | None = None) -> None:
    state.updated_at = utc_now()
    _atomic_write(session_path(state.session_id, root), state.to_dict())

@contextmanager
def locked_file(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    target = path.with_suffix(".lock")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
    if target.is_symlink():
        raise ValueError('unsafe lock file')
    with os.fdopen(os.open(target, flags, 0o600), 'r+b') as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('unsafe lock file')
        if fcntl is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if not os.path.samestat(info, target.lstat()):
            raise ValueError('lock file changed')
        yield

@contextmanager
def locked_state(session_id: str, root: Path | None = None) -> Iterator[SessionState]:
    with locked_file(session_path(session_id, root)):
        state = load_state(session_id, root)
        yield state
        save_state(state, root)

def update_state(session_id: str, change: Callable[[SessionState], None], root: Path | None = None) -> SessionState:
    with locked_state(session_id, root) as state:
        change(state)
        return state

def save_defaults(change: Callable[[dict[str, Any]], None], root: Path | None = None) -> dict[str, Any]:
    with locked_file(defaults_path(root)):
        base = load_defaults(root)
        change(base)
        state = _normalize(base, "defaults", defaults=True)
        result = _defaults(state)
        _atomic_write(defaults_path(root), result)
        return result
