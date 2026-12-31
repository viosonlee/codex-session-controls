"""Read thread-owned review evidence without moving existing transcript cursors."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import time

from .transcript import _guard, _message

REVIEW = '注意依照指令推进，有不明白的地方请询问用户'
CHILD_REVIEW = '继续：只读复核原任务，逐项核对已完成与未完成的内容，简短汇报。不要调用工具，不要修改代码或文件。'
ACTION_EVENTS = ('PostModelRequest', 'PostToolUse')


def review_body(text: str) -> str:
    """Paseo appends a self-message envelope to a delivered steer."""
    body, sep, tail = text.rpartition('\n\n<paseo-message ')
    if not sep or not re.fullmatch(r'kind="agent-message" [^<>\n]*/>', tail):
        return text
    source = re.search(r' source-agent-id="([0-9a-f-]{36})"', tail)
    return body if source and source[1] == os.getenv('PASEO_AGENT_ID') else text


def _new_input(text: str) -> bool:
    body = review_body(text).strip()
    return bool(body and body not in (REVIEW, CHILD_REVIEW) and not (
        body.startswith('请使用 followup_task ') and body.endswith(CHILD_REVIEW)))


@dataclass
class Counts:
    users: int = 0
    instructions: int = 0
    assistants: int = 0
    turn: str = ''
    root_turn: str = ''
    agent: str = ''
    commentary: int = 0
    channel: str = ''
    inputs: int = 0
    results: int = 0
    replies_before_input: int = 0
    action_after_input: bool = False

    @property
    def input_count(self) -> int:
        return self.users + self.instructions

    @property
    def replies(self) -> int:
        return self.assistants - self.commentary

    @property
    def evidence(self) -> int:
        return self.inputs + self.results

    def snapshot(self) -> dict:
        return dict(users=self.input_count, parent_instructions=self.instructions,
                    assistants=self.assistants, commentary=self.commentary, channel=self.channel,
                    final_answers=self.replies,
                    turn_id=self.turn, root_turn_id=self.root_turn, evidence=self.evidence)


@dataclass(frozen=True)
class StopSummary:
    """Usage at the handoff check. Only a terminal parent Stop can display it."""
    requests: int | None
    cutoff: int
    other_report: dict | None = None
    in_reply: bool = False

    def output(self, counts: Counts, log: dict, *, review: dict | None = None) -> dict:
        # Don't report a previous turn's reply, or emit a second line on replay.
        previous = (log.get('last_summary'), self.other_report)
        review = log if review is None else review
        # The cursor holds only earlier turns. The returned Counts includes this one.
        prior = log['cursor']['counts']
        if (not counts.users or counts.replies <= prior['assistants'] - prior['commentary']
                or counts.replies <= counts.replies_before_input
                or any(isinstance(r, dict) and r.get('turn') == counts.turn
                       and r.get('replies') == counts.replies for r in previous)):
            return {}
        included = (any(isinstance(values, dict) and any(kind in ('review', 'early_review')
                                                        for kind in values.values())
                        for values in review.get('review_turns', {}).values())
                    or any(isinstance(r, dict) and r.get('reminder') is True for r in previous))
        if counts.users < 2 and (included or review.get('inputs_satisfied')):
            return {}
        log['last_summary'] = dict(at=time.time_ns(), turn=counts.turn, users=counts.users,
                                   replies=counts.replies, commentary=counts.commentary, reminder=included)
        usage = ''
        if self.requests is not None:
            log['last_summary'].update(requests=self.requests, cutoff=self.cutoff)
            usage = f'请求估算 {self.requests}/{self.cutoff}，距交接线还剩 {self.cutoff - self.requests} 次'
        if self.in_reply:
            # The body was composed before this request finished. Never let
            # an inline footer suppress the balance measured at Stop.
            return {'systemMessage': f'本次回复结束时｜{usage}'} if usage else {}
        users = f'用户输入 {counts.users} 条'
        if included:
            users += '（含自动补充）'
        text = (f'会话统计｜{users}｜助手消息 {counts.assistants} 条'
                f'（正式回复 {counts.replies}，进度 {counts.commentary}）')
        if usage:
            text += f'｜{usage}'
        return {'systemMessage': text}


def _instruction(item: dict, agent: str) -> bool:
    if not agent or item.get('recipient') != agent or item.get('author') != agent.rpartition('/')[0]:
        return False
    content = item.get('content')
    return bool(content and isinstance(content, list) and isinstance(content[0], dict)
                and content[0].get('type') == 'input_text'
                and content[0].get('text', '').split('\n', 1)[0] in
                ('Message Type: NEW_TASK', 'Message Type: MESSAGE'))


def _message_counts(counts: Counts, item: dict) -> None:
    if item.get('phase') == 'progress':
        item = dict(item, phase='commentary')
    elif item.get('phase') not in (None, 'commentary', 'final_answer'):
        return
    message = _message(item)
    if not message:
        return
    role, text = message
    if role in ('assistant', 'commentary'):
        counts.assistants += 1
        counts.commentary += int(role == 'commentary')
    elif role == 'user' and not text.lstrip().startswith(('<hook_prompt', '<system_reminder')):
        kinds = (item.get('internal_chat_message_metadata_passthrough') or {}).get('content_item_kinds')
        if not kinds or 'user.text' in kinds:
            counts.users += 1
            counts.inputs += int(_new_input(text))


def _completed(counts: Counts, item: dict) -> None:
    role = 'user' if item['type'] == 'UserMessage' else 'assistant'
    parts = [dict(part, type='text') for part in item.get('content', [])
             if isinstance(part, dict) and part.get('type') in (None, 'Text', 'text', 'input_text', 'output_text')]
    _message_counts(counts, dict(item, role=role, type='message', content=parts))


def _merge(total: Counts, legacy: Counts, completed: Counts) -> None:
    # Choose one representation per role per turn, including across incremental reads.
    # A steer can be visible as a message before its completion is written.
    users = completed if completed.users >= legacy.users else legacy
    replies = completed if completed.assistants else legacy
    total.users += users.users
    total.inputs += users.inputs
    total.assistants += replies.assistants
    total.commentary += replies.commentary


def _duplicate(item: dict, seen: set[str], source: str) -> bool:
    if not item.get('id'):
        return False
    key = sha256((source + ':' + item['id']).encode()).hexdigest()
    if key in seen:
        return True
    seen.add(key)
    return False


def observe(event: dict, session_id: str, child: bool, log: dict) -> Counts | None:
    path = event.get('agent_transcript_path' if child else 'transcript_path')
    if not path or not event.get('turn_id'):
        return None
    with open(path, 'rb', opener=lambda p, flags: os.open(
            p, flags | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        first = json.loads(stream.readline())
        meta = first['payload']
        if first['type'] != 'session_meta' or meta.get('id') != session_id:
            return None
        if child and meta.get('parent_thread_id') != event['session_id']:
            return None
        if not child and (meta.get('parent_thread_id') or meta.get('subagent_history_start_ordinal') is not None):
            return None
        start = meta.get('subagent_history_start_ordinal')
        if start is not None and (type(start) is not int or start < 0):
            return None
        info = os.fstat(stream.fileno())
        identity = [info.st_dev, info.st_ino]
        cursor = log.get('cursor', {})
        header_end = stream.tell()
        offset = cursor.get('offset', header_end)
        if (cursor.get('version') != 4 or cursor.get('file') != identity
                or not header_end <= offset <= info.st_size or _guard(stream, offset) != cursor.get('guard')):
            cursor = {}
            offset = header_end
        stream.seek(offset)
        counts = Counts(**cursor.get('counts', {}))
        counts.agent = meta.get('agent_path', '') if child else ''
        completed = Counts(**cursor.get('completed', {}))
        legacy = Counts(**cursor.get('legacy', {}))
        seen = set(cursor.get('seen', []))
        ordinal = cursor.get('ordinal', 0)
        scoped = cursor.get('scoped', bool(meta.get('forked_from_id') and start is None))
        while stream.tell() < info.st_size:
            line = stream.readline(info.st_size - stream.tell())
            if not line.endswith(b'\n'):
                return None
            ordinal += 1
            if start is not None and ordinal < start:
                continue
            record = json.loads(line)
            kind, item = record['type'], record['payload']
            name = item.get('type')
            if kind == 'session_meta' and item.get('id') != session_id:
                scoped = True
            if (item.get('thread_id', session_id) != session_id
                    or (record.get('metadata') or {}).get('compaction_output')):
                continue
            previous_inputs = max(legacy.users, completed.users) + counts.instructions
            previous_messages = legacy.assistants + completed.assistants
            if kind == 'turn_context' or kind == 'event_msg' and name == 'task_started':
                if counts.turn != item['turn_id']:
                    _merge(counts, legacy, completed)
                    completed, legacy = Counts(), Counts()
                    counts.turn = item['turn_id']
                    counts.root_turn = counts.turn
                    counts.action_after_input = False
                counts.root_turn = item.get('root_turn_id') or counts.root_turn
                continue
            elif (kind == 'event_msg' and name == 'turn_aborted'
                  and (item.get('turn_id') or counts.turn) == counts.turn):
                # Paused recording skips journal abort markers. Require a fresh start.
                counts.turn = ''
            elif (kind == 'event_msg' and name == 'task_complete' and event['hook_event_name'] in ACTION_EVENTS
                  and (item.get('turn_id') or counts.turn) == event['turn_id']):
                return None
            elif kind == 'event_msg' and name == 'item_completed' and item.get('thread_id') == session_id:
                if item.get('turn_id') and item['turn_id'] != counts.turn:
                    continue
                message = item['item']
                if message.get('type') in ('UserMessage', 'AgentMessage') and not _duplicate(message, seen, kind):
                    _completed(completed, message)
            elif kind == 'response_item':
                # Explicitly addressed parent tasks remain attributable even in
                # a rollout that also contains scoped inherited records.
                if name == 'agent_message' and _instruction(item, counts.agent) and not _duplicate(item, seen, kind):
                    counts.instructions += 1
                elif not scoped and name in ('function_call', 'custom_tool_call', 'local_shell_call'):
                    counts.action_after_input = True
                elif not scoped and name in ('function_call_output', 'custom_tool_call_output', 'local_shell_call_output'):
                    counts.results += 1
                    counts.action_after_input = True
                elif not scoped and name == 'message' and not _duplicate(item, seen, kind):
                    _message_counts(legacy, item)
            # A delayed answer before the steer arrived cannot answer it.
            # A mirrored copy of an input must not advance this boundary.
            if max(legacy.users, completed.users) + counts.instructions > previous_inputs:
                replies = completed if completed.assistants else legacy
                counts.replies_before_input = counts.replies + replies.replies
                counts.action_after_input = False
            elif legacy.assistants + completed.assistants > previous_messages:
                counts.action_after_input = True
        if counts.turn != event['turn_id']:
            return None
        offset = stream.tell()
        log['cursor'] = dict(version=4, offset=offset, ordinal=ordinal, file=identity,
                             guard=_guard(stream, offset), counts=asdict(counts), scoped=scoped,
                             completed=asdict(completed), legacy=asdict(legacy), seen=sorted(seen))
        # The tool hook can precede its rollout entry. It proves activity in
        # this turn, but must never increment the message or reply counters.
        if event['hook_event_name'] == 'PostToolUse' and (legacy.users or completed.users):
            counts.action_after_input = True
        _merge(counts, legacy, completed)
        return counts if counts.assistants or counts.action_after_input else None
