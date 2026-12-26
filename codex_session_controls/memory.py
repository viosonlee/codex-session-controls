"""Session-local message journal, extractive checkpoints and lexical search."""
from __future__ import annotations

from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from typing import Iterator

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


@contextmanager
def open_memory(path: Path) -> Iterator[Memory]:
    with database(path) as db:
        memory = Memory(db)
        yield memory
        db.execute("INSERT OR REPLACE INTO metadata VALUES (1, ?)", (json.dumps(memory.meta),))


class Memory:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.execute("CREATE TABLE IF NOT EXISTS metadata (id INTEGER PRIMARY KEY, data TEXT)")
        db.execute("""CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY, source TEXT UNIQUE, role TEXT, body TEXT, created TEXT,
            label TEXT, replaced_by INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS snapshots (
            id INTEGER PRIMARY KEY, boundary INTEGER, reason TEXT, created TEXT, keep_count INTEGER,
            highlights TEXT)""")
        self.fts = bool(db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0])
        if self.fts:
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(tokens)")
        row = db.execute("SELECT data FROM metadata WHERE id=1").fetchone()
        self.meta = json.loads(row[0]) if row else {}

    def add(self, role: str, body: str, turn: str = "", created: str = "", label: str = "") -> int | None:
        if not body.strip():
            return None
        source = None
        if turn:
            digest = sha256(body.strip().encode()).hexdigest()
            source = f"{turn}:{role}:{digest}"
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO messages(source,role,body,created,label) VALUES (?,?,?,?,?)",
            (source, role, body, created or utc_now(), label),
        )
        if not cursor.rowcount:
            return None
        key = cursor.lastrowid
        if self.fts:
            tokens = terms(f'{label} {body}')
            self.db.execute("INSERT INTO search_index(rowid,tokens) VALUES (?,?)", (key, " ".join(tokens)))
        if label:
            self.db.execute("UPDATE messages SET replaced_by=? WHERE label=? AND id<? AND replaced_by IS NULL",
                            (key, label, key))
        return key

    def forget(self, key: int) -> None:
        # Keep only a source marker so replaying a transcript cannot resurrect a forgotten row.
        cursor = self.db.execute("UPDATE messages SET body=NULL,label=NULL WHERE id=? AND body IS NOT NULL", (key,))
        if not cursor.rowcount:
            raise ValueError("memory not found")
        if self.fts:
            self.db.execute("DELETE FROM search_index WHERE rowid=?", (key,))

    def recent(self, count: int = 10, boundary: int | None = None) -> list[sqlite3.Row]:
        return self.db.execute("""SELECT * FROM messages WHERE body IS NOT NULL AND replaced_by IS NULL
            AND id<=? ORDER BY id DESC LIMIT ?""", (boundary if boundary is not None else 2**63-1, count)).fetchall()

    def search(self, query: str, limit: int, *, automatic: bool = False) -> list[sqlite3.Row]:
        words = list(dict.fromkeys(terms(query)))[:48]
        if automatic:
            common = {'之前', '以前', '这个', '那个', '上次', '怎么', '什么', '如何', '我们', '一下', '帮我',
                      '的要', '是什', '前的', 'previous', 'earlier', 'remember', 'last', 'time'}
            words = [word for word in words if word not in common]
            if not words:
                return []
        active = "body IS NOT NULL AND replaced_by IS NULL"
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
            return previous['id']
        # Extract references from new messages only. Later edits and deletions apply to restores too.
        highlights = json.loads(previous['highlights']) if previous else {}
        for row in self.db.execute("SELECT * FROM messages WHERE id>? AND body IS NOT NULL ORDER BY id",
                                   (previous['boundary'] if previous else 0,)):
            if row['role'] == 'user':
                highlights.setdefault('goal', row['id'])
                highlights['latest request'] = row['id']
            if row['role'] == 'assistant':
                highlights['progress'] = row['id']
            for label, pattern in [('constraint', r'必须|禁止|不得|must|never'), ('decision', r'决定|采用|改用|decided|chosen'),
                                   ('pending', r'待办|下一步|未完成|阻塞|todo|blocked|next step')]:
                if re.search(pattern, row['body'], re.I):
                    highlights[label] = row['id']
        cursor = self.db.execute("INSERT INTO snapshots(boundary,reason,created,keep_count,highlights) VALUES (?,?,?,?,?)",
                                 (boundary, reason, utc_now(), keep, json.dumps(highlights)))
        return cursor.lastrowid

    def checkpoint(self, policy: Compression) -> None:
        if policy.mode == 'native':
            return
        if policy.mode in ('replies', 'hybrid'):
            count = self.db.execute("""SELECT count(*) FROM messages WHERE role='assistant'
                AND id>(SELECT coalesce(max(boundary),0) FROM snapshots)""").fetchone()[0]
            if count >= policy.reply_threshold:
                self.snapshot('replies', policy.keep_replies)
        if policy.mode in ('context', 'hybrid') and 'percent' in self.meta:
            above = self.meta['percent'] >= policy.context_percent
            if above and not self.meta.get('above'):
                self.snapshot('context', policy.keep_replies)
            self.meta['above'] = above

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
                result.append(record(item, label=label))
                seen.add(mid)
        for item in self.recent(min(row['keep_count'] * 2, 50), row['boundary']):
            if item['id'] not in seen:
                result.append(record(item))
        return result


def record(row: sqlite3.Row, query: str = "", label: str = "") -> dict:
    return {"id": row['id'], "role": row['role'], "time": row['created'], "label": label or row['label'],
            "text": excerpt(row['body'], query)}
