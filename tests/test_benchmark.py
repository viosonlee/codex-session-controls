import json
import os
import unittest
from unittest.mock import patch

from codex_session_controls import benchmark, lifecycle


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, CODEX_SESSION_CONTROLS_HISTORY='1')
        env.start()
        self.addCleanup(env.stop)

    def test_history_metrics_report_quality_and_cost_dimensions(self):
        result = benchmark.benchmark_metrics()
        history = result['history']
        self.assertEqual(history['events'], 2001)
        self.assertEqual(history['top3_hits'], history['top3_total'])
        self.assertEqual(history['top3_total'], 4)
        self.assertEqual(set(history['cases']), {'chinese', 'code', 'long_log', 'cross_session'})
        self.assertTrue(all(history['cases'].values()))
        self.assertGreater(history['query_samples'], history['top3_total'])
        self.assertTrue(history['denied_before_grant'])
        self.assertTrue(history['denied_after_revoke'])
        self.assertGreater(history['initial_sync_ms'], 0)
        self.assertGreater(history['incremental_sync_ms'], 0)
        self.assertGreaterEqual(history['query_p95_ms'], history['query_p50_ms'])
        self.assertGreater(history['injection_bytes'], 0)
        self.assertLessEqual(history['injection_bytes'], lifecycle.MAX_BYTES)
        self.assertGreater(result['index_bytes'], 0)
        self.assertGreater(result['baseline']['message_scan_p95_ms'], 0)

    def test_nonempty_unrelated_results_never_score_and_hook_bytes_are_measured(self):
        unrelated = json.dumps({'items': [{'ref': 'other#1'}]})
        context = '历史🧪\n'
        with patch.object(benchmark, 'history_run', return_value=unrelated), \
                patch.object(lifecycle, 'handle', return_value={
                    'hookSpecificOutput': {'additionalContext': context}}):
            history = benchmark.benchmark_metrics()['history']
        self.assertEqual(history['top3_hits'], 0)
        self.assertFalse(history['denied_after_revoke'])
        self.assertEqual(history['injection_bytes'], len(context.encode('utf-8')))

    def test_only_first_three_full_references_count(self):
        items = [{'ref': 'other#1'}, {'ref': 'one#2'}, {'ref': 'one#3'}, {'ref': 'one#1'}]
        self.assertFalse(benchmark._top3_hit(items, 'one#1'))
        self.assertTrue(benchmark._top3_hit(items, 'one#3'))
        self.assertFalse(benchmark._top3_hit([], 'one#1'))

    def test_event_count_comes_from_the_index(self):
        write = benchmark._write_rollout
        with patch.object(benchmark, '_write_rollout', side_effect=lambda path, count: write(path, 10)):
            history = benchmark.benchmark_metrics()['history']
        self.assertEqual(history['events'], 21)
        self.assertEqual(history['top3_hits'], 4)

    def test_disabled_history_reports_no_synthetic_hits(self):
        with patch.dict(os.environ, CODEX_SESSION_CONTROLS_HISTORY='0'):
            self.assertEqual(benchmark.benchmark_metrics(), {'history': {'enabled': False}})


if __name__ == '__main__':
    unittest.main()
