"""Repeatable offline retrieval checks against a synthetic coding session."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from time import perf_counter

from .history_query import run as history_run
from .memory import journal
from .transcript import sync


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    index = min(len(values) - 1, int(round((len(values) - 1) * percentile)))
    return round(values[index], 3)


def _write_rollout(path: Path, count: int) -> None:
    rows = [{'type': 'session_meta', 'payload': {'id': 'benchmark'}},
            {'type': 'task_started', 'payload': {'turn_id': 'turn-0'}}]
    for turn in range(count):
        rows.extend((
            {'type': 'event_msg', 'payload': {'type': 'user_message',
                                               'message': f'历史检查 module_{turn}'}},
            {'type': 'event_msg', 'payload': {'type': 'agent_message',
                                               'message': f'Updated module_{turn}.py and ran check_{turn}.',
                                               'turn_id': f'turn-{turn}'}},
        ))
    with path.open('w', encoding='utf-8') as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')


def benchmark_metrics() -> dict:
    """Return repeatable retrieval, indexing and injection measurements."""
    cases = [
        ('数据库连接池上限为16', '之前的数据库连接池上限是多少'),
        ('WebSocket 心跳超时调整为45秒', 'WebSocket 心跳如何处理'),
        ('支持的最低 Python 版本为 3.10', '之前的 Python 版本要求'),
        ('证书加载位置 config/tls.crt', 'config/tls.crt'),
        ('The retry handler is reopen_stream_v2', 'reopen_stream_v2'),
        ('Request failed with ERR_CACHE_STALE', 'ERR_CACHE_STALE'),
        ('登录令牌设置为半小时过期', '认证凭据有效期'),
        ('Run make verify to check code', 'how do we validate the implementation'),
    ]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        log = root / 'rollout.jsonl'
        _write_rollout(log, 1000)
        note_targets = {}
        with journal('benchmark', root) as memory:
            for turn in range(1000):
                if turn % 125 == 0:
                    fact, query = cases[turn // 125]
                    note_targets[query] = memory.add('user', fact)
                else:
                    memory.add('user', f'检查模块 module_{turn} 的连接和版本配置')
                memory.add('assistant', f'Updated module_{turn}.py and ran check_{turn}.')
                if (turn + 1) % 50 == 0:
                    memory.snapshot('benchmark', 20)
        with journal('benchmark', root) as memory:
            started = perf_counter()
            sync(memory, log, 'benchmark')
            initial_sync_ms = (perf_counter() - started) * 1000

        # Measure an incremental append separately from the initial scan.
        with log.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'type': 'event_msg',
                                     'payload': {'type': 'agent_message',
                                                 'message': 'incremental marker',
                                                 'turn_id': 'turn-1000'}},
                                    ensure_ascii=False) + '\n')
        with journal('benchmark', root) as memory:
            started = perf_counter()
            sync(memory, log, 'benchmark')
            incremental_sync_ms = (perf_counter() - started) * 1000

        history_queries = ['module_500', 'module_750', 'incremental marker']
        query_times = []
        query_hits = 0
        for query in history_queries:
            for _ in range(5):
                started = perf_counter()
                result = json.loads(history_run('benchmark', ['search', query], root))
                query_times.append((perf_counter() - started) * 1000)
                if result.get('items'):
                    query_hits += 1

        baseline_times = []
        with journal('benchmark', root) as memory:
            for query in history_queries:
                for _ in range(5):
                    started = perf_counter()
                    memory.db.execute(
                        "SELECT id FROM messages WHERE body IS NOT NULL AND instr(lower(body),lower(?)) "
                        "ORDER BY id DESC LIMIT 3", (query,)).fetchall()
                    baseline_times.append((perf_counter() - started) * 1000)
            injection = json.loads(history_run('benchmark', ['search', 'module_500'], root)).get('items', [])

        index_bytes = sum(path.stat().st_size for path in root.rglob('*.sqlite3'))
        return {
            'history': {
                'events': 2001,
                'top3_hits': query_hits,
                'top3_total': len(history_queries) * 5,
                'initial_sync_ms': round(initial_sync_ms, 3),
                'incremental_sync_ms': round(incremental_sync_ms, 3),
                'query_p50_ms': _percentile(query_times, 0.50),
                'query_p95_ms': _percentile(query_times, 0.95),
                'injection_bytes': len(json.dumps(injection, ensure_ascii=False).encode('utf-8')),
            },
            'baseline': {
                'message_scan_p50_ms': _percentile(baseline_times, 0.50),
                'message_scan_p95_ms': _percentile(baseline_times, 0.95),
            },
            'index_bytes': index_bytes,
        }


def benchmark() -> str:
    cases = [
        ('数据库连接池上限为16', '之前的数据库连接池上限是多少'),
        ('WebSocket 心跳超时调整为45秒', 'WebSocket 心跳如何处理'),
        ('支持的最低 Python 版本为 3.10', '之前的 Python 版本要求'),
        ('证书加载位置 config/tls.crt', 'config/tls.crt'),
        ('The retry handler is reopen_stream_v2', 'reopen_stream_v2'),
        ('Request failed with ERR_CACHE_STALE', 'ERR_CACHE_STALE'),
        ('登录令牌设置为半小时过期', '认证凭据有效期'),
        ('Run make verify to check code', 'how do we validate the implementation'),
    ]
    with tempfile.TemporaryDirectory() as directory, journal('benchmark', Path(directory)) as memory:
        expected = {}
        for turn in range(1000):
            if turn % 125 == 0:
                fact, query = cases[turn // 125]
                expected[query] = memory.add('user', fact)
            else:
                memory.add('user', f'检查模块 module_{turn} 的连接和版本配置')
            memory.add('assistant', f'Updated module_{turn}.py and ran check_{turn}.')
            if (turn + 1) % 50 == 0:
                memory.snapshot('benchmark', 20)
        hits = 0
        elapsed = []
        missed = []
        for query, target in expected.items():
            start = perf_counter()
            results = memory.search(query, 3, automatic=True)
            elapsed.append((perf_counter() - start) * 1000)
            if any(row['id'] == target for row in results):
                hits += 1
            else:
                missed.append(query)
        metrics = benchmark_metrics()
        return (f'Synthetic lexical retrieval, 1000 turns, 20 snapshots, top-3 hits: {hits}/{len(cases)}; '
                f'max search: {max(elapsed):.1f} ms; missed: {", ".join(missed) or "none"}\n'
                f'History metrics: {json.dumps(metrics, ensure_ascii=False, sort_keys=True)}')
