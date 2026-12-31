import unittest
from unittest.mock import Mock, call, patch

from porpoise import quota
from porpoise.server import Server
from tests.test_quota import response


def snapshot(five, week):
    return {"five": {"remaining": five, "reset": 2000},
            "week": {"remaining": week, "reset": 3000}}


class QuotaTests(unittest.TestCase):
    def test_nearest_floor_controls_quadratic_polling(self):
        for reserve in (10, 50):
            for margin, expected in ((-1, 10), (0, 10), (15, 22.5), (30, 60), (40, 60)):
                self.assertEqual(quota.poll_seconds(snapshot(reserve + margin, 100), reserve),
                                 expected)
                self.assertEqual(quota.poll_seconds(snapshot(100, 5 + margin), reserve),
                                 expected)

    def test_stop_and_recheck_both_windows(self):
        for reserve in (10, 50):
            for five, week, wake in ((reserve + 1, 6, None), (reserve, 6, 2180),
                                     (reserve + 1, 5, 3180), (reserve - 1, 4, 3180)):
                current = snapshot(five, week)
                self.assertEqual(quota.limited(current, reserve), wake is not None)
                self.assertTrue(quota.draining(current, reserve))
                self.assertEqual(quota.recheck_at(current, reserve), wake or 2180)

    def test_context_includes_cache_and_compaction_estimates(self):
        usage = {"last": {"totalTokens": 700, "inputTokens": 650, "cachedInputTokens": 600},
                 "modelContextWindow": 1000, "total": {"totalTokens": 50000}}
        self.assertEqual(quota.context_percent(usage), 70)
        usage["last"] = {"totalTokens": 345, "inputTokens": 0, "cachedInputTokens": 0}
        self.assertEqual(quota.context_percent(usage), 34.5)

    def test_no_inferred_context(self):
        for usage in (None, {}, {"last": {"totalTokens": 123}},
                      {"last": {}, "modelContextWindow": 500}):
            with self.assertRaises(ValueError):
                quota.context_percent(usage)
        for total, window in ((True, 500), (0, 500), (501, 500), (-1, 500), (1, False), (1, 0), (1, -1)):
            with self.assertRaises(ValueError):
                quota.context_percent({"last": {"totalTokens": total}, "modelContextWindow": window})

    @patch("porpoise.quota.time.sleep")
    def test_retry_only_transient_failures(self, sleep):
        server = Mock()
        server.limits.side_effect = [TimeoutError(), RuntimeError("HTTP 429"), snapshot(60, 80)]
        self.assertEqual(quota.read_limits(server), snapshot(60, 80))
        self.assertEqual(sleep.call_args_list, [call(10), call(20)])
        sleep.reset_mock()
        server.limits.side_effect = ConnectionResetError()
        with self.assertRaises(ConnectionResetError):
            quota.read_limits(server)
        self.assertEqual(sleep.call_args_list, [call(10), call(20), call(40)])

    @patch("porpoise.quota.time.sleep")
    def test_stale_or_unauthorized_reads_do_not_retry(self, sleep):
        server = Server(".")
        server.call = Mock(return_value=response())
        with self.assertRaisesRegex(ValueError, "stale"):
            quota.read_limits(server)
        server.call.side_effect = RuntimeError("Unauthorized")
        with self.assertRaisesRegex(RuntimeError, "Unauthorized"):
            quota.read_limits(server)
        sleep.assert_not_called()

    def test_drain_edge_and_high_reserves(self):
        for reserve, line in ((0, 10), (10, 20), (50, 60), (90, 100)):
            self.assertTrue(quota.draining(snapshot(line, 80), reserve))
            if line < 100:
                self.assertFalse(quota.draining(snapshot(line + 1, 80), reserve))
            self.assertEqual(quota.recheck_at(snapshot(line, 5), reserve), 3180)
