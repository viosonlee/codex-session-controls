"""One input reminder after the first assistant action on a matching model."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time

from .pirten_rollout import ACTION_EVENTS, CHILD_REVIEW, REVIEW, Counts, StopSummary, observe, review_body
from .state import (_atomic_write, codex_home, load_state, locked_file, matching_model_prefixes,
                    record_hook_failure, session_path, utc_now)

AGENT_PATH = re.compile(r'/root/[a-zA-Z0-9_-]+')
RETRY_SECONDS = 300
# Older logs used a separate waiting state for successful Paseo sends.
ACTIVE_REVIEWS = {'delivery_pending', 'awaiting_paseo_self', 'requested', 'awaiting_child'}
PENDING_REVIEWS = ACTIVE_REVIEWS | {'waiting', 'parent_requested'}


def _path(root: Path, session_id: str) -> Path:
    return root / 'pirten' / f'{session_path(session_id, root).stem}.json'


def read_log(path: Path) -> dict:
    info = path.lstat()
    if path.parent.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('unsafe review log')
    value = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(value, dict) or value.get('session_id') != path.stem
            or not isinstance(value.get('attempts'), list)
            or not all(isinstance(a, dict) for a in value['attempts'])):
        raise ValueError('invalid review log')
    return value


def _load(path: Path, parent: str) -> dict:
    if path.parent.is_symlink():
        raise ValueError('unsafe review directory')
    if not os.path.lexists(path):
        value = dict(session_id=path.stem, parent_id=parent, attempts=[])
        legacy = path.parent / parent / path.name
        if os.path.lexists(legacy):
            old = read_log(legacy)
            if old.get('parent_id', parent) != parent:
                raise ValueError('invalid legacy owner')
            # Carry spent budget forward without replaying old pending prompts.
            value['attempt_total'] = max(len(old['attempts']), old.get('attempted', 0), old.get('attempt_total', 0))
    else:
        value = read_log(path)
    if value.get('parent_id') != parent or not isinstance(value.setdefault('review_turns', {}), dict):
        raise ValueError('invalid review owner')
    value['attempt_total'] = max(len(value['attempts']), value.get('attempt_total', 0), value.get('attempted', 0))
    value.setdefault('cursor', {})
    return value


def _children(root: Path, parent: str, turn: str | None):
    for path in sorted((root / 'pirten').glob('*.json')):
        if path.stem == parent:
            continue
        try:
            child = _load(path, parent)
        except (OSError, ValueError, TypeError, RecursionError):
            continue
        if not turn or child.get('root_turn_id') == turn:
            yield path, child


def _save(path: Path, log: dict, status: str) -> None:
    if status not in ACTIVE_REVIEWS and status != 'parent_requested':
        for name in ('pending_prompt_hash', 'pending_turn_id', 'pending_prompt_kind'):
            log.pop(name, None)
    log.update(status=status, updated_at=utc_now(), updated_epoch=int(time.time()),
               attempted=log.get('attempt_total', len(log['attempts'])))
    _atomic_write(path, log)


def _attempt(log: dict, counts: Counts, action: str, prompt: str, *, status: str) -> None:
    log['attempt_total'] = log.get('attempt_total', len(log['attempts'])) + 1
    values = counts.snapshot()
    digest = sha256(review_body(prompt).encode()).hexdigest()
    log['attempts'].append(dict(**values, at=utc_now(), epoch=int(time.time()), number=log['attempt_total'],
                                action=action, prompt_hash=sha256(prompt.encode()).hexdigest(),
                                input_hash=digest))
    if action == 'block':
        # A Stop continuation does not deliver a new user prompt.
        for key in ('pending_prompt_hash', 'pending_turn_id', 'pending_prompt_kind'):
            log.pop(key, None)
    else:
        log['pending_prompt_hash'] = digest
        log['pending_turn_id'] = counts.turn
        if action == 'followup_task':
            log['pending_prompt_kind'] = 'parent_task'
        else:
            # A reminder sent during work still leaves the original task unanswered.
            log['pending_prompt_kind'] = 'early_review' if counts.replies <= counts.replies_before_input else 'review'
    log['status'] = status


def _pending(root: Path, parent: str, turn: str, limit: int) -> tuple[Path, dict] | None:
    waiting = None
    for candidate, child in _children(root, parent, turn):
        status = child.get('status')
        if status in ('parent_requested', 'requested'):
            last = child['attempts'][-1] if child['attempts'] else {}
            if time.time() - last.get('epoch', child.get('updated_epoch', 0)) < RETRY_SECONDS:
                return candidate, child
            _save(candidate, child, 'no_progress')
        elif status == 'waiting':
            if child['attempt_total'] >= limit:
                _save(candidate, child, 'limit')
            elif waiting is None and AGENT_PATH.fullmatch(child.get('agent', '')):
                waiting = candidate, child
    return waiting


def _paseo(session_id: str, prompt: str) -> str | None:
    agent = os.getenv('PASEO_AGENT_ID', '')
    home = os.getenv('PASEO_HOME')
    if not home or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', agent):
        return None
    paths = list((Path(home) / 'agents').glob(f'*/{agent}.json'))
    if len(paths) != 1:
        return None
    data = json.loads(paths[0].read_text(encoding='utf-8'))
    if (data.get('id') != agent or data.get('provider') != 'codex' or data.get('lastStatus') != 'running'
            or (data.get('runtimeInfo') or {}).get('sessionId') != session_id
            or (data.get('persistence') or {}).get('sessionId') != session_id):
        return None
    subprocess.run(['paseo', 'send', agent, '--home', home, '--behavior', 'steer', '--no-wait',
                    '--prompt', prompt], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, check=True, timeout=6)
    return 'paseo'


def _steer(session_id: str, turn: str, prompt: str) -> str:
    paseo = _paseo(session_id, prompt)
    if paseo:
        return paseo
    sock = codex_home() / 'app-server-control' / 'app-server-control.sock'
    if not sock.is_socket():
        return 'no_socket'
    try:
        from websockets.sync.client import unix_connect
    except ImportError:
        return 'no_websockets'
    with unix_connect(str(sock), open_timeout=2, close_timeout=0.5) as client:
        deadline = time.monotonic() + 4

        def request(number: int, method: str, params: dict) -> dict:
            client.send(json.dumps(dict(id=number, method=method, params=params)))
            while True:
                reply = json.loads(client.recv(timeout=max(0, deadline - time.monotonic())))
                if reply.get('id') == number:
                    return reply.get('result') or {}

        if not request(1, 'initialize', {'clientInfo': {'name': 'codex_session_controls', 'version': '1'}}):
            return 'unavailable'
        client.send(json.dumps({'method': 'initialized'}))
        result = request(2, 'turn/steer', dict(threadId=session_id, expectedTurnId=turn,
                                             input=[dict(type='text', text=prompt)]))
        return 'steer' if result.get('turnId') == turn else 'rejected'


def _register_input(log: dict, prompt: str, turn: str) -> bool:
    digest = sha256(review_body(prompt).encode()).hexdigest()
    # UserPromptSubmit may run before the transport returns. Only the current
    # reservation can label the prompt, never an earlier successful send.
    if (turn != log.get('pending_turn_id') or digest != log.get('pending_prompt_hash')
            or not log.get('pending_prompt_kind')):
        return False
    reviews = log.setdefault('review_turns', {})
    reviews.setdefault(turn, {})[sha256(prompt.encode()).hexdigest()] = log.pop('pending_prompt_kind', 'review')
    while len(reviews) > 32:
        reviews.pop(next(iter(reviews)))
    log.pop('pending_prompt_hash', None)
    log.pop('pending_turn_id', None)
    return True


def review_input_kind(event: dict, root: Path, *, track: bool = False) -> str | None:
    session_id = event.get('session_id')
    prompt = event.get('prompt')
    turn = event.get('turn_id')
    if not session_id or not isinstance(prompt, str) or not prompt.strip() or not turn:
        return None
    try:
        path = _path(root, session_id)
        if not track and not path.is_file():
            return None
        with locked_file(root / 'pirten' / 'reviews.lock'):
            log = _load(path, session_id)
            if _register_input(log, prompt, turn):
                _save(path, log, log.get('status', 'requested'))
                return log['review_turns'][turn][sha256(prompt.encode()).hexdigest()]
            if _active_review(log, turn):
                # Replayed callbacks must not relabel a reminder as a new task.
                kind = log['review_turns'].get(turn, {}).get(sha256(prompt.encode()).hexdigest())
                if kind:
                    return kind
            # A second real submission may arrive before either rollout format
            # has caught up. Use this only to veto a reminder, never to send one.
            if track and not log.get('inputs_satisfied'):
                key = sha256(f'{turn}\0{prompt}'.encode()).hexdigest()
                if 'first_submission' not in log:
                    log['first_submission'] = key
                elif key == log['first_submission']:
                    return None
                else:
                    log['inputs_satisfied'] = True
                    log.pop('first_submission')
                _save(path, log, log.get('status', 'idle'))
            return None
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None


def _active_review(log: dict, turn: str) -> bool:
    last = log['attempts'][-1] if log['attempts'] else {}
    return (log.get('status') in ACTIVE_REVIEWS and last.get('turn_id') == turn
            and last.get('action') in ('steer', 'paseo', 'block', 'followup_task')
            and time.time() - last.get('epoch', log.get('updated_epoch', 0)) < RETRY_SECONDS)


def review_continuation(event: dict, root: Path) -> bool:
    session_id = event.get('session_id')
    if not session_id:
        return False
    try:
        path = _path(root, session_id)
        if not path.is_file() or path.is_symlink():
            return False
        with locked_file(root / 'pirten' / 'reviews.lock'):
            return _active_review(_load(path, session_id), event.get('turn_id'))
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return False


def summary_only(event: dict, root: Path, meta: dict, requests: int | None, cutoff: int, *,
                 in_reply: bool = False) -> dict:
    """Manual handoff or reminders off. Keep the cursor out of the reminder log."""
    if not event.get('transcript_path') or not event.get('turn_id'):
        return {}
    log = meta.setdefault('stop_counts', {})
    try:
        counts = observe(event, event['session_id'], False, log)
        if counts:
            # A switch can change while a reminder is in flight. Read its
            # acknowledgement without creating or modifying the review log.
            review = _review_log(root, event['session_id'])
            if (counts.users < 2 and review.get('turn_id') == counts.turn
                    and review.get('status') in ACTIVE_REVIEWS):
                return {}
            summary = StopSummary(requests, cutoff, review.get('last_summary'), in_reply=in_reply)
            return summary.output(counts, log, review=review)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        pass
    return {}


def _review_log(root: Path, sid: str) -> dict:
    try:
        log = read_log(_path(root, sid))
        return log if log.get('parent_id') == sid else {}
    except (OSError, ValueError, RecursionError):
        return {}


def can_remind_early(root: Path, sid: str) -> bool:
    """Skip further per-action work once a submission or an attempt rules it out."""
    log = _review_log(root, sid)
    return not (log.get('inputs_satisfied') or log.get('attempts'))


def last_summary(root: Path, sid: str, meta: dict) -> dict | None:
    """The reminder and count-only paths may have been active at different times."""
    fields = ('at', 'users', 'replies', 'commentary')
    reports = (meta.get('stop_counts', {}).get('last_summary'), _review_log(root, sid).get('last_summary'))
    valid = (r for r in reports if isinstance(r, dict) and
             all(type(r.get(key)) is int and r[key] >= 0 for key in fields))
    report = max(valid, key=lambda r: r['at'], default=None)
    if report is None:
        return None
    # Older summaries only store message counts. Never pair those with
    # the current budget, which may have changed since that reply.
    requests, cutoff = report.get('requests'), report.get('cutoff')
    if type(requests) is int and type(cutoff) is int and 0 <= requests < cutoff:
        return report
    return {key: value for key, value in report.items() if key not in ('requests', 'cutoff')}


def _finish(path: Path, log: dict, status: str, counts: Counts, summary: StopSummary | None) -> dict:
    result = summary.output(counts, log) if summary else {}
    _save(path, log, status)
    return result


def _review(root: Path, event: dict, child: bool, policy_limit: int,
            include_subagents: bool, channel: str, summary: StopSummary | None) -> tuple[dict, dict | None]:
    sid = event.get('agent_id' if child else 'session_id')
    parent = event.get('session_id')
    if not sid or not parent or child and sid == parent:
        return {}, None
    path = _path(root, sid)
    lock = root / 'pirten' / 'reviews.lock'
    action_event = event.get('hook_event_name') in ACTION_EVENTS
    with locked_file(lock):
        log = _load(path, parent)
        if action_event and (log['attempts'] or log.get('inputs_satisfied')):
            return {}, None
        counts = observe(event, sid, child, log)
        if counts is None:
            return {}, None
        counts.channel = channel
        if log.get('status') == 'cancelled' and counts.root_turn == log.get('root_turn_id'):
            return {}, None
        if event.get('stop_hook_active') and not _active_review(log, counts.turn):
            return {}, None
        last = log['attempts'][-1] if log['attempts'] else {}
        if counts.input_count >= 2 or log.get('users', 0) >= 2:
            log['inputs_satisfied'] = True
            log.pop('first_submission', None)
        log.update(counts.snapshot())
        if child and counts.input_count < 2 and not AGENT_PATH.fullmatch(counts.agent):
            _save(path, log, 'unsupported_agent')
            return {}, None
        # An action can trigger the first reminder only. Completion, child
        # assignments, retries and the final summary still belong to Stop.
        early = (not child and counts.input_count == 1 and not log.get('inputs_satisfied')
                 and not log['attempts'] and counts.action_after_input
                 and counts.replies <= counts.replies_before_input)
        if action_event and not early:
            _save(path, log, log.get('status', 'idle'))
            return {}, None
        last_replies = last.get('assistants', 0) - last.get('commentary', 0)
        sent_input = (last.get('action') in ('steer', 'paseo', 'followup_task')
                      and last.get('transport') != 'failed')
        waiting_for_input = sent_input and log.get('status') in PENDING_REVIEWS
        if not early and (not counts.input_count or counts.replies <= last_replies
                or (counts.input_count == 1 or waiting_for_input) and counts.replies <= counts.replies_before_input
                or waiting_for_input and counts.input_count <= last['users']):
            _save(path, log, log.get('status', 'idle'))
            return {}, None
        # A client steer always contains just the reminder. A queued child
        # assignment can be made internally once the parent has two inputs.
        needs_input = counts.input_count == 1
        pending = (_pending(root, parent, counts.root_turn, policy_limit)
                   if include_subagents and not child and not needs_input else None)
        if pending and pending[1]['status'] != 'waiting':
            _save(path, log, 'awaiting_child')
            return {}, None
        # A new reply confirms delivery of an earlier reminder.
        if pending is None and (not needs_input or log.get('inputs_satisfied')):
            return _finish(path, log, 'passed', counts, summary), None
        # A shorter rollout, cancellation or a lost acknowledgement cannot
        # reopen the same reminder. Only a known pre-send failure is retryable.
        if needs_input and any(
                item.get('action') in ('steer', 'paseo', 'followup_task')
                and item.get('error') not in ('no_socket', 'no_websockets', 'unavailable')
                for item in log['attempts']):
            return _finish(path, log, log.get('status', 'idle'), counts, summary), None
        if log.get('attempt_total', len(log['attempts'])) >= policy_limit:
            return _finish(path, log, 'limit', counts, summary), None
        # A reworded answer or a copy of our own steer is not fresh evidence.
        # Persist the boundary across Stop callbacks, new turn IDs and restarts.
        recent = log['attempts'][-2:]
        if (os.getenv('CODEX_SESSION_CONTROLS_PIRTEN_REQUIRE_EVIDENCE', '0') == '1'
                and len(recent) == 2
                and all(item.get('evidence') == counts.evidence and item.get('transport') != 'failed'
                        for item in recent)):
            return _finish(path, log, 'no_progress', counts, summary), None
        if child:
            log['agent'] = counts.agent
            log['root_turn_id'] = counts.root_turn
            _save(path, log, 'waiting')
            return {}, None
        if pending is not None:
            child_path, pending_log = pending
            prompt = (f'请使用 followup_task 给已完成的子代理 {pending_log["agent"]} 追加以下只读任务，'
                      f'等待同一子代理完成后简短汇报。不要新建代理，不要修改代码或文件。任务原文：{CHILD_REVIEW}')
            _attempt(pending_log, _counts_from_log(pending_log), 'followup_task', prompt, status='parent_requested')
            _save(child_path, pending_log, 'parent_requested')
            _attempt(log, counts, 'block', prompt, status='requested')
            _save(path, log, 'requested')
            return {'decision': 'block', 'reason': prompt}, None
        _attempt(log, counts, 'steer', REVIEW, status='delivery_pending')
        _save(path, log, 'delivery_pending')
        return {}, dict(session_id=parent, turn_id=counts.turn, prompt=REVIEW, target=path, counts=counts,
                        attempt_number=log['attempts'][-1]['number'])


def _counts_from_log(log: dict) -> Counts:
    return Counts(users=max(0, log.get('users', 0) - log.get('parent_instructions', 0)),
                  instructions=log.get('parent_instructions', 0), assistants=log.get('assistants', 0),
                  turn=log.get('turn_id', ''), root_turn=log.get('root_turn_id', ''),
                  agent=log.get('agent', ''), commentary=log.get('commentary', 0),
                  channel=log.get('channel', ''), inputs=log.get('evidence', 0))


def _complete_delivery(root: Path, delivery: dict, outcome: str, summary: StopSummary | None) -> dict:
    with locked_file(root / 'pirten' / 'reviews.lock'):
        target = delivery['target']
        log = _load(target, delivery['session_id'])
        attempt = next((item for item in log['attempts']
                        if item.get('number') == delivery['attempt_number']), None)
        if attempt is None or attempt is not log['attempts'][-1] or log.get('status') != 'delivery_pending':
            return {}
        if outcome in ('steer', 'paseo'):
            attempt['transport'] = outcome
            _save(target, log, 'delivery_pending')
            return {}
        attempt.update(transport='failed', error=outcome)
        status = outcome if outcome in ('no_socket', 'no_websockets', 'rejected', 'unavailable') else 'failed'
        return _finish(target, log, status, delivery['counts'], summary)


def stop(event: dict, root: Path, *, matched_prefixes: list[str] | None = None,
         summary: StopSummary | None = None) -> dict:
    child = event.get('hook_event_name') == 'SubagentStop'
    parent = event.get('session_id')
    if not parent:
        return {}
    try:
        state = load_state(parent, root)
        policy = state.pirten
        limit = policy.limit(root, child=child)
        prefixes = state.handoff.model_prefixes
        if limit <= 0 or not prefixes or child and policy.block_subagents:
            return {}
        model = event.get('model')
        if model:
            matches = matching_model_prefixes(model, prefixes)
            if not matches:
                return {}
            channel = matches[0]
        elif not child and matched_prefixes == prefixes:
            # Only the lifecycle handler can confirm a model-less event using
            # the session's verified context. Reject a concurrent rule change.
            channel = 'auto'
        else:
            return {}
        if child or not state.handoff.enabled:
            summary = None
        result, delivery = _review(root, event, child, limit,
                                   policy.include_subagents and not policy.block_subagents, channel, summary)
        if delivery is None:
            return result
        try:
            outcome = _steer(delivery['session_id'], delivery['turn_id'], delivery['prompt'])
        except Exception as exc:
            outcome = type(exc).__name__
        return _complete_delivery(root, delivery, outcome, summary)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError,
            RecursionError, json.JSONDecodeError) as exc:
        sid = event.get('agent_id' if child else 'session_id') or parent
        try:
            record_hook_failure(sid, root, 'pirten', type(exc).__name__)
        except (OSError, ValueError, TypeError):
            pass
        return {}


def cancel(event: dict, root: Path) -> None:
    sid = event.get('session_id')
    if not sid:
        return
    try:
        directory = root / 'pirten'
        if not directory.is_dir():
            return
        with locked_file(root / 'pirten' / 'reviews.lock'):
            turn = None if event.get('hook_event_name') == 'SessionEnd' else event.get('turn_id')
            current_path = _path(root, sid)
            if current_path.is_file() and not event.get('children_only'):
                current = _load(current_path, sid)
                if current.get('status') in PENDING_REVIEWS and (not turn or current.get('turn_id') == turn or event.get('hook_event_name') == 'Interrupt'):
                    _save(current_path, current, 'cancelled')
            for child_path, child in _children(root, sid, turn):
                if child.get('status') in PENDING_REVIEWS:
                    _save(child_path, child, 'cancelled')
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return
