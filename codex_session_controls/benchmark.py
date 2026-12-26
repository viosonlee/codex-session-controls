"""Repeatable offline retrieval checks against a synthetic coding session."""
from __future__ import annotations

from pathlib import Path
import tempfile
from time import perf_counter

from .memory import journal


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
        return (f'Synthetic lexical retrieval, 1000 turns, 20 snapshots, top-3 hits: {hits}/{len(cases)}; '
                f'max search: {max(elapsed):.1f} ms; missed: {", ".join(missed) or "none"}')
