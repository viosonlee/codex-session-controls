"""Session-local message journal, extractive checkpoints and lexical search."""
from __future__ import annotations

from collections import deque
from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import stat
from typing import Iterator, NamedTuple

from .handoff import marked, matches_handoff_request
from .history import handoff_references
from .redaction import (REDACTION_VERSION, has_current_redaction, redact, redact_fields,
                        redact_legacy_assistant)
from .state import Compression, session_path, utc_now


@contextmanager
def database(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def terms(text: str) -> list[str]:
    """Keep code identifiers and split Chinese phrases into overlapping bigrams."""
    words = re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]+", text.casefold())
    result = []
    for word in words:
        if word.isascii():
            if len(word) > 1 and word not in {"the", "and", "how", "what", "to", "for", "is", "of", "in", "please"}:
                result.append(word)
        else:
            result.extend(word[i:i+2] for i in range(len(word)-1))
    return result


def excerpt(body: str, query: str, size: int = 360) -> str:
    if len(body) <= size:
        return body
    lowered = body.casefold()
    pos = lowered.find(query.casefold()) if query else 0
    if pos < 0:
        pos = next((lowered.index(t) for t in terms(query) if t in lowered), 0)
    start = max(0, pos - size // 3)
    return ("…" if start else "") + body[start:start+size] + ("…" if start+size < len(body) else "")


def _source(turn: str, role: str, body: str) -> str:
    digest = sha256(body.strip().encode()).hexdigest()
    return f"{turn}:{role}:{digest}"


@contextmanager
def journal(session_id: str, root: Path) -> Iterator[Memory]:
    with open_memory(session_path(session_id, root).with_suffix(".sqlite3")) as memory:
        yield memory


def shared_path(scope: str, root: Path, cwd: Path) -> Path:
    if scope == "global":
        return root / "shared" / "global.sqlite3"
    here = cwd.resolve()
    project = next((p for p in (here, *here.parents) if (p / '.git').exists()), here)
    key = sha256(str(project).encode()).hexdigest()
    return root / "shared" / f"project-{key}.sqlite3"


def retirement_cursor(cursor: object) -> dict:
    """Keep only a validated byte boundary and its fingerprint, never a path."""
    if not isinstance(cursor, dict):
        return {}
    offset, guard = cursor.get('offset'), cursor.get('guard')
    if (type(offset) is int and 0 < offset < 2**63 and cursor.get('guard_offset', offset) == offset
            and isinstance(guard, str) and re.fullmatch('[a-f0-9]{64}', guard)):
        return dict(offset=offset, guard=guard)
    return {}


def retirement_marker(path: Path) -> dict | None:
    marker = path.with_suffix('.retired')
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('unsafe session retirement marker')
    retired = json.loads(marker.read_text(encoding='utf-8'))
    if (not isinstance(retired, dict) or retired.get('session_id') != path.stem
            or any(type(retired.get(key)) is not int or not 0 <= retired[key] < 2**63
                   for key in ('messages', 'snapshots', 'history_events', 'retired_at'))
            or not retired['retired_at']
            or (('offset' in retired or 'guard' in retired) and not retirement_cursor(retired))):
        raise ValueError('invalid session retirement marker')
    return retired


@contextmanager
def open_memory(path: Path) -> Iterator[Memory]:
    with database(path) as db:
        retired = None
        if path.parent.name == 'sessions' and not db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone():
            retired = retirement_marker(path)
        memory = Memory(db, retired=retired)
        memory.session_db_path = path
        yield memory
        db.execute("INSERT OR REPLACE INTO metadata VALUES (1, ?)", (json.dumps(memory.meta),))


def _highlight(refs: dict[str, int], row: sqlite3.Row) -> None:
    if row['role'] != 'note' and row['label'] == 'pirten_review':
        return
    if row['role'] == 'user':
        refs.setdefault('goal', row['id'])
        refs['latest request'] = row['id']
    if row['role'] == 'assistant':
        refs['progress'] = row['id']
    for label, pattern in [('constraint', r'必须|禁止|不得|must|never'), ('decision', r'决定|采用|改用|decided|chosen'),
                           ('pending', r'待办|下一步|未完成|阻塞|todo|blocked|next step')]:
        if re.search(pattern, row['body'], re.I):
            refs[label] = row['id']


class HandoffTurnStats(NamedTuple):
    total_turns: int
    baseline: int
    epoch_turns: int
    quality: str


class Memory:
    def __init__(self, db: sqlite3.Connection, *, retired: dict | None = None):
        self.db = db
        sequence = 'AUTOINCREMENT' if retired else ''
        db.execute("CREATE TABLE IF NOT EXISTS metadata (id INTEGER PRIMARY KEY, data TEXT)")
        db.execute(f"""CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY {sequence}, source TEXT UNIQUE, role TEXT, body TEXT, created TEXT,
            label TEXT, replaced_by INTEGER, turn_id TEXT)""")
        # SQLite migrations are intentionally additive so old session databases
        # remain readable and retain their source-based de-duplication markers.
        columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
        if "turn_id" not in columns:
            db.execute("ALTER TABLE messages ADD COLUMN turn_id TEXT")
        db.execute(f"""CREATE TABLE IF NOT EXISTS snapshots (
            id INTEGER PRIMARY KEY {sequence}, boundary INTEGER, reason TEXT, created TEXT, keep_count INTEGER,
            highlights TEXT)""")
        db.execute("CREATE TABLE IF NOT EXISTS completed_turns (turn_id TEXT PRIMARY KEY)")
        row = db.execute("SELECT data FROM metadata WHERE id=1").fetchone()
        self.meta = json.loads(row[0]) if row else {}
        if retired:
            # Reuse the existing resume boundary. Do not backfill a retired
            # rollout, or let old IDs point at unrelated new evidence.
            self.meta['resumed_at'] = retired['retired_at'] / 1_000_000_000
            self.meta['retirement'] = dict(at=self.meta['resumed_at'], offset=retired.get('offset', 0),
                                           guard=retired.get('guard'))
            db.executemany('INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)',
                           ((key, retired[key]) for key in ('messages', 'snapshots', 'history_events')))
        # Only pre-upgrade messages can have synthetic assistant line breaks.
        if 'legacy_message_boundary' not in self.meta:
            self.meta['legacy_message_boundary'] = db.execute(
                'SELECT coalesce(max(id), 0) FROM messages').fetchone()[0]
        if self.meta['legacy_message_boundary']:
            db.execute('''CREATE TABLE IF NOT EXISTS assistant_aliases (
                source TEXT PRIMARY KEY, original TEXT NOT NULL REFERENCES messages(source))''')
        # Keep handoff metadata explicit so status, recovery and old databases
        # all share the same state shape.
        self.meta.setdefault('handoff_state', 'idle')
        self.meta.setdefault('handoff_epoch', 0)
        self.meta.setdefault('handoff_turn_baseline', 0)
        self.meta.setdefault('handoff_attempts', 0)
        self.meta.setdefault('handoff_trigger', None)
        self.meta.setdefault('handoff_snapshot_id', None)
        self.meta.setdefault('handoff_requested_turn', None)
        self.meta.setdefault('handoff_completed_at', None)
        self.meta.setdefault('handoff_output_path', None)
        self.meta.setdefault('handoff_baseline_message_id', 0)
        self.meta.setdefault('last_total_tokens', None)
        self.meta.setdefault('last_context_window', None)
        self.meta.setdefault('turn_count', 0)
        self.meta.setdefault('turn_count_quality', 'exact')
        self.meta.setdefault('aborted_turns', [])
        if not self.meta.get('media_linked'):
            self._link_media_copies()
            self.meta['media_linked'] = True
        self.fts = bool(db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0])
        if self.fts:
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(tokens)")
            if not self.meta.get('fts_ready'):
                self._backfill_index()
                self.meta['fts_ready'] = True

    def _link_media_copies(self) -> None:
        # Old imports joined the media labels and the text with newlines. Only
        # hide a duplicate if the same turn already has its exact plain prompt.
        wrapper = re.compile(r'(?:^|\n)<(image|audio)(?: name=[^\n]*)?>\n</\1>(?:\n|$)', re.M)
        rows = self.db.execute("""SELECT id, source, body FROM messages
            WHERE role='user' AND source IS NOT NULL AND replaced_by IS NULL
            AND (instr(body, '</image>') OR instr(body, '</audio>'))""")
        for row in rows:
            plain = wrapper.sub('', row['body'])
            if plain == row['body']:
                continue
            turn = row['source'].rsplit(':', 2)[0]
            original = self.db.execute("SELECT id, body IS NULL AS forgotten FROM messages WHERE source=?",
                                       (_source(turn, 'user', plain),)).fetchone()
            if original:
                self.db.execute("""UPDATE messages SET replaced_by=?,
                    body=CASE WHEN ? THEN NULL ELSE body END WHERE id=?""",
                    (original['id'], original['forgotten'], row['id']))

    def _backfill_index(self) -> None:
        # A scan-only build may have inserted or forgotten rows since the last FTS writer.
        self.db.execute("DELETE FROM search_index WHERE rowid IN (SELECT id FROM messages WHERE body IS NULL)")
        missing = self.db.execute("""SELECT id, label, body FROM messages WHERE body IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM search_index WHERE rowid=messages.id)""")
        for item in missing:
            self._index(item['id'], item['label'], item['body'])

    def _index(self, key: int, label: str, body: str) -> None:
        tokens = terms(f'{label} {body}')
        self.db.execute("INSERT INTO search_index(rowid,tokens) VALUES (?,?)", (key, " ".join(tokens)))

    def add(self, role: str, body: str, turn: str = "", created: str = "", label: str = "",
            *, return_existing: bool = False, legacy_body: str | None = None) -> int | None:
        if not body.strip() or (turn and turn == self.meta.get('paused_turn')):
            return None
        # A note is an explicit revision. Only replayable messages need a
        # unique source marker, including after they have been forgotten.
        source = None if role == 'note' else _source(turn or 'missing-turn-id', role, body)
        if role == 'assistant' and self.meta['legacy_message_boundary']:
            # A later agent_message or Stop carries only the joined text.
            # Bind it to the same legacy row, even if that row was forgotten.
            if legacy_body is not None and legacy_body != body:
                legacy = _source(turn or 'missing-turn-id', role, legacy_body)
                self.db.execute('''INSERT OR IGNORE INTO assistant_aliases
                    SELECT ?, source FROM messages WHERE source=? AND id<=?
                    AND NOT EXISTS (SELECT 1 FROM messages WHERE source=?)''',
                    (source, legacy, self.meta['legacy_message_boundary'], source))
            alias = self.db.execute('SELECT original FROM assistant_aliases WHERE source=?',
                                    (source,)).fetchone()
            if alias:
                source = alias[0]
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO messages(source,role,body,created,label,turn_id) VALUES (?,?,?,?,?,?)",
            (source, role, body, created or utc_now(), label, turn or None),
        )
        if not cursor.rowcount:
            if return_existing:
                # A hook may already have recorded this rollout message.
                row = self.db.execute("""SELECT id FROM messages WHERE source=?
                    AND body IS NOT NULL AND replaced_by IS NULL""", (source,)).fetchone()
                return row['id'] if row else None
            return None
        key = cursor.lastrowid
        if self.fts:
            self._index(key, label, body)
        else:
            self.meta.pop('fts_ready', None)
        if role == 'note' and label:
            self.db.execute("UPDATE messages SET replaced_by=? WHERE role='note' AND label=? AND id<? AND replaced_by IS NULL",
                            (key, label, key))
        return key

    def mark_turn_started(self, turn: str | None) -> None:
        """Forget an earlier abort marker when Codex starts a fresh attempt."""
        if not turn:
            return
        aborted = self.meta.get('aborted_turns', [])
        if not isinstance(aborted, list) or turn not in aborted:
            return
        self.meta['aborted_turns'] = [item for item in aborted if item != turn]

    def mark_turn_aborted(self, turn: str | None) -> None:
        """Exclude an interrupted turn from the completed-turn count."""
        if not turn:
            return
        aborted = self.meta.get('aborted_turns', [])
        if not isinstance(aborted, list):
            aborted = []
        if turn not in aborted:
            aborted.append(turn)
        self.meta['aborted_turns'] = aborted[-1000:]
        if turn:
            self.db.execute("DELETE FROM completed_turns WHERE turn_id=?", (turn,))

    def mark_turn_completed(self, turn: str | None) -> None:
        if not turn or turn in self.meta.get('aborted_turns', []):
            return
        self.db.execute("INSERT OR IGNORE INTO completed_turns(turn_id) VALUES (?)", (turn,))

    def forget(self, key: int) -> None:
        row = self.db.execute("SELECT role, replaced_by FROM messages WHERE id=? AND body IS NOT NULL", (key,)).fetchone()
        if not row:
            raise ValueError("memory not found")
        keys = [(key,)]
        if row['role'] == 'user':
            original = row['replaced_by'] or key
            keys = [(original,)]
            copies = self.db.execute("SELECT id FROM messages WHERE role='user' AND replaced_by=?", (original,))
            keys.extend((item['id'],) for item in copies)
        archive_event_ids: list[int] = []
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='history_events'").fetchone():
            archive_event_ids = [row[0] for row in self.db.execute(
                "SELECT id FROM history_events WHERE message_id IN (%s)" %
                ','.join('?' for _ in keys), tuple(item[0] for item in keys))]
        # Keep source markers so replaying a transcript cannot resurrect a forgotten row.
        self.db.executemany("UPDATE messages SET body=NULL,label=NULL WHERE id=?", keys)
        # Archive copies are independent of the journal transaction. Remove
        # them and retain tombstones so a later rebuild cannot resurrect them.
        try:
            from .archive import purge
            purge(self, archive_event_ids)
        except (OSError, sqlite3.Error):
            # Forgetting the local journal remains reliable if an optional
            # archive is unavailable or damaged.
            pass
        if self.fts:
            self.db.executemany("DELETE FROM search_index WHERE rowid=?", keys)
        else:
            self.meta.pop('fts_ready', None)

    def recent(self, count: int = 10, boundary: int | None = None) -> list[sqlite3.Row]:
        return self.db.execute("""SELECT * FROM messages WHERE body IS NOT NULL AND replaced_by IS NULL
            AND (role='note' OR coalesce(label, '') != 'pirten_review')
            AND id<=? ORDER BY id DESC LIMIT ?""", (boundary if boundary is not None else 2**63-1, count)).fetchall()

    def search(self, query: str, limit: int, *, automatic: bool = False) -> list[sqlite3.Row]:
        words = list(dict.fromkeys(terms(query)))[:48]
        if automatic:
            common = {'之前', '以前', '这个', '那个', '上次', '怎么', '什么', '如何', '我们', '一下', '帮我',
                      '的要', '是什', '前的', 'previous', 'earlier', 'remember', 'last', 'time'}
            words = [word for word in words if word not in common]
            # Small domain-neutral expansions help natural-language questions
            # find terse notes without changing the stored lexical index.
            synonyms = {
                'verify': ('test', 'check', 'validate'), 'validate': ('test', 'check', 'verify'),
                'implementation': ('code', 'build'), 'credential': ('token', 'auth'),
                'expiry': ('validity', 'expire'), '有效期': ('过期', '令牌'),
                '凭据': ('认证', '令牌'), '验证': ('测试', '检查'),
            }
            expanded = [alt for word in words for alt in synonyms.get(word, ())]
            if {'有效', '效期', '据有'} & set(words):
                expanded.extend(('过期', '令牌'))
            words = list(dict.fromkeys(words + expanded))[:48]
            if not words:
                return []
        active = "body IS NOT NULL AND replaced_by IS NULL AND (role='note' OR coalesce(label, '') != 'pirten_review')"
        if self.fts and words:
            match = " OR ".join(f'"{word}"' for word in words)
            rows = self.db.execute(f"""SELECT m.* FROM search_index JOIN messages m ON m.id=search_index.rowid
                WHERE search_index MATCH ? AND {active} ORDER BY rank, m.id DESC LIMIT 100""", (match,))
        elif not automatic:
            rows = self.db.execute(f"SELECT * FROM messages WHERE {active} AND instr(lower(label || ' ' || body),lower(?)) ORDER BY id DESC LIMIT 100", (query,))
        else:
            rows = self.db.execute(f"SELECT * FROM messages WHERE {active} ORDER BY id DESC")
        ranked = []
        seen = set()
        for row in rows:
            text = f"{row['label']} {row['body']}".casefold().strip()
            if text in seen or (automatic and text == query.strip().casefold() and row['role'] == 'user'):
                continue
            seen.add(text)
            matches = sum(word in text for word in words)
            exact = query.casefold() in text
            strong_word = any(len(w) >= 4 and w in text for w in words)
            if not exact and (not matches or (automatic and matches < min(2, len(words)) and not strong_word)):
                continue
            ranked.append(((exact, matches, row['role'] == 'note'), row))
        ranked.sort(key=lambda item: item[0], reverse=True)
        return [row for _, row in ranked[:limit]]

    def snapshot(self, reason: str, keep: int) -> int:
        boundary = self.db.execute("SELECT coalesce(max(id),0) FROM messages").fetchone()[0]
        previous = self.db.execute("SELECT * FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
        if previous and previous['boundary'] == boundary and previous['keep_count'] == keep:
            # A reused automatic checkpoint can become a durable restore point.
            if (reason in ('manual', 'precompact', 'handoff')
                    and previous['reason'] not in ('manual', 'precompact', 'handoff')):
                self.db.execute('UPDATE snapshots SET reason=? WHERE id=?', (reason, previous['id']))
            return previous['id']
        # Extract references from new messages only. Later edits and deletions apply to restores too.
        highlights = json.loads(previous['highlights']) if previous else {}
        for row in self.db.execute("SELECT * FROM messages WHERE id>? AND body IS NOT NULL ORDER BY id",
                                   (previous['boundary'] if previous else 0,)):
            _highlight(highlights, row)
        cursor = self.db.execute("INSERT INTO snapshots(boundary,reason,created,keep_count,highlights) VALUES (?,?,?,?,?)",
                                 (boundary, reason, utc_now(), keep, json.dumps(highlights)))
        return cursor.lastrowid

    def checkpoint(self, policy: Compression) -> None:
        if policy.mode == 'native':
            return
        if policy.mode in ('replies', 'hybrid'):
            count = self.db.execute("""SELECT count(*) FROM messages WHERE role='assistant'
                AND coalesce(label, '') != 'pirten_review'
                AND id>(SELECT coalesce(max(boundary),0) FROM snapshots)""").fetchone()[0]
            if count >= policy.reply_threshold:
                self.snapshot('replies', policy.keep_replies)
        if policy.mode in ('context', 'hybrid') and 'percent' in self.meta:
            above = self.meta['percent'] >= policy.context_percent
            if above and not self.meta.get('above'):
                self.snapshot('context', policy.keep_replies)
            self.meta['above'] = above

    def turn_stats(self, *, exclude_turn: str | None = None) -> tuple[int, str]:
        """Return completed assistant turns and a quality marker.

        A turn_id is the stable unit across transcript, retries and multiple
        assistant messages. Legacy rows without one are counted as individual
        assistant replies and marked as a fallback so callers can disclose the
        reduced confidence.
        """
        exact_rows = self.db.execute("""SELECT DISTINCT turn_id FROM messages
            WHERE role='assistant' AND body IS NOT NULL AND replaced_by IS NULL
            AND turn_id IS NOT NULL AND turn_id != ''""").fetchall()
        aborted = self.meta.get('aborted_turns', [])
        aborted_set = set(aborted) if isinstance(aborted, list) else set()
        tracked = {row['turn_id'] for row in self.db.execute("SELECT turn_id FROM completed_turns")}
        tracked.update(row['turn_id'] for row in exact_rows)
        # A steer can arrive after an answer in the same, still open turn.
        exact = sum(1 for turn in tracked if turn != exclude_turn and turn not in aborted_set)
        legacy_count = self.db.execute("""SELECT count(*) FROM messages
            WHERE role='assistant' AND body IS NOT NULL AND replaced_by IS NULL
            AND (turn_id IS NULL OR turn_id = '')""").fetchone()[0]
        if legacy_count:
            return int(exact) + int(legacy_count), "fallback"
        return int(exact), "exact"

    def handoff_turn_stats(self) -> HandoffTurnStats:
        """Refresh the handoff count without changing the session-wide journal."""
        total, quality = self.turn_stats()
        baseline = int(self.meta['handoff_turn_baseline'])
        turns = max(0, total - baseline)
        self.meta.update(turn_count=turns, turn_count_quality=quality)
        return HandoffTurnStats(total, baseline, turns, quality)

    def reset_handoff_material(self) -> None:
        """Fence off synced history without changing the journal or ordinary snapshots."""
        self.meta['handoff_material_baseline_id'] = self.db.execute(
            'SELECT coalesce(max(id), 0) FROM messages').fetchone()[0]
        # Tool-only records can lack both a journal row and a task_started marker.
        self.meta['handoff_event_baseline_id'] = 0
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='history_events'").fetchone():
            self.meta['handoff_event_baseline_id'] = self.db.execute(
                'SELECT coalesce(max(id), 0) FROM history_events').fetchone()[0]
        # A retry can have a new message ID. Some turns have only a completion
        # event at reset time, so a lookup in pre-reset messages alone isn't enough.
        self.db.execute('''CREATE TABLE IF NOT EXISTS handoff_prior_turns (
            turn_id TEXT PRIMARY KEY) WITHOUT ROWID''')
        self.db.execute('''INSERT OR IGNORE INTO handoff_prior_turns
            SELECT turn_id FROM messages WHERE turn_id IS NOT NULL AND turn_id != ''
            UNION ALL SELECT turn_id FROM completed_turns''')
        pending = (self.meta.get('cursor', {}).get('turn'), self.meta.get('handoff_requested_turn'),
                   self.meta.get('paused_turn'), *self.meta.get('aborted_turns', []))
        self.db.executemany('INSERT OR IGNORE INTO handoff_prior_turns VALUES (?)',
                            ((turn,) for turn in pending if turn))

    def is_prior_handoff_turn(self, turn: str | None) -> bool:
        if not turn or 'handoff_material_baseline_id' not in self.meta:
            return False
        return self.db.execute('SELECT 1 FROM handoff_prior_turns WHERE turn_id=?',
                               (turn,)).fetchone() is not None

    def _handoff_rows(self, after: int, through: int, *, latest_reply: bool = False) -> sqlite3.Cursor:
        sql = '''SELECT * FROM messages WHERE id>? AND id<=?
                 AND body IS NOT NULL AND replaced_by IS NULL
                 AND (role='note' OR coalesce(label, '') != 'pirten_review') '''
        params: list[object] = [after, through]
        if 'handoff_material_baseline_id' in self.meta:
            # A partial JSONL line may first become readable after reset. Only
            # reject provably older timestamps; legacy rows may lack a usable one.
            sql += ''' AND (turn_id IS NULL OR turn_id NOT IN (SELECT turn_id FROM handoff_prior_turns))
                       AND NOT coalesce(julianday(created) < julianday(?), 0)'''
            params.append(self.meta.get('handoff_epoch_started_at'))
        sql += " AND role='assistant' ORDER BY id DESC LIMIT 1" if latest_reply else " ORDER BY id"
        return self.db.execute(sql, params)

    def latest_handoff_reply(self) -> str | None:
        after = max(self.meta.get('handoff_baseline_message_id', 0),
                    self.meta.get('handoff_material_baseline_id', 0))
        row = self._handoff_rows(after, 2**63-1, latest_reply=True).fetchone()
        return row['body'] if row else None

    def _handoff_window(self, baseline: int, boundary: int) -> tuple[dict[str, int], deque[sqlite3.Row]]:
        # Snapshot highlights intentionally inherit the original session goal.
        # Re-extract from this interval, including evidence outside the recent tail.
        refs: dict[str, int] = {}
        recent: deque[sqlite3.Row] = deque(maxlen=12)
        for row in self._handoff_rows(baseline, boundary):
            if row['role'] == 'assistant' and marked(row['body']):
                continue  # A rollout can replay the final handoff without a turn ID.
            _highlight(refs, row)
            recent.append(row)
        return refs, recent

    def handoff_material(self, snapshot_id: int | None, state: object,
                         root: Path | None = None, cwd: Path | None = None) -> dict:
        """Build bounded, deterministic evidence for the final handoff prompt."""
        baseline = self.meta.get('handoff_material_baseline_id')
        snapshot = None
        if snapshot_id is not None:
            snapshot = self.db.execute("SELECT * FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
        if snapshot is None and baseline is None:
            snapshot = self.db.execute("SELECT * FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()

        evidence = self.record
        if baseline is not None:
            refs, rows = self._handoff_window(baseline, snapshot['boundary'] if snapshot else 2**63-1)
            recent = [evidence(row) for row in rows]
        else:
            try:
                refs = json.loads(snapshot['highlights']) if snapshot else {}
            except (TypeError, ValueError):
                refs = {}
            recent = [evidence(row) for row in reversed(self.recent(12))]

        highlighted: dict[str, dict] = {}
        if isinstance(refs, dict):
            for label, key in refs.items():
                if isinstance(key, int):
                    row = self.db.execute("""SELECT * FROM messages WHERE id=?
                        AND body IS NOT NULL AND replaced_by IS NULL""", (key,)).fetchone()
                    if row:
                        highlighted[str(label)] = evidence(row, label=str(label))

        latest_user = latest_assistant = None
        if baseline is None:
            latest_user = self.db.execute("""SELECT * FROM messages WHERE role='user'
                AND (role='note' OR coalesce(label, '') != 'pirten_review') AND body IS NOT NULL AND replaced_by IS NULL
                ORDER BY id DESC LIMIT 1""").fetchone()
            latest_assistant = self.db.execute("""SELECT * FROM messages WHERE role='assistant'
                AND (role='note' OR coalesce(label, '') != 'pirten_review') AND body IS NOT NULL AND replaced_by IS NULL
                ORDER BY id DESC LIMIT 1""").fetchone()
        shared_notes: list[dict] = []
        scope = getattr(state, "scope", "session")
        # Shared notes have no session-local boundary. Keep the scope and recall
        # commands after reset, not an unrelated store's last eight notes.
        if baseline is None and root is not None and scope != "session":
            try:
                with open_memory(shared_path(scope, root, cwd or Path(self.meta.get("cwd") or Path.cwd()))) as shared:
                    shared_notes = [shared.record(row) for row in reversed(shared.recent(8))]
            except (OSError, sqlite3.Error):
                shared_notes = []
        stats = self.handoff_turn_stats()
        recall_mode = getattr(state, "recall_mode", "auto")
        recall_enabled = bool(getattr(state, "recall", True))
        recall = {
            "enabled": recall_enabled,
            "mode": recall_mode,
            "scope": getattr(state, "scope", "session"),
            "old_session_id": getattr(state, "session_id", ""),
            "commands": [f":cs scope {getattr(state, 'scope', 'session')}",
                         f":cs recall {recall_mode if recall_enabled else 'off'}"],
        }
        material = {
            "session_id": getattr(state, "session_id", ""),
            "cwd": self.meta.get("cwd"),
            "snapshot_id": snapshot['id'] if snapshot else snapshot_id,
            "created_at": utc_now(),
            "goal": highlighted.get("goal") or (evidence(latest_user, label="goal") if latest_user else None),
            "latest_request": highlighted.get("latest request") or (evidence(latest_user, label="latest request") if latest_user else None),
            "progress": highlighted.get("progress") or (evidence(latest_assistant, label="progress") if latest_assistant else None),
            "decisions": highlighted.get("decision"),
            "constraints": highlighted.get("constraint"),
            "pending": highlighted.get("pending"),
            "recent_messages": recent,
            "shared_notes": shared_notes,
            "rules": [{'id': rule.id, 'text': rule.text} for rule in getattr(state, 'rules', [])],
            "turn_count": stats.epoch_turns,
            "turn_count_quality": stats.quality,
            "usage": {
                "last_total_tokens": self.meta.get("last_total_tokens"),
                "last_context_window": self.meta.get("last_context_window"),
                "percent": self.meta.get("percent"),
                "remaining": self.meta.get("remaining"),
            },
            "recall": recall,
        }
        if baseline is not None:
            material['reset_after_message_id'] = baseline
        after = self.meta.get('handoff_event_baseline_id') if baseline is not None else 0
        handoff_references(self.db, material, after)
        return _bound_material(_prepare_handoff(material))

    def frozen_handoff_material(self, session_id: str) -> dict | None:
        """Recheck evidence frozen by older versions before exporting it."""
        material = self.meta.get('handoff_material')
        if not matches_handoff_request(material, session_id, self.meta):
            return None
        return _prepare_handoff(material, legacy=not has_current_redaction(material))

    def restore(self, key: int | None = None) -> list[dict]:
        if key is None:
            row = self.db.execute("SELECT * FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
        else:
            row = self.db.execute("SELECT * FROM snapshots WHERE id=?", (key,)).fetchone()
        if not row:
            return []
        result = []
        seen = set()
        for label, mid in json.loads(row['highlights']).items():
            item = self.db.execute("SELECT * FROM messages WHERE id=? AND replaced_by IS NULL AND body IS NOT NULL", (mid,)).fetchone()
            if item and mid not in seen:
                result.append(self.record(item, label=label))
                seen.add(mid)
        for item in self.recent(min(row['keep_count'] * 2, 50), row['boundary']):
            if item['id'] not in seen:
                result.append(self.record(item))
        return result

    def record(self, row: sqlite3.Row, query: str = "", label: str = "") -> dict:
        """Mask before cutting model-facing excerpts, including notes and restores."""
        legacy = row['role'] == 'assistant' and row['id'] <= self.meta['legacy_message_boundary']
        safe = redact_legacy_assistant(row['body']) if legacy else redact(row['body'])
        return {"id": row['id'], "role": row['role'], "time": row['created'],
                "label": redact(label or row['label'] or ''), "text": excerpt(safe, query)}


def _prepare_handoff(material: dict, *, legacy: bool = False) -> dict:
    clean = redact_fields(material, legacy=legacy)
    recall = clean.get('recall')
    # Once tokenized, a value has lost its key and cannot be masked reliably.
    # Only this version's keywords are trustworthy after trimming removed their source.
    if not has_current_redaction(clean) or clean != material or 'keywords' not in recall:
        text = ' '.join(row['text'] for row in clean['recent_messages'])
        recall['keywords'] = list(dict.fromkeys(terms(text)))[:20]
        clean['redaction_version'] = REDACTION_VERSION
    return clean


def _bound_material(material: dict, limit: int = 8000) -> dict:
    """Keep prompt evidence bounded without dropping its top-level schema."""
    encoded = json.dumps(material, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode()) <= limit:
        return material
    material['truncated'] = False
    for collection in ('shared_notes', 'recent_messages'):
        items = material.get(collection)
        while isinstance(items, list) and items and len(encoded.encode()) > limit:
            items.pop(0)
            material['truncated'] = True
            encoded = json.dumps(material, ensure_ascii=False, separators=(",", ":"))
    for key in ("goal", "latest_request", "progress", "decisions", "constraints", "pending"):
        value = material.get(key)
        if isinstance(value, dict) and isinstance(value.get("text"), str) and len(encoded.encode()) > limit:
            value["text"] = value["text"][:300] + "…"
            material['truncated'] = True
            encoded = json.dumps(material, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode()) > limit:
        for key in ("goal", "latest_request", "progress", "decisions", "constraints", "pending"):
            value = material.get(key)
            if isinstance(value, dict) and isinstance(value.get("text"), str):
                value["text"] = value["text"][:120] + "…"
        material['shared_notes'] = []
        material['recent_messages'] = material.get('recent_messages', [])[-3:]
        material['truncated'] = True
        encoded = json.dumps(material, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode()) > limit:
        material['recent_messages'] = []
    return material
