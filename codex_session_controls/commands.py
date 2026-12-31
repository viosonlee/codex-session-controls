"""Handle local `:cs` commands, including explicit launches of new model turns."""
from __future__ import annotations

from dataclasses import asdict, replace
import re
import json
import shlex
from pathlib import Path
from . import launcher, memory_commands, pirten, request_budget
from .handoff import (clear_handoff_checkpoints, clear_handoff_error, handoff_error_message,
                      has_handoff_draft, read_handoff, render_deterministic_handoff)
from .lifecycle import apply_handoff_model
from .memory import Memory, journal

from .state import (
    ArchivePolicy,
    DEFAULT_RULE_LIMIT,
    Compression,
    HandoffPolicy,
    PirtenPolicy,
    Rule,
    SessionState,
    load_defaults,
    load_state,
    locked_file,
    normalize_model_prefixes,
    save_defaults,
    save_state,
    session_controls_home,
    session_path,
    update_state,
    utc_now,
)

from .update import UpdateError, update_project
from .transcript import cached_model, find_rollout, model_rollout, resume_recording, sync, sync_usage

COMMAND_RE = re.compile(r"^\s*[:/!]cs(?=\s|$)", re.IGNORECASE)
PROJECT_ROOT = Path(__file__).resolve().parents[1]


class CommandError(ValueError):
    pass


def parse_command(prompt: str) -> str | None:
    match = COMMAND_RE.match(prompt or "")
    return prompt[match.end():].strip() if match else None


def _integer(value: str, name: str, minimum: int = 1, maximum: int | None = None) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise CommandError(f"{name} must be an integer") from exc
    if number < minimum or (maximum is not None and number > maximum):
        limit = f" between {minimum} and {maximum}" if maximum is not None else f" >= {minimum}"
        raise CommandError(f"{name} must be{limit}")
    return number


def _nonnegative(value: str, name: str) -> int:
    return _integer(value, name, 0)


def _model_prefixes(value: str) -> list[str]:
    prefixes = normalize_model_prefixes(value.split(',') if value else [])
    if prefixes is None:
        raise CommandError('model-prefix requires comma-separated, nonempty printable prefixes '
                           'without whitespace or credentials. Use "" to clear all prefixes.')
    return prefixes


def _policy_from_tokens(tokens: list[str], current: Compression | None = None) -> Compression:
    """Parse `replies 75 keep 20`, `context 80`, or `hybrid 75 80 keep 20`."""
    if not tokens:
        raise CommandError("missing compression mode")
    mode = tokens[0].lower()
    if mode == "off":
        mode = "native"
    if mode not in {"native", "replies", "context", "hybrid"}:
        raise CommandError("mode must be native, replies, context, or hybrid")
    base = current or Compression()
    values: list[str] = []
    keep: int | None = None
    i = 1
    while i < len(tokens):
        token = tokens[i].lower()
        if token in {"keep", "retain"}:
            if i + 1 >= len(tokens):
                raise CommandError("keep requires a number")
            keep = _nonnegative(tokens[i + 1], "keep")
            i += 2
            continue
        values.append(tokens[i])
        i += 1
    if mode == "native":
        if values or keep is not None:
            raise CommandError("native does not take thresholds")
        return Compression("native", base.reply_threshold, base.keep_replies, base.context_percent)
    if mode == "replies":
        if len(values) > 2:
            raise CommandError("usage: replies <count> [keep <count>]")
        reply_threshold = _integer(values[0], "reply threshold") if values else base.reply_threshold
        if len(values) == 2:
            if keep is not None:
                raise CommandError("keep was specified twice")
            keep = _nonnegative(values[1], "keep")
        return Compression("replies", reply_threshold, keep if keep is not None else base.keep_replies, base.context_percent)
    if mode == "context":
        if len(values) > 1:
            raise CommandError("usage: context <percent>")
        context_percent = _integer(values[0], "context percent", 1, 100) if values else base.context_percent
        if keep is not None:
            raise CommandError("context does not take keep")
        return Compression("context", base.reply_threshold, base.keep_replies, context_percent)
    if len(values) > 3:
        raise CommandError("usage: hybrid <replies> <context> [keep <count>]")
    reply_threshold = _integer(values[0], "reply threshold") if values else base.reply_threshold
    context_percent = _integer(values[1], "context percent", 1, 100) if len(values) > 1 else base.context_percent
    if len(values) == 3:
        if keep is not None:
            raise CommandError("keep was specified twice")
        keep = _nonnegative(values[2], "keep")
    return Compression("hybrid", reply_threshold, keep if keep is not None else base.keep_replies, context_percent)


def _format_compression(compression: Compression) -> str:
    mode = compression.mode
    if mode == "native":
        return "native (local memory paused)"
    if mode == "replies":
        return f"replies (every {compression.reply_threshold}; keep {compression.keep_replies})"
    if mode == "context":
        return f"context (at {compression.context_percent}%)"
    return f"hybrid (every {compression.reply_threshold} or {compression.context_percent}%; keep {compression.keep_replies})"


def _fidelity_status(state: SessionState) -> str:
    mode = 'on' if state.fidelity else 'off'
    pending = 'queued' if state.fidelity_pending else 'none'
    paused = state.compression.mode == 'native' or not state.recall
    return f"fidelity: {mode}; recovery: {pending}" + (" (paused)" if paused else "")


def _fidelity_command(session_id: str, args: list[str], root: Path | None) -> str:
    action = args[0].lower() if args else 'status'
    if len(args) > 1 or action not in ('status', 'on', 'off', 'recover'):
        raise CommandError('usage: fidelity on|off|status|recover')
    if action == 'status':
        return _fidelity_status(load_state(session_id, root))

    def change(state: SessionState) -> None:
        if action == 'recover':
            if state.compression.mode == 'native' or not state.recall:
                raise CommandError('enable session controls and recall before recovery')
            state.fidelity_pending = True
        else:
            state.fidelity = action == 'on'
            if not state.fidelity:
                state.fidelity_pending = False

    return _fidelity_status(update_state(session_id, change, root))


def format_status(state: SessionState, *, prefix: str = "") -> str:
    lines = [
        f"{prefix}session: {state.session_id}",
        f"{prefix}snapshots: {_format_compression(state.compression)} (Codex controls compaction)",
        f"{prefix}recall: {state.recall_mode if state.recall else 'off'}; scope: {state.scope}",
        f"{prefix}{_fidelity_status(state)}",
        f"{prefix}archive: {'on' if state.archive.enabled else 'off'}",
        f"{prefix}pirten: {state.pirten.mode}; max attempts: {state.pirten.max_attempts}; block subagents on match: {'on' if state.pirten.block_subagents else 'off'}",
        f"{prefix}handoff: {'on' if state.handoff.enabled else 'off'}; token threshold: {state.handoff.token_threshold}; turn threshold: {state.handoff.turn_threshold}",
        f"{prefix}handoff mode: {state.handoff.mode} (model prefix: {state.handoff.model_prefix or 'unset'})",
        f"{prefix}counts: {state.handoff.counts}",
        f"{prefix}launch mode: {state.handoff.launch_mode}, auto-launch: {state.handoff.auto_launch}",
        f"{prefix}handoff reserve: {state.handoff.reserve_tokens} tokens; {state.handoff.reserve_turns} turns",
        f"{prefix}handoff request threshold: {state.handoff.request_threshold}; reserve: {state.handoff.reserve_requests}",
        f"{prefix}rules: {len(state.rules)}/{DEFAULT_RULE_LIMIT}",
    ]
    if error := state.handoff.reserve_error():
        lines.append(f"{prefix}handoff config error: {error}")
    for rule in state.rules:
        lines.append(f"{prefix}  {rule.id}. {rule.text}")
    return "\n".join(lines)


def _format_defaults(root: Path | None) -> str:
    raw = load_defaults(root)
    compression = Compression(**raw["compression"])
    handoff = HandoffPolicy(**raw.get("handoff", {}))
    pirten = PirtenPolicy.from_dict(raw.get('pirten'))
    selection = f"auto (model prefix: {handoff.model_prefix or 'unset'})" if handoff.mode == 'auto' else (
        'on' if handoff.enabled else 'off')
    return (f"defaults: snapshots {_format_compression(compression)}; recall "
            f"{raw['recall_mode'] if raw['recall'] else 'off'}; handoff "
            f"{selection} ({handoff.token_threshold} tokens/{handoff.turn_threshold} turns); archive "
            f"{'on' if raw.get('archive', {}).get('enabled') else 'off'}; pirten {pirten.mode} (max {pirten.max_attempts}); "
            f"block subagents on match: {'on' if pirten.block_subagents else 'off'}; "
            f"launch mode: {handoff.launch_mode}, auto-launch: {handoff.auto_launch}, counts: {handoff.counts}, "
            f"handoff attempts: {handoff.max_attempts}")


def _reset_state(state: SessionState, root: Path | None) -> None:
    raw = load_defaults(root)
    state.compression = Compression(**raw["compression"])
    state.recall = bool(raw.get("recall", True))
    state.recall_mode = raw['recall_mode']
    state.fidelity = state.fidelity_pending = False
    state.scope = 'session'
    state.rules = []
    state.handoff = HandoffPolicy(**raw.get('handoff', {}))
    state.archive = ArchivePolicy(**raw.get('archive', {}))
    state.pirten = PirtenPolicy.from_dict(raw.get('pirten'))


def _pirten_status(session_id: str, root: Path, *, logs: bool = False) -> str:
    state = load_state(session_id, root)
    policy = state.pirten
    limit = policy.limit(root)
    lines = [f"pirten mode: {policy.mode}", f"shared model prefix: {state.handoff.model_prefix or 'unset'}",
             f"block subagents on match: {'on' if policy.block_subagents else 'off'}",
             f"max attempts: {policy.max_attempts}",
             f"effective limit: {limit}",
             f"child follow-ups if allowed: {'on' if policy.include_subagents else 'off'}"]
    path = root / 'pirten' / f'{session_id}.json'
    if not path.is_file():
        return '\n'.join([*lines, 'review state: idle'])
    try:
        log = pirten.read_log(path)
        used = int(log.get('attempted', len(log['attempts'])))
    except (OSError, ValueError, TypeError, RecursionError):
        return '\n'.join([*lines, 'review state: unavailable'])
    lines.extend((f"session: {session_id}", f"last channel: {log.get('channel', 'unknown')}",
                  f"review state: {log.get('status', 'unknown')}",
                  f"messages: {log.get('users', 0)} user, {log.get('assistants', 0)} assistant "
                  f"({log.get('commentary', 0)} commentary, {log.get('parent_instructions', 0)} parent tasks)",
                  f"attempts: {used}/{limit}, remaining: {max(0, limit - used)}"))
    for entry in (log['attempts'][-16:] if logs else log['attempts'][-1:]):
        outcome = entry.get('error') or entry.get('transport') or entry.get('action')
        lines.append(f"#{entry.get('number', '?')} {entry.get('at', '')} "
                     f"before={entry.get('users', '?')}/{entry.get('assistants', '?')} "
                     f"{entry.get('action', '?')} ({outcome})")
    return '\n'.join(lines)


def _pirten_command(session_id: str, args: list[str], root: Path) -> str:
    action = args[0].lower() if args else 'status'
    if action in ('status', 'logs') and len(args) <= 1:
        return _pirten_status(session_id, root, logs=action == 'logs')
    if action not in ('on', 'off', 'auto', 'config'):
        raise CommandError('usage: pirten status|logs|on|off|auto|config max N|config (subagents|block-subagents) on|off')

    def change(state: SessionState) -> None:
        if action in ('on', 'off', 'auto') and len(args) == 1:
            state.pirten.mode = action
        elif action == 'config' and len(args) == 3 and args[1] == 'max':
            state.pirten.max_attempts = _integer(args[2], 'max attempts', 0, 16)
        elif action == 'config' and len(args) == 3 and args[1] == 'subagents' and args[2] in ('on', 'off'):
            state.pirten.include_subagents = args[2] == 'on'
        elif action == 'config' and len(args) == 3 and args[1] == 'block-subagents' and args[2] in ('on', 'off'):
            state.pirten.block_subagents = args[2] == 'on'
        else:
            raise CommandError('usage: pirten status|logs|on|off|auto|config max N|config (subagents|block-subagents) on|off')

    update_state(session_id, change, root)
    if action == 'off' or args[1:] == ['max', '0']:
        pirten.cancel(dict(session_id=session_id, hook_event_name='SessionEnd'), root)
    elif args[1:] in (['subagents', 'off'], ['block-subagents', 'on']):
        pirten.cancel(dict(session_id=session_id, hook_event_name='SessionEnd', children_only=True), root)
    return _pirten_status(session_id, root)


def _rule_command(state: SessionState, tokens: list[str]) -> str:
    if not tokens or tokens[0].lower() == "list":
        if not state.rules:
            return "rules: empty"
        return "\n".join(f"{rule.id}. {rule.text}" for rule in state.rules)
    action = tokens[0].lower()
    if action == "add":
        text = " ".join(tokens[1:]).strip()
        if not text:
            raise CommandError("usage: rule add <text>")
        if len(state.rules) >= DEFAULT_RULE_LIMIT:
            raise CommandError(f"rule limit reached ({DEFAULT_RULE_LIMIT})")
        now = utc_now()
        next_id = max((rule.id for rule in state.rules), default=0) + 1
        state.rules.append(Rule(next_id, text, now, now))
        return f"rule {next_id} added"
    if action in {"edit", "update"}:
        if len(tokens) < 3:
            raise CommandError("usage: rule edit <id> <text>")
        rule_id = _integer(tokens[1], "rule id")
        text = " ".join(tokens[2:]).strip()
        for rule in state.rules:
            if rule.id == rule_id:
                if not text:
                    raise CommandError("rule text cannot be empty")
                rule.text = text
                rule.updated_at = utc_now()
                return f"rule {rule_id} updated"
        raise CommandError(f"rule {rule_id} not found")
    if action in {"remove", "delete"}:
        if len(tokens) != 2:
            raise CommandError("usage: rule remove <id>")
        rule_id = _integer(tokens[1], "rule id")
        before = len(state.rules)
        state.rules[:] = [rule for rule in state.rules if rule.id != rule_id]
        if len(state.rules) == before:
            raise CommandError(f"rule {rule_id} not found")
        return f"rule {rule_id} removed"
    if action == "clear":
        state.rules.clear()
        return "rules cleared"
    raise CommandError("rule action must be add, list, edit, remove, or clear")


def _launch_setting(tokens: list[str]) -> dict | None:
    if tokens[:2] == ['handoff', 'auto-launch']:
        if len(tokens) != 3 or tokens[2] not in ('auto', 'on', 'off'):
            raise CommandError('usage: handoff auto-launch auto|on|off')
        return {'auto_launch': tokens[2]}
    if tokens[:2] == ['launch', 'mode']:
        if len(tokens) != 3 or tokens[2] not in ('auto', 'paseo', 'native'):
            raise CommandError('usage: launch mode auto|paseo|native')
        return {'launch_mode': tokens[2]}
    return None


def _counts_mode(args: list[str]) -> str:
    if len(args) != 1 or args[0] not in ('reply', 'hook'):
        raise CommandError('usage: handoff counts reply|hook')
    return args[0]


def _default_command(tokens: list[str], root: Path | None) -> str:
    if not tokens:
        return _format_defaults(root)
    if tokens[0].lower() == "reset":
        save_defaults(lambda value: value.update(compression=asdict(Compression()), recall=True,
                                                recall_mode='auto', handoff=asdict(HandoffPolicy()),
                                                archive=asdict(ArchivePolicy()),
                                                pirten=asdict(PirtenPolicy())), root)
        return "defaults reset"
    def change(value: dict) -> None:
        if setting := _launch_setting(tokens):
            value['handoff'].update(setting)
        elif tokens[:2] == ['handoff', 'counts']:
            value['handoff']['counts'] = _counts_mode(tokens[2:])
        elif tokens[:2] == ['handoff', 'attempts']:
            if len(tokens) != 3:
                raise CommandError('usage: default handoff attempts N')
            value['handoff']['max_attempts'] = _integer(tokens[2], 'attempts', 1)
        elif tokens[0] == 'recall':
            value.update(_recall_settings(tokens[1:]))
        elif tokens[0] == 'handoff':
            if len(tokens) != 3 or tokens[1] != 'model-prefix':
                raise CommandError('usage: default handoff model-prefix PREFIX[,PREFIX...] (use "" to clear)')
            value['handoff'].update(mode='auto', enabled=False, model_prefixes=_model_prefixes(tokens[2]))
        elif tokens[0] == 'pirten':
            current = PirtenPolicy.from_dict(value.get('pirten'))
            if len(tokens) == 2 and tokens[1] in ('auto', 'on', 'off'):
                current.mode = tokens[1]
            elif len(tokens) == 3 and tokens[1] == 'max':
                current.max_attempts = _integer(tokens[2], 'max attempts', 0, 16)
            elif len(tokens) == 3 and tokens[1] == 'subagents' and tokens[2] in ('on', 'off'):
                current.include_subagents = tokens[2] == 'on'
            elif len(tokens) == 3 and tokens[1] == 'block-subagents' and tokens[2] in ('on', 'off'):
                current.block_subagents = tokens[2] == 'on'
            else:
                raise CommandError('usage: default pirten auto|on|off|max N|(subagents|block-subagents) on|off')
            value['pirten'] = asdict(current)
        else:
            current = Compression(**value['compression'])
            policy = ['replies', *tokens[1:]] if tokens[0] == 'on' else tokens
            value['compression'] = asdict(_policy_from_tokens(policy, current))
    save_defaults(change, root)
    return f"defaults updated: {_format_defaults(root)}"


def _archive_command(session_id: str, tokens: list[str], root: Path, *,
                     transcript_path: str | None = None) -> str:
    """Manage the explicitly enabled redacted history archive."""
    from .archive import archive_sync, clean, status
    action = tokens[0].lower() if tokens else 'status'
    if len(tokens) != 1 or action not in {'status', 'verify', 'on', 'off', 'sync', 'rebuild', 'clean'}:
        raise CommandError('usage: history archive status|verify|on|off|sync|rebuild|clean')
    with locked_file(session_path(session_id, root)), journal(session_id, root) as memory:
        state = load_state(session_id, root)
        if action in {'on', 'off'}:
            state.archive.enabled = action == 'on'
        memory.meta['archive_enabled'] = state.archive.enabled
        result = {'action': action}
        if action in {'on', 'sync', 'rebuild'}:
            if not state.archive.enabled:
                raise CommandError('history archive is disabled; use history archive on first')
            copied = archive_sync(memory, root, session_id, rebuild=action == 'rebuild')
            result['copied'] = copied or 0
            if action == 'rebuild':
                result['rebuilt'] = copied is not None
        elif action == 'clean':
            result.update(clean(memory, root, session_id))
        if action in {'on', 'off'}:
            save_state(state, root)
        result.update(status(root, session_id, enabled=state.archive.enabled))
        return json.dumps(result, ensure_ascii=False)


def _recall_settings(args: list[str]) -> dict:
    if len(args) != 1 or args[0] not in ('on', 'off', 'passive', 'auto', 'deep'):
        raise CommandError('usage: recall on|off|passive|auto|deep|last|stats')
    if args[0] in ('on', 'off'):
        return {'recall': args[0] == 'on'}
    return {'recall': True, 'recall_mode': args[0]}


def _handoff_status(state: SessionState, memory: Memory, root: Path) -> str:
    meta = memory.meta
    stats = memory.handoff_turn_stats()
    error = state.handoff.reserve_error()
    used = meta.get('last_total_tokens')
    token_cutoff = state.handoff.token_cutoff(meta.get('last_context_window')) if not error else None
    turn_cutoff = state.handoff.turn_cutoff if not error else None
    request_cutoff = state.handoff.request_cutoff if not error else None
    if state.handoff.enabled or meta.get('handoff_state') == 'armed':
        request_budget.refresh(memory, state.session_id)
    requests = request_budget.estimate(meta)
    source = 'Magpie + rollout' if meta.get('magpie_usage') else meta.get('request_source', 'no usage records')
    request_remaining = max(0, request_cutoff - requests) if request_cutoff and requests is not None else 'unknown'
    remaining = max(0, token_cutoff - used) if token_cutoff and isinstance(used, int) else 'unknown'
    if 'handoff_pending_tokens' in meta:
        remaining = 0
    output = meta.get('handoff_output_path') if meta.get('handoff_state') == 'delivered' else None
    model, matches = cached_model(meta, state.handoff.model_prefixes) or (None, None)
    match = 'unknown' if model is None else ('yes' if matches else 'no')
    lines = [
        f"handoff: {'on' if state.handoff.enabled else 'off'}",
        f"handoff mode: {state.handoff.mode}",
        f"counts: {state.handoff.counts}",
        f"model prefix: {state.handoff.model_prefix or 'unset'}",
        f"model: {model or 'unknown'}",
        f"automatic match: {match}",
        f"token threshold: {state.handoff.token_threshold}",
        f"turn threshold: {state.handoff.turn_threshold}",
        f"reserve tokens: {state.handoff.reserve_tokens}",
        f"reserve turns: {state.handoff.reserve_turns}",
        f"max attempts: {state.handoff.max_attempts}",
        f"state: {meta.get('handoff_state', 'idle')}",
        f"epoch turns: {stats.epoch_turns} / {turn_cutoff or 'invalid'} ({stats.quality})",
        f"turns remaining: {max(0, turn_cutoff - stats.epoch_turns) if turn_cutoff else 'unknown'}",
        f"session turns: {stats.total_turns} ({stats.quality})",
        f"request threshold: {state.handoff.request_threshold}",
        f"reserve requests: {state.handoff.reserve_requests}",
        f"model requests: {requests if requests is not None else 'unknown'} / {request_cutoff or 'invalid'} "
        f"(estimate, {source})",
        f"requests remaining: {request_remaining}",
        f"tokens used: {used if isinstance(used, int) else 'unknown'}",
        f"token cutoff: {token_cutoff or 'invalid'}",
        f"tokens remaining: {remaining}",
        f"epoch: {meta.get('handoff_epoch', 0)}; baseline turn: {stats.baseline}",
        f"attempts: {meta.get('handoff_attempts', 0)}",
        f"trigger: {meta.get('handoff_trigger') or 'none'}",
        f"output: {output or 'none'}",
        f"pending tokens: {meta.get('handoff_pending_tokens', 'none')}",
        f"last hook: {meta.get('last_event', 'none')} {meta.get('last_event_at', '')}".rstrip(),
    ]
    if report := pirten.last_summary(root, state.session_id, meta):
        replies, updates = report['replies'], report['commentary']
        detail = ' (includes reminder)' if report.get('reminder') is True else ''
        lines.append(f"last stop: {report['users']} user{detail}, {replies + updates} assistant "
                     f"({replies} final, {updates} commentary)")
        if 'requests' in report:
            lines.append(f"last stop requests: {report['requests']} / {report['cutoff']} "
                         f"(estimate, {report['cutoff'] - report['requests']} remaining)")
    if usage := meta.get('magpie_usage'):
        lines.append(f"Magpie: main {usage['main']}, children {usage['children']}, "
                     f"cancelled {usage['cancelled']}, guardian excluded {usage['guardian']}, "
                     f"rollout {meta.get('model_requests', 0)}, overlap {usage['overlap']}")
    if not output:
        if has_handoff_draft(meta):
            lines.append(f"draft: {meta['handoff_draft_path']} ({meta['handoff_draft_event']} {meta['handoff_draft_at']})")
        if meta.get('handoff_draft_error'):
            lines.append("draft: draft_save_failed")
    if error:
        lines.append(f"config error: {error}")
    retrying = meta.get('handoff_state') == 'requested' and meta.get('handoff_error_code')
    if retrying or meta.get('handoff_state') in {'manual_required', 'failed'}:
        code = meta.get('handoff_error_code')
        error = handoff_error_message(code, meta.get('handoff_error_section'), include_code=True)
        lines.append(f"{'retry reason' if retrying else 'error'}: {error}")
    lines.append(launcher.status(state, meta, root))
    return "\n".join(lines)


def _handoff_command(session_id: str, tokens: list[str], root: Path, *,
                     cwd: Path | None, transcript_path: str | None, model: object, turn_id: str) -> str:
    def recheck_model(memory: Memory, state: SessionState) -> None:
        rollout = model_rollout(memory.meta, transcript_path) or find_rollout(session_id)
        prior = memory.is_prior_handoff_turn(turn_id)
        apply_handoff_model(memory, state, model=None if prior else model, transcript_path=rollout,
                            turn_id='' if prior else turn_id, restore=True)

    action = tokens[0].lower() if tokens else 'status'
    if action == 'counts':
        mode = _counts_mode(tokens[1:])
        update_state(session_id, lambda state: setattr(state.handoff, 'counts', mode), root)
        return f'counts: {mode}'
    if action == 'config':
        if len(tokens) < 3 or len(tokens[1:]) % 2:
            raise CommandError('usage: handoff config model-prefix PREFIX[,PREFIX...] token N turn N request N reserve-tokens N reserve-turns N reserve-requests N attempts N')
        names = {'token': 'token_threshold', 'turn': 'turn_threshold',
                 'reserve-tokens': 'reserve_tokens', 'reserve-turns': 'reserve_turns',
                 'request': 'request_threshold', 'reserve-requests': 'reserve_requests',
                 'attempts': 'max_attempts'}
        updated = {}
        for name, raw in zip(tokens[1::2], tokens[2::2]):
            if name == 'model-prefix':
                updated['model_prefixes'] = _model_prefixes(raw)
                continue
            if name not in names:
                raise CommandError(f'unknown handoff setting: {name}')
            minimum = 0 if name.startswith('reserve-') else 1
            updated[names[name]] = _integer(raw, name, minimum)

        with locked_file(session_path(session_id, root)), journal(session_id, root) as memory:
            state = load_state(session_id, root)
            policy = replace(state.handoff, **updated)
            if error := policy.reserve_error():
                raise CommandError(error)
            if policy.request_cutoff != state.handoff.request_cutoff:
                memory.meta.pop('handoff_request_notified', None)
            if policy.token_cutoff(None) != state.handoff.token_cutoff(None):
                memory.meta.pop('handoff_draft_for_tokens', None)
            state.handoff = policy
            if 'model_prefixes' in updated:
                recheck_model(memory, state)
            save_state(state, root)
            return _handoff_status(state, memory, root)
    if len(tokens) != 1 or action not in {'status', 'on', 'off', 'auto', 'now', 'show', 'reset'}:
        raise CommandError('usage: handoff status|config|on|off|auto|now|show|reset')
    # Use the same lock order as ordinary hooks. Sync, baseline and the returned
    # status must refer to the same journal transaction.
    with locked_file(session_path(session_id, root)), journal(session_id, root) as memory:
        state = load_state(session_id, root)
        meta = memory.meta
        if action == 'on' and (error := state.handoff.reserve_error()):
            raise CommandError(error)
        if action in {'on', 'now', 'reset'}:
            clear_handoff_error(meta)
        if action in {'on', 'off', 'reset'} or (action == 'now' and meta['handoff_state'] not in {'idle', 'armed'}):
            clear_handoff_checkpoints(meta)
        if action in {'on', 'off'}:
            state.handoff.mode = 'manual'
            if model and not memory.is_prior_handoff_turn(turn_id):
                apply_handoff_model(memory, state, model=model, transcript_path=transcript_path, turn_id=turn_id)
            if action == 'on':
                # Catch up to the enable boundary without latching earlier peaks.
                rollout = transcript_path or meta.get('cursor', {}).get('path') or find_rollout(session_id)
                sync_usage(memory, rollout, session_id=session_id, enabling=True)
                meta.pop('handoff_trigger', None)
            state.handoff.enabled = action == 'on'
            save_state(state, root)
            if action == 'on':
                meta.update(handoff_epoch=int(meta['handoff_epoch']) + 1, handoff_state='idle',
                            handoff_attempts=0, handoff_token_rearm_pending=False)
            elif meta['handoff_state'] in {'requested', 'armed'}:
                # A cancelled attempt must not exhaust a later automatic cycle.
                clear_handoff_error(meta)
                meta.update(handoff_state='idle', handoff_attempts=0, handoff_trigger=None)
        elif action == 'auto':
            state.handoff.mode = 'auto'
            recheck_model(memory, state)
            save_state(state, root)
        elif action == 'now':
            meta.update(handoff_state='armed', handoff_trigger='manual', handoff_attempts=0)
        elif action == 'reset':
            rollout = transcript_path or meta.get('cursor', {}).get('path') or find_rollout(session_id)
            sync(memory, rollout, session_id, paused=state.compression.mode == 'native', handoff=state.handoff)
            meta.pop('handoff_pending_tokens', None)
            # A local reset cannot replenish a provider's session allowance.
            # Avoid re-triggering before a new response arrives.
            request_budget.refresh(memory, session_id)
            meta['request_reset_at'] = request_budget.estimate(meta) or 0
            total, _ = memory.turn_stats()
            memory.reset_handoff_material()
            for key in ('handoff_trigger', 'handoff_snapshot_id', 'handoff_requested_turn',
                        'handoff_completed_at', 'handoff_output_path',
                        'handoff_baseline_message_id', 'handoff_baseline_turn', 'handoff_material'):
                meta.pop(key, None)
            used = meta.get('last_total_tokens')
            cutoff = state.handoff.token_cutoff(meta.get('last_context_window'))
            meta.update(handoff_state='idle', handoff_epoch=int(meta['handoff_epoch']) + 1,
                        handoff_epoch_started_at=utc_now(), handoff_turn_baseline=total,
                        handoff_attempts=0, handoff_token_rearm_pending=(
                            state.handoff.enabled and isinstance(used, int) and used >= cutoff))
        elif action == 'show':
            saved = read_handoff(root, session_id, meta)
            if saved:
                return saved
            # Idle and armed cycles have no frozen request of their own yet.
            frozen = meta['handoff_state'] not in {'idle', 'armed'}
            material = memory.frozen_handoff_material(session_id) if frozen else None
            if material is None:
                material = memory.handoff_material(meta.get('handoff_snapshot_id') if frozen else None, state, root,
                                                   cwd=cwd or Path.cwd())
            if ('reset_after_message_id' in material and not material['goal']
                    and not material['progress']):
                return '当前交接周期暂无可用资料。请在产生新的会话内容后再次执行 :cs handoff show。'
            return render_deterministic_handoff(material)
        return _handoff_status(state, memory, root)


def execute_command(session_id: str, argline: str, root: Path | None = None, *,
                    cwd: Path | None = None, transcript_path: str | None = None,
                    model: object = None, turn_id: str = '', effort: object = None) -> str:
    try:
        tokens = shlex.split(argline, posix=True) if argline.strip() else ["status"]
    except ValueError as exc:
        raise CommandError(f"invalid quoting: {exc}") from exc
    if not tokens:
        tokens = ["status"]
    action = tokens[0].lower()

    if action in {"help", "?"}:
        return "\n".join([
            ":cs or :cs status — show this session's settings",
            ":cs on [replies] — enable reply-count mode",
            ":cs off or :cs native — pause local memory, snapshots and injections",
            ":cs replies N [keep M] — set reply threshold and retained-reply target",
            ":cs context P — set context percentage threshold (1-100)",
            ":cs hybrid N P [keep M] — use reply or context threshold",
            ":cs reset — restore defaults for this session",
            ":cs recall on|off|auto|passive|deep|last|stats",
            ":cs fidelity on|off|status|recover — review this session after compaction or once on the next prompt",
            ":cs handoff status|config|on|off|auto|now|show|reset",
            ":cs new [TASK] — start an independent session, optionally send TASK",
            ":cs handoff launch — send the verified final handoff to a new session once",
            ":cs [default] handoff auto-launch auto|on|off — match model prefixes, always or never",
            ":cs [default] launch mode auto|paseo|native — auto tries Paseo first",
            ":cs launch status|check — show launches or check local clients without starting a session",
            ":cs handoff status — check limits, remaining requests and the last reported message counts",
            ":cs [default] handoff counts reply|hook — suggest an in-reply snapshot or use only the Stop notice",
            ":cs pirten status|logs|on|off|auto|config max N|config (subagents|block-subagents) on|off",
            ":cs default pirten auto|on|off|max N|(subagents|block-subagents) on|off",
            ":cs handoff auto — match any case-sensitive model prefix (off when unset)",
            ':cs handoff config model-prefix PREFIX[,PREFIX...] — replace this session’s list, use "" to clear',
            ':cs default handoff model-prefix PREFIX[,PREFIX...] — set new session defaults, use "" to clear',
            ":cs handoff config request 100 reserve-requests 10 — set the estimated model request budget",
            ":cs handoff config attempts N | :cs default handoff attempts N — total handoff requests per cycle",
            ":cs history ask QUESTION | search TEXT | show ID | range FIRST LAST | files | file PATH | tools | errors | stats | sessions",
            ":cs history grant SOURCE [--via PARENT | --scope lineage|project|global] | revoke SOURCE",
            ":cs history archive status|verify|on|off|sync|rebuild|clean",
            ":cs storage status | list | inspect ID | protect ID | unprotect ID — shared across sessions",
            ":cs storage clean --dry-run — preview irreversible cleanup before running clean",
            ":cs storage clean | optimize | auto on|off — automatic cleanup starts off",
            ":cs storage config days 90 keep 30 snapshots 20 versions 5 max-mib 1024 archive-mib 256",
            ":cs history show SESSION#ID | search TEXT --session SESSION",
            ":cs memory list | search TEXT | show ID | set KEY TEXT | forget ID",
            ":cs scope session|project|global — select the notes store",
            ":cs snapshot [list] | restore ID | doctor | benchmark",
            "Read-only MCP history tools are available with `codex-session-controls mcp [SESSION_ID]`.",
            ":cs rule add TEXT | list | edit ID TEXT | remove ID | clear",
            ":cs default — show defaults; default MODE ... to change; default reset to restore",
            ":cs update [--check] — fetch and fast-forward from origin without overwriting local changes",
            ":cs help — show this help",
            "Thresholds trigger local snapshots. Codex controls native compaction.",
        ])
    if action == 'storage':
        from .storage import run
        return run(root or session_controls_home(), session_id, tokens[1:])
    if action == 'history':
        from .history_query import run
        from .history_access import change
        history_root = root or session_controls_home()
        if len(tokens) > 1 and tokens[1].lower() == 'archive':
            return _archive_command(session_id, tokens[2:], history_root,
                                    transcript_path=transcript_path)
        if len(tokens) > 1 and tokens[1] in ('grant', 'revoke'):
            return change(session_id, tokens[1:], history_root, cwd or Path.cwd())
        return run(session_id, tokens[1:], history_root, cwd or Path.cwd())
    if action == 'benchmark':
        from .benchmark import benchmark
        return benchmark()
    if action == "default":
        return _default_command(tokens[1:], root)
    if action == 'fidelity':
        return _fidelity_command(session_id, tokens[1:], root)
    if action in ('new', 'launch') or (action == 'handoff' and tokens[1:2] in (['auto-launch'], ['launch'])):
        root = root or session_controls_home()
        setting = _launch_setting([action, *tokens[1:]])
        if setting or (action == 'launch' and tokens[1:] in ([], ['status'])):
            with locked_file(session_path(session_id, root)), journal(session_id, root) as memory:
                state = load_state(session_id, root)
                if setting:
                    state.handoff = replace(state.handoff, **setting)
                    save_state(state, root)
                return launcher.status(state, memory.meta, root)
        if (action == 'launch' and tokens[1:] != ['check']) or (action == 'handoff' and tokens[1:] != ['launch']):
            raise CommandError('usage: new [TASK] | launch status|check|mode | handoff launch')
        prompt = ' '.join(tokens[1:]) if action == 'new' else None
        if prompt and (parse_command(prompt) is not None or prompt.strip().startswith('/')):
            raise CommandError('new requires a task, not a client command')
        return launcher.launch(session_id, root, cwd=cwd, transcript_path=transcript_path,
                               model=model, effort=effort, turn_id=turn_id, prompt=prompt,
                               probe=action == 'launch')
    if action == 'handoff':
        return _handoff_command(session_id, tokens[1:], root or session_controls_home(),
                                cwd=cwd, transcript_path=transcript_path, model=model, turn_id=turn_id)
    if action == 'pirten':
        return _pirten_command(session_id, tokens[1:], root or session_controls_home())
    if action == "update":
        if len(tokens) > 2 or (len(tokens) == 2 and tokens[1] != "--check"):
            raise CommandError("usage: :cs update [--check]")
        try:
            return update_project(PROJECT_ROOT, check_only=len(tokens) == 2)
        except UpdateError as exc:
            raise CommandError(str(exc)) from exc

    if action.isdigit():
        tokens = ["replies", *tokens]
        action = "replies"
    if action == "on":
        tokens = ["replies", *tokens[1:]]
        action = "replies"
    if action in {"off", "native", "replies", "context", "hybrid", "reset"}:
        def change(state: SessionState) -> None:
            paused = state.compression.mode == "native"
            if action == "reset":
                _reset_state(state, root)
            else:
                state.compression = _policy_from_tokens(tokens, state.compression)
            if state.compression.mode == 'native':
                state.fidelity_pending = False
            if paused and state.compression.mode != "native":
                resume_recording(session_id, root or session_controls_home(), transcript_path,
                                 handoff=state.handoff)
        state = update_state(session_id, change, root)
        if action == "reset":
            return f"session reset\n{format_status(state)}"
        return f"snapshot policy: {_format_compression(state.compression)}"
    if action == "status":
        return format_status(load_state(session_id, root), prefix="")
    if action == 'scope':
        if len(tokens) != 2 or tokens[1] not in ('session', 'project', 'global'):
            raise CommandError('usage: scope session|project|global')
        state = update_state(session_id, lambda current: setattr(current, 'scope', tokens[1]), root)
        return f'scope: {state.scope}'
    if action == 'recall' and tokens[1:] not in (['last'], ['stats']):
        settings = _recall_settings([token.lower() for token in tokens[1:]])
        def set_recall(current: SessionState) -> None:
            current.recall = settings['recall']
            if not current.recall:
                current.fidelity_pending = False
            current.recall_mode = settings.get('recall_mode', current.recall_mode)
        state = update_state(session_id, set_recall, root)
        return f"recall {state.recall_mode if state.recall else 'off'}"
    if action in ('memory', 'snapshot', 'restore', 'doctor', 'recall'):
        with locked_file(session_path(session_id, root)):
            return memory_commands.run(load_state(session_id, root), tokens, root or session_controls_home(), cwd or Path.cwd())
    if action == "rule":
        result: str = ""
        def change(state: SessionState) -> None:
            nonlocal result
            result = _rule_command(state, tokens[1:])
        update_state(session_id, change, root)
        return result
    raise CommandError(f"unknown command '{tokens[0]}'; use :cs help")
