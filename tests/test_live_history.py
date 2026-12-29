"""Optional read-only integration check on a completed synthetic V2 run."""
import os
from pathlib import Path
import unittest

from porpoise.journal import Journal
from porpoise import progress
from porpoise.mission import collect, idle, reconcile, verifier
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
            self.assertTrue(verifier(server, state, state["verification"]["child"]))
            if os.getenv("PORPOISE_TEST_ISOLATED"):
                page = server.call("thread/list", cwd=str(journal.project), limit=100,
                                   sourceKinds=["cli", "vscode", "exec", "appServer", "subAgent",
                                                "subAgentThreadSpawn", "subAgentReview",
                                                "subAgentCompact", "subAgentOther", "unknown"])
                self.assertFalse(page.get("nextCursor"))
                self.assertEqual({t["id"] for t in page["data"] if not t["parentThreadId"]},
                                 {state["supervisor"]})
                # Project listings can omit every subagent. Compare recorded
                # receipts to all worker events in this isolated supervisor.
                self.assertLessEqual({t["id"] for t in page["data"] if t["parentThreadId"]},
                                     set(state["workers"]))
                history = server.call("thread/read", threadId=state["supervisor"],
                                      includeTurns=True)["thread"]["turns"]
                seen = set()
                previous = None
                before_reset = set()
                for turn in history:
                    stopping = False
                    if all(item["type"] == "contextCompaction" for item in turn["items"]):
                        continue
                    for item in turn["items"]:
                        if item["type"] == "userMessage":
                            stopping |= any(part.get("text", "").startswith(("DRAIN now.", "PAUSE now."))
                                            for part in item["content"])
                        if item["type"] == "subAgentActivity":
                            if item["kind"] == "started":
                                self.assertFalse(stopping)
                            self.assertNotIn(item["agentThreadId"], before_reset)
                            seen.add(item["agentThreadId"])
                    if stopping:
                        before_reset.update(seen)
                    if os.getenv("PORPOISE_TEST_HANDOFF"):
                        # For the isolated fixtures that retain every partial
                        # file, check native receipts against each handoff.
                        batch = dict(supervisor=state["supervisor"], workers={})
                        verified = collect(server, batch, turn)
                        previous = progress.parse(final_answer(turn["items"]), journal.project, previous)
                        names = {w["path"].split("/")[-1] for w in batch["workers"].values()}
                        self.assertEqual(names, {w["name"] for w in previous["workers"]})
                        if batch["forced"]:
                            self.assertTrue(previous["uncertain"] and previous["unfinished"])
                        if previous["status"] == "done":
                            self.assertTrue(verified)
                self.assertEqual(seen, set(state["workers"]))
                if previous:
                    self.assertEqual(previous, state["progress"])
