"""Optional read-only integration check on a completed synthetic V2 run."""
import os
from pathlib import Path
import unittest

from porpoise.journal import Journal
from porpoise import progress
from porpoise.mission import idle, reconcile
from porpoise.members import family
from porpoise.native import Native
from porpoise.server import final_answer


@unittest.skipUnless(os.getenv("PORPOISE_TEST_RUN"), "No completed synthetic run supplied")
class LiveHistoryTest(unittest.TestCase):
    def test_native_history_and_worker_receipts(self):
        journal = Journal(Path(os.environ["PORPOISE_TEST_PROJECT"]))
        state = journal.snapshot(os.environ["PORPOISE_TEST_RUN"])
        self.assertEqual((state["version"], state["status"]), (2, "done"))
        with Native(journal.project) as server:
            reconcile(server, state)
            self.assertEqual(state["status"], "done")
            self.assertNotIn("changed", state)
            for worker, receipt in state["workers"].items():
                turns = idle(server, worker, receipt["parent"])
                self.assertEqual(turns[-1]["id"], receipt["turn"])
                self.assertEqual(turns[-1]["status"], receipt.get("status", "completed"))
            self.assertEqual(set(family(server, state["supervisor"])), set(state["workers"]))
            if os.getenv("PORPOISE_TEST_HANDOFF"):
                turn = idle(server, state["supervisor"])[-1]
                result = progress.parse(final_answer(turn["items"]), journal.project)
                self.assertEqual(result["status"], "done")
