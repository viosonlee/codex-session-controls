import unittest

from codex_session_controls.benchmark import benchmark_metrics


class BenchmarkTests(unittest.TestCase):
    def test_history_metrics_report_quality_and_cost_dimensions(self):
        result = benchmark_metrics()
        history = result['history']
        self.assertEqual(history['events'], 2001)
        self.assertEqual(history['top3_hits'], history['top3_total'])
        self.assertGreater(history['initial_sync_ms'], history['incremental_sync_ms'])
        self.assertGreaterEqual(history['query_p95_ms'], history['query_p50_ms'])
        self.assertGreater(history['injection_bytes'], 0)
        self.assertGreater(result['index_bytes'], 0)
        self.assertGreater(result['baseline']['message_scan_p95_ms'], 0)


if __name__ == '__main__':
    unittest.main()
