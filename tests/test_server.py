"""Offline App Server protocol tests."""
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from porpoise.server import Server


class ServerTests(unittest.TestCase):
    def test_poll_timeout_blocks(self):
        server = Server(Path.cwd())
        server.call = Mock(return_value={"turn": {"id": "turn"}})
        server.send = Mock()
        clock = [1000]

        def timeout(delay):
            clock[0] += delay
            raise TimeoutError
        server.receive = timeout
        with patch("porpoise.server.time.time", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(RuntimeError, "Quota read timed out"):
                server.execute("thread", [], {"five": {"remaining": 15}, "week": {"remaining": 90}}, 1500)
        server.send.assert_called_once()

    def test_claim_without_file_command(self):
        server = Server(Path.cwd())
        turn = dict(id="t", status="completed", items=[
            dict(type="agentMessage", phase="final_answer", text="PASS")])
        server.call = Mock(side_effect=[dict(data=["a", "b"], nextCursor=None),
                                        dict(thread=dict(id="b", parentThreadId="a", turns=[turn]))])
        with self.assertRaisesRegex(RuntimeError, "Missing command"):
            server.child_result("a", "b", "label.txt")
