"""Repeatable offline retrieval checks against a synthetic coding session."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from time import perf_counter

from . import lifecycle
from .history_access import DENIED, change as change_access
from .history_query import run as history_run
from .memory import Memory, journal
from .transcript import sync


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    index = min(len(values) - 1, int(round((len(values) - 1) * percentile)))
    return round(values[index], 3)


_QUERIES = {
    'chinese': '数据库连接池',
    'code': 'reopen_stream_v2',
    'long_log': 'ERR_TAIL_CHECK',
    'cross_session': 'remote_build_marker',
}
_REPEATS = 5


def _write_rollout(path: Path, count: int) -> None:
    """Label the expected source records independently of search results."""
    with path.open('w', encoding='utf-8') as stream:
        print(json.dumps({'type': 'session_meta', 'payload': {'id': 'benchmark'}}), file=stream)
        for turn in range(count):
            user = dict(type='user_message', message=f'历史检查 module_{turn}')
            answer = dict(type='agent_message', message=f'Updated module_{turn}.py and ran check_{turn}.')
            if turn == count // 2:
                user.update(id='chinese', message='数据库连接池上限为16')
            if turn == count * 3 // 4:
                answer.update(id='code', message='The retry handler is reopen_stream_v2')
            for payload in (user, answer):
                payload['turn_id'] = f'turn-{turn}'
                print(json.dumps(dict(type='event_msg', payload=payload), ensure_ascii=False), file=stream)


def _top3_hit(items: list[dict], expected: str) -> bool:
    return any(item.get('ref') == expected for item in items[:3])


def _measure_search(root: Path, case: str, expected: str, times: list[float]) -> bool:
    # Repeated timings do not increase the number of distinct quality cases.
    hits = []
    for _ in range(_REPEATS):
        started = perf_counter()
        result = json.loads(history_run('benchmark', ['search', _QUERIES[case], '--limit', '3'], root))
        times.append((perf_counter() - started) * 1000)
        hits.append(_top3_hit(result['items'], expected))
    return all(hits)


def _denied(root: Path, ref: str) -> bool:
    try:
        history_run('benchmark', ['show', ref], root)
    except ValueError as exc:
        if str(exc) != DENIED:
            raise
        return True
    return False


def _reference(memory: Memory, session: str, case: str) -> str:
    row = memory.db.execute('SELECT id FROM history_events WHERE source_id=?', (case,)).fetchone()
    if row is None:
        raise ValueError(f'benchmark source event missing for {case}')
    return f'{session}#{row[0]}'


def _cross_session(root: Path, times: list[float]) -> tuple[bool, bool, bool]:
    log = root / 'source.jsonl'
    with log.open('w', encoding='utf-8') as stream:
        print(json.dumps(dict(type='session_meta', payload=dict(id='source'))), file=stream)
        payload = dict(type='agent_message', id='cross_session', message='Result: remote_build_marker')
        print(json.dumps(dict(type='event_msg', payload=payload)), file=stream)
    with journal('source', root) as memory:
        sync(memory, log, 'source')
        remote = _reference(memory, 'source', 'cross_session')
    before = _denied(root, remote)
    change_access('benchmark', ['grant', 'source'], root, root)
    matched = _measure_search(root, 'cross_session', remote, times)
    change_access('benchmark', ['revoke', 'source'], root, root)
    return matched, before, _denied(root, remote)


def benchmark_metrics() -> dict:
    """Measure fresh indexes, verified queries and a real prompt hook in an isolated directory."""
    if os.environ.get('CODEX_SESSION_CONTROLS_HISTORY') == '0':
        return {'history': {'enabled': False}}
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        log = root / 'rollout.jsonl'
        _write_rollout(log, 1000)
        with journal('benchmark', root) as memory:
            started = perf_counter()
            sync(memory, log, 'benchmark')
            initial_sync_ms = (perf_counter() - started) * 1000

        # The incremental event is a long tool output with its only match at the end.
        output = '检查进度 🧪 build step passed\n' * 2048 + 'ERR_TAIL_CHECK'
        with log.open('a', encoding='utf-8') as stream:
            payload = dict(type='function_call_output', id='long_log', call_id='check', output=output)
            print(json.dumps(dict(type='response_item', payload=payload), ensure_ascii=False), file=stream)
        baseline_times = []
        with journal('benchmark', root) as memory:
            started = perf_counter()
            sync(memory, log, 'benchmark')
            incremental_sync_ms = (perf_counter() - started) * 1000
            events = memory.db.execute('SELECT count(*) FROM history_events').fetchone()[0]
            targets = {case: _reference(memory, 'benchmark', case)
                       for case in ('chinese', 'code', 'long_log')}
            # Only ordinary messages are available to this scan, not tool results or grants.
            for case in ('chinese', 'code'):
                for _ in range(_REPEATS):
                    started = perf_counter()
                    memory.db.execute(
                        "SELECT id FROM messages WHERE body IS NOT NULL AND instr(lower(body),lower(?)) "
                        "ORDER BY id DESC LIMIT 3", (_QUERIES[case],)).fetchall()
                    baseline_times.append((perf_counter() - started) * 1000)

        index_bytes = memory.session_db_path.stat().st_size
        query_times = []
        cases = {case: _measure_search(root, case, ref, query_times) for case, ref in targets.items()}
        response = lifecycle.handle(dict(hook_event_name='UserPromptSubmit', session_id='benchmark',
                                         turn_id='question', prompt='之前数据库连接池上限是多少？',
                                         transcript_path=str(log), cwd=str(root)), root)
        injection = response.get('hookSpecificOutput', {}).get('additionalContext', '')

        cases['cross_session'], before, after = _cross_session(root, query_times)

        return {
            'history': {
                'events': events,
                'cases': cases,
                'top3_hits': sum(cases.values()),
                'top3_total': len(cases),
                'query_samples': len(query_times),
                'denied_before_grant': before,
                'denied_after_revoke': after,
                'initial_sync_ms': round(initial_sync_ms, 3),
                'incremental_sync_ms': round(incremental_sync_ms, 3),
                'query_p50_ms': _percentile(query_times, 0.50),
                'query_p95_ms': _percentile(query_times, 0.95),
                'injection_bytes': len(injection.encode('utf-8')),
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
