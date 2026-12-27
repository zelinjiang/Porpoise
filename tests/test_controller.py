"""Offline controller tests. No Codex calls."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

from porpoise.controller import advance, activity, validate
from porpoise.journal import Journal


def events(name="count"):
    return [dict(type="subAgentActivity", kind=k, agentThreadId="worker",
                 agentPath="/root/" + name) for k in ("started", "completed")]


def snapshot(five):
    return dict(five=dict(remaining=five, reset=1100), week=dict(remaining=90, reset=2000))


class ControllerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.project = root / "target"
        self.project.mkdir()
        env = patch.dict(os.environ, PORPOISE_HOME=str(root / "state"))
        env.start()
        self.addCleanup(env.stop)
        self.journal = Journal(self.project)
        self.run_id = uuid.uuid4().hex

    def init(self, fixture="arithmetic.json"):
        spec = json.loads((Path(__file__).resolve().parents[1] / "examples" / fixture).read_text())
        validate(spec)
        state = dict(spec, version=1, status="ready", project=str(self.project),
                     run=self.run_id, completed={}, deadline=4000, simulate_after=None)
        self.journal.start(state)
        return state

    def test_duplicate_and_missing_child(self):
        self.assertEqual(activity(events(), "count"), "worker")
        for items in [events() * 2, events()[:1], events("wrong")]:
            with self.assertRaises(RuntimeError):
                activity(items, "count")

    @patch("porpoise.controller.Server")
    @patch("porpoise.controller.time.time", return_value=1000)
    def test_uncertain_restart(self, now, server):
        with self.journal as j:
            state = self.init()
            j.save(dict(state, status="running", active=dict(step="count")))
        with self.journal as j, self.assertRaisesRegex(RuntimeError, "uncertain"):
            advance(j, self.run_id, Mock())
        server.assert_not_called()

    @patch("porpoise.controller.Server")
    @patch("porpoise.controller.time.time", return_value=1000)
    @patch("porpoise.controller.time.sleep")
    def test_wait_recheck_and_changed_output(self, sleep, now, factory):
        server = factory.return_value.__enter__.return_value
        server.limits.side_effect = [snapshot(10), snapshot(80), snapshot(80)]
        with self.journal as j:
            self.init("file-handoff.json")
            advance(j, self.run_id, Mock(), once=True)
            self.assertEqual(j.load(self.run_id)["wake"], 1280)
            server.open_thread.assert_not_called()
            sleep.side_effect = lambda _: (self.project / "label.txt").write_text("unexpected")
            with self.assertRaisesRegex(RuntimeError, "already exists"):
                advance(j, self.run_id, Mock())
            sleep.assert_called_once_with(280)
            server.execute.assert_not_called()

    @patch("porpoise.controller.Server")
    @patch("porpoise.controller.time.time", return_value=1000)
    def test_missing_limits(self, now, factory):
        server = factory.return_value.__enter__.return_value
        server.limits.side_effect = ValueError("unavailable")
        with self.journal as j:
            self.init()
            with self.assertRaises(ValueError):
                advance(j, self.run_id, Mock())
            self.assertEqual(j.load(self.run_id)["status"], "ready")
            server.open_thread.assert_not_called()

    @patch("porpoise.controller.Server")
    @patch("porpoise.controller.time.time", return_value=1000)
    @patch("porpoise.controller.time.sleep")
    def test_mock_recovery_preserves_warm_supervisor(self, sleep, now, factory):
        server = factory.return_value.__enter__.return_value
        server.proc.pid = 123
        server.open_thread.return_value = "supervisor"
        good = snapshot(90)
        server.limits.side_effect = [good, good, snapshot(10), good, good, good]
        usage = dict(last=dict(inputTokens=500, cachedInputTokens=490))
        with self.journal as j:
            state = self.init()
            j.save(dict(state, context_threshold=20))
            def answer(name, result):
                receipt = dict(run=self.run_id, step=name, result=result,
                               decisions=state["decisions"])
                items = [dict(e, agentThreadId=name) for e in events(name)]
                items.append(dict(type="agentMessage", phase="final_answer",
                                  text=json.dumps(receipt)))
                return name, items, usage, None
            server.execute.side_effect = [answer("count", "41"), answer("check", "82")]
            server.child_result.side_effect = [("41", "first"), ("82", "second")]
            advance(j, self.run_id, Mock())
            end = j.load(self.run_id)
            self.assertEqual(end["status"], "done")
            self.assertFalse(end["completed"]["check"]["replaced"])
            self.assertNotIn("agentMessage", j.path.read_text())
            sleep.assert_called_once_with(280)
            server.open_thread.assert_called_with("supervisor", False)
            with self.assertRaisesRegex(RuntimeError, "complete"):
                advance(j, self.run_id, Mock())
            self.assertEqual(server.execute.call_count, 2)
