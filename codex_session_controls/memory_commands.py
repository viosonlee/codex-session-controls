"""Inspection and management commands for the local memory stores."""
from __future__ import annotations

from pathlib import Path

from .install import registered
from .lifecycle import EVENTS
from .memory import Memory, excerpt, journal, open_memory, shared_path
from .state import SessionState, last_hook_failure


def _id(args: list[str]) -> int:
    if len(args) != 1 or not args[0].isdecimal() or not 0 < int(args[0]) < 2**63:
        raise ValueError('expected a positive ID')
    return int(args[0])


def _manage(memory: Memory, args: list[str]) -> str:
    action = args[0].lower() if args else 'list'
    query = ''
    if action == 'set' and len(args) >= 3:
        key = memory.add('note', ' '.join(args[2:]), label=args[1])
        if key is None or not args[1].strip():
            raise ValueError('usage: memory set KEY TEXT')
        return f'saved #{key} ({args[1]})'
    if action == 'forget':
        key = _id(args[1:])
        memory.forget(key)
        return f'forgot #{key}'
    if action == 'show':
        row = memory.db.execute('SELECT * FROM messages WHERE id=? AND body IS NOT NULL', (_id(args[1:]),)).fetchone()
        if not row:
            raise ValueError('memory not found')
        status = f"replaced by #{row['replaced_by']}" if row['replaced_by'] else 'active'
        return f"#{row['id']} {row['created']} {row['role']} {row['label']} ({status})\n{row['body']}"
    if action == 'list' and len(args) <= 1:
        rows = memory.recent()
    elif action == 'search' and len(args) > 1:
        query = ' '.join(args[1:]).strip()
        if not query:
            raise ValueError('missing query')
        rows = memory.search(query, 10)
    else:
        raise ValueError('usage: memory list | set KEY TEXT | show ID | forget ID | search TEXT')
    return '\n'.join(f"#{row['id']} {row['role']} {row['label']} {excerpt(row['body'], query, 200)}"
                      for row in rows if row['label'] != 'pirten_review') or 'no matches'


def run(state: SessionState, tokens: list[str], root: Path, cwd: Path) -> str:
    action = tokens[0].lower()
    args = tokens[1:]
    if action == 'memory' and state.scope != 'session':
        with open_memory(shared_path(state.scope, root, cwd)) as shared:
            return _manage(shared, args)
    with journal(state.session_id, root) as memory:
        db = memory.db
        if (memory.meta.get('last_event') == 'SessionEnd'
                and ((action == 'memory' and args and args[0].lower() == 'set')
                     or (action == 'snapshot' and not args))):
            memory.meta['storage_active'] = True
        if action == 'memory':
            return _manage(memory, args)
        if action == 'snapshot':
            if not args:
                return f"snapshot #{memory.snapshot('manual', state.compression.keep_replies)}"
            if args == ['list']:
                rows = db.execute('SELECT * FROM snapshots ORDER BY id DESC LIMIT 20')
                return '\n'.join(f"#{r['id']} {r['created']} {r['reason']} through message #{r['boundary']}" for r in rows) or 'no snapshots'
            raise ValueError('usage: snapshot [list]')
        if action == 'restore':
            key = _id(args)
            if not state.recall or state.compression.mode == 'native':
                raise ValueError('enable session controls and recall before restoring')
            if not memory.restore(key):
                raise ValueError('snapshot missing or empty')
            memory.meta['restore'] = key
            return f'snapshot #{key} queued for the next prompt'
        if action == 'recall' and args == ['last']:
            refs = memory.meta.get('last_recall', [])
            if any('#' in ref for ref in refs):
                from .history_access import access
                with access(state.session_id, root, cwd) as grants:
                    refs = [ref for ref in refs if '#' not in ref or
                            ref.removeprefix('history:').partition('#')[0] in grants]
            return ', '.join(refs) or 'no recall'
        if action == 'doctor':
            active = registered()
            missing = ', '.join(name for name in EVENTS if name not in active) or 'none'
            times = memory.meta.get('hook_times', {})
            observed = ', '.join(f"{name} {times[name]}" for name in EVENTS if name in times)
            failure = last_hook_failure(state.session_id, root)
            detail = ('{event} {category} {at}'.format(**failure) if failure and
                      all(k in failure for k in ('event', 'category', 'at')) else 'none')
            return '\n'.join([f'missing hooks: {missing}', 'Review trust with /hooks in Codex.',
                              f"pirten: {state.pirten.mode}; max attempts: {state.pirten.max_attempts}; block subagents on match: {'on' if state.pirten.block_subagents else 'off'}",
                              f"last event: {memory.meta.get('last_event', 'none')}",
                              f"last successful hooks: {observed or 'none'}",
                              f"last hook failure: {detail}",
                              f"transcript: {'seen' if 'cursor' in memory.meta else 'unavailable'}",
                              f"index: {'FTS5' if memory.fts else 'scan'}", f'state: {root}'])
        messages = db.execute('SELECT count(*) FROM messages WHERE body IS NOT NULL').fetchone()[0]
        snapshots = db.execute('SELECT count(*) FROM snapshots').fetchone()[0]
        return (f"messages: {messages}, snapshots: {snapshots}, queries: {memory.meta.get('queries', 0)}, "
                f"deliveries: {memory.meta.get('hits', 0)}")
