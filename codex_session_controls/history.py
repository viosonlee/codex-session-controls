"""Session-local event locations. The rollout remains the source of tool and progress text."""
from __future__ import annotations

from hashlib import sha256
import re
import sqlite3
from typing import NamedTuple

from .redaction import redact


class Record(NamedTuple):
    offset: int
    end_offset: int
    line_sha256: str
    entry: dict
    prefix_before: str | None


_TOOLS = {
    'function_call': ('tool_call', 'arguments'),
    'custom_tool_call': ('tool_call', 'input'),
    'local_shell_call': ('tool_call', 'action'),
    'function_call_output': ('tool_result', 'output'),
    'custom_tool_call_output': ('tool_result', 'output'),
}


def _identifier(value: object) -> str | None:
    # Never put free-form arguments, outputs or malformed IDs into the index.
    if isinstance(value, str) and re.fullmatch(r'[\w.:+/-]{1,256}', value) and redact(value) == value:
        return value
    return None


def source_uid_column(db: sqlite3.Connection) -> str:
    """Use the same identity as existing grants on pre-UID history indexes."""
    columns = {r[1] for r in db.execute('PRAGMA table_info(history_sources)')}
    return 's.source_uid' if 'source_uid' in columns else "'legacy'"


def _schema(db: sqlite3.Connection) -> None:
    # executescript would commit the journal's transaction before advancing its cursor.
    db.execute("""CREATE TABLE IF NOT EXISTS history_sources (
        generation INTEGER PRIMARY KEY, session_id TEXT NOT NULL, file TEXT NOT NULL,
        path TEXT NOT NULL, start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL,
        source_uid TEXT NOT NULL DEFAULT (hex(randomblob(16))))""")
    db.execute("""CREATE TABLE IF NOT EXISTS history_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        generation INTEGER NOT NULL REFERENCES history_sources(generation), attempt INTEGER NOT NULL,
        offset INTEGER NOT NULL, end_offset INTEGER NOT NULL, line_sha256 TEXT NOT NULL,
        field TEXT NOT NULL, integrity TEXT NOT NULL,
        kind TEXT NOT NULL, created TEXT, turn_id TEXT, source_id TEXT,
        call_id TEXT, tool_name TEXT, message_id INTEGER REFERENCES messages(id),
        text_sha256 TEXT, mirrored INTEGER NOT NULL DEFAULT 0,
        UNIQUE(generation, offset))""")
    db.execute("""CREATE INDEX IF NOT EXISTS history_message ON history_events(message_id)
                  WHERE message_id IS NOT NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS history_text ON history_events(generation, turn_id, text_sha256)
                  WHERE text_sha256 IS NOT NULL""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS history_source_id ON history_events(
                  generation, attempt, coalesce(turn_id,''), kind, source_id) WHERE source_id IS NOT NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS history_call ON history_events(generation, attempt, turn_id, call_id)
                  WHERE call_id IS NOT NULL""")
    # A later retry can make a previously unique association ambiguous. Derive
    # pairs from the full group so the result never depends on arrival order.
    db.execute("""CREATE VIEW IF NOT EXISTS history_tool_pairs AS
        SELECT max(CASE WHEN kind='tool_call' THEN id END) AS call_event_id,
               max(CASE WHEN kind='tool_result' THEN id END) AS result_event_id
        FROM history_events WHERE turn_id IS NOT NULL AND call_id IS NOT NULL
        GROUP BY generation, attempt, turn_id, call_id
        HAVING count(*)=2 AND call_event_id IS NOT NULL AND result_event_id IS NOT NULL""")
    # Keep the journal's existing source tombstone. Even the last deleted
    # event's number must stay retired, hence AUTOINCREMENT above.
    db.execute("""CREATE TRIGGER IF NOT EXISTS history_forget AFTER UPDATE OF body ON messages
        WHEN NEW.body IS NULL BEGIN DELETE FROM history_events WHERE message_id=NEW.id; END""")


class History:
    def __init__(self, db: sqlite3.Connection, cursor: dict, session_id: str, start: int):
        self.db = db
        self.start = start
        self.attempt = cursor.get('history_attempt', 0)
        self.session_id = session_id
        self.file = cursor['file']
        self.path = cursor['path']
        if 'history_generation' not in cursor:
            _schema(db)
            source = db.execute("""INSERT INTO history_sources(session_id, file, path, start_offset, end_offset)
                                   VALUES (?,?,?,?,?)""",
                                (session_id, cursor['file'], cursor['path'], start, start))
            cursor['history_generation'] = source.lastrowid
        self.generation = cursor['history_generation']

    def finish(self, offset: int) -> None:
        updated = self.db.execute("""UPDATE history_sources SET file=?, path=?, end_offset=max(end_offset, ?)
                                   WHERE generation=? AND session_id=?""",
                                  (self.file, self.path, offset, self.generation, self.session_id))
        if not updated.rowcount:
            raise ValueError('transcript session mismatch or missing history source')

    def tool(self, record: Record, turn: str) -> None:
        payload = record.entry['payload']
        kind = payload.get('type')
        tool = _TOOLS.get(kind) if isinstance(kind, str) else None
        if tool and tool[1] in payload:
            self._add(record, turn, *tool)

    def message(self, record: Record, turn: str, role: str, body: str, key: int | None = None) -> None:
        field = 'content' if record.entry['payload']['type'] == 'message' else 'message'
        self._add(record, turn, role, field, key, sha256(body.encode()).hexdigest())

    def _add(self, record: Record, turn: str, kind: str, field: str,
             message_id: int | None = None, text_hash: str | None = None) -> None:
        if record.offset < self.start:
            return
        entry = record.entry
        payload = entry['payload']
        source_id = _identifier(payload.get('id') or payload.get('item_id') or payload.get('event_id')
                                or entry.get('id') or entry.get('event_id'))
        turn_id = _identifier(turn)
        # Some rollouts report one message in both event_msg and response_item.
        # Match at most one copy from the opposite format per occurrence.
        if text_hash and turn_id:
            if source_id and self.db.execute("""SELECT 1 FROM history_events WHERE generation=?
                    AND attempt=? AND turn_id=? AND kind=? AND source_id=?""",
                    (self.generation, self.attempt, turn_id, kind, source_id)).fetchone():
                return
            match = self.db.execute("""SELECT id FROM history_events WHERE generation=? AND attempt=?
                AND turn_id=? AND kind=? AND text_sha256=? AND field!=? AND mirrored=0
                AND (source_id IS NULL OR ? IS NULL OR source_id=?) ORDER BY id LIMIT 1""",
                (self.generation, self.attempt, turn_id, kind, text_hash, field, source_id, source_id)).fetchone()
            if match:
                self.db.execute("""UPDATE history_events SET mirrored=1, source_id=coalesce(source_id, ?)
                                   WHERE id=?""", (source_id, match[0]))
                return
        metadata = entry.get('metadata')
        truncated = payload.get('truncated') or (isinstance(metadata, dict) and metadata.get('truncated'))
        call_id = payload.get('call_id') if kind in ('tool_call', 'tool_result') else None
        tool_name = payload.get('name') if kind == 'tool_call' else None
        self.db.execute("""INSERT INTO history_events(
            generation, attempt, offset, end_offset, line_sha256, field, integrity,
            kind, created, turn_id, source_id, call_id, tool_name, message_id, text_sha256)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
            (self.generation, self.attempt, record.offset, record.end_offset, record.line_sha256, field,
             'truncated' if truncated else 'unknown', kind, _identifier(entry.get('timestamp')),
             turn_id, source_id, _identifier(call_id), _identifier(tool_name), message_id, text_hash))


def handoff_references(db: sqlite3.Connection, material: dict, after: int | None) -> None:
    """Attach local event numbers to selected journal evidence, never to shared notes."""
    session = material['session_id']
    # Older resets have a message boundary only. Omit unverifiable tool references.
    if not session or not db.execute("SELECT 1 FROM sqlite_master WHERE name='history_events'").fetchone():
        return
    refs = []
    for key in ('goal', 'latest_request', 'progress', 'decisions', 'constraints', 'pending'):
        evidence = material[key]
        if not evidence:
            continue
        rows = db.execute("""SELECT e.id, e.generation, e.attempt, e.turn_id FROM history_events e
            JOIN history_sources s USING(generation)
            WHERE s.session_id=? AND e.message_id=? AND e.kind=? LIMIT 2""",
                          (session, evidence['id'], evidence['role'])).fetchall()
        if len(rows) != 1:
            continue  # Hook-only message or multiple occurrences sharing a journal row.
        event = rows[0]
        evidence['history_ref'] = f"{session}#{event['id']}"
        refs.append(evidence['history_ref'])
        if not event['turn_id'] or after is None:
            continue
        if key == 'progress':
            lower, upper = after, event['id']
        elif key == 'latest_request' and (not material['progress'] or evidence['id'] > material['progress']['id']):
            # A recovery draft can precede the current turn's first reply.
            # Only cite pairs following this request in the same attempt.
            lower, upper = max(after, event['id']), 2**63 - 1
        else:
            continue
        pairs = db.execute("""SELECT p.call_event_id, p.result_event_id
            FROM history_tool_pairs p JOIN history_events e ON e.id=p.call_event_id
            WHERE e.generation=? AND e.attempt=? AND e.turn_id=?
              AND e.id>? AND e.id<? AND p.result_event_id>? AND p.result_event_id<?
            ORDER BY e.id DESC LIMIT 3""",
                           (event['generation'], event['attempt'], event['turn_id'],
                            lower, upper, lower, upper)).fetchall()
        refs.extend(f'{session}#{number}' for pair in reversed(pairs) for number in pair)
    if refs:
        material['recall']['history_refs'] = list(dict.fromkeys(refs))
