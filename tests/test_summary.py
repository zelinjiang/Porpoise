"""Small native record fixtures, no account or model access."""
import json
from pathlib import Path
import re
import tempfile
import unittest

from porpoise import summary


class RunSummaryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = dict(started=0, finished=50, five_windows=0, status="done",
                          supervisor="main", head="two", workers={"child": dict(turn="one", status="completed")},
                          history_paths={})
        self.turn("main", "one", 1, 8, 20, 10)
        self.turn("child", "one", 2, 11, 100, 95)
        self.turn("main", "two", 31, 41, 30, 30, prior=20)

    def turn(self, tid, turn, start, end, inputs, cached, prior=0):
        path = self.root / tid
        self.state["history_paths"][tid] = str(path)
        delta = dict(input_tokens=inputs, cached_input_tokens=cached, output_tokens=2)
        cumulative = dict(input_tokens=inputs + prior, cached_input_tokens=cached + prior // 2,
                          output_tokens=4 if prior else 2)
        record = dict(type="token_usage_record",
                      payload=dict(thread_id=tid, turn_id=turn, response_id=tid + turn,
                                   usage=delta, thread_token_usage=cumulative))
        with path.open("a") as stream:
            for second, kind in [(start, "task_started"), (end, "task_complete")]:
                event = dict(timestamp=f"1970-01-01T00:00:{second:02d}.000Z", type="event_msg",
                             payload=dict(type=kind, turn_id=turn))
                print(json.dumps(event), file=stream)
                if second == start:
                    for row in (record, record, dict(type="event_msg", payload=dict(type="token_count"))):
                        print(json.dumps(row), file=stream)

    def test_restored_history_deduplicates_and_merges_overlapping_work(self):
        summary.observe_window(self.state, 20, 1)
        summary.observe_window(self.state, 21, 5)
        state = json.loads(json.dumps(self.state))
        summary.observe_window(state, 60, 31)
        self.turn("main", "later", 51, 52, 5, 0)
        work, roles = summary.measure(state)
        self.assertEqual(work, 20)
        self.assertEqual(roles, (summary.Usage(2, 50, 40, 4), summary.Usage(1, 100, 95, 2)))
        text = summary.render(state, 80, True)
        plain = re.sub(r"\033\[[0-9;]+m", "", text)
        self.assertEqual({len(line) for line in plain.splitlines()}, {80})
        self.assertIn("40.0% / 60.0%", plain)
        self.assertIn("2 windows (1 reset)", plain)
        self.assertIn("150  ·  90.00% cache hit", plain)
        self.assertIn("50  (33.33%)  ·  80.00%", plain)
        self.assertIn("\033[95m" + "█" * 19 + "\033[0m\033[95;101m▎", text)
        self.assertIn("\033[91m████", text)
        self.assertIn("\033[95m" + "█" * 45, text)
        self.assertNotIn("\033", summary.render(state, 80, False))
        self.assertNotIn("█", summary.render(state, 40, True))

    def test_incomplete_coverage_and_non_interrupted_workers(self):
        self.state["workers"]["child"]["status"] = "failed"
        self.state["status"] = "cancelled"
        path = self.root / "main"
        path.write_text(path.read_text().replace('"input_tokens": 50', '"input_tokens": 51'))
        text = summary.render(self.state, 80, False)
        self.assertIn("Task stopped by user", text)
        self.assertIn("Interrupted: 0", text)
        self.assertIn("Failed: 1", text)
        self.assertIn("Unavailable", text)
        self.assertIsNone(summary.measure(self.state)[1])
        self.state["history_paths"].clear()
        self.assertEqual(summary.measure(self.state), (None, None))
