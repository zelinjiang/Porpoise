import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from porpoise.progress import contract, digests, parse, prompt


class ProgressTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "project"
        self.root.mkdir()
        self.path = self.root / "log.txt"
        self.path.write_text("low tide")
        self.spec = dict(goal="Describe the tides", constraints=["Fictional values only"],
                         acceptance=["Use metres", "Show two readings"])
        self.start = dict(id="first", owner="log", summary="First reading saved")
        self.remaining = dict(id="second", owner="supervisor", summary="Add and check second")
        self.paused = dict(status="paused", completed=[self.start], unfinished=[self.remaining],
                           decisions=["Use a table"], superseded=[], evidence=[],
                           workers=[], uncertain=[],
                           artifacts=["log.txt"], next="Append to log.txt", blockers=[])

    def check(self, data, previous=None):
        return parse(json.dumps(data), self.root, previous)

    def test_contract_is_independent_and_replayed_in_full(self):
        saved = contract(dict(self.spec, project="."))
        self.assertEqual(saved, self.spec)
        self.spec["constraints"].clear()
        self.assertEqual(saved["constraints"], ["Fictional values only"])
        for repair in (True, False):
            message = prompt(saved, self.paused, repair)
            self.assertIn(json.dumps(saved), message)
            self.assertIn(json.dumps(self.paused), message)
            self.assertIn("PAUSE", message)
            if repair:
                self.assertIn("Do not dispatch", message)
                self.assertNotIn("send_message", message)
            else:
                self.assertIn("send_message", message)
                self.assertIn('fork_turns="none"', message)
                self.assertIn("independent", message)

    def test_invalid_contract(self):
        for change in (dict(goal=" "), dict(constraints="none"), dict(acceptance=[]),
                       dict(acceptance=[False]), dict(steps=[]), dict(goal="x" * 32000)):
            with self.subTest(change=list(change)), self.assertRaises(RuntimeError):
                contract(dict(self.spec, **change))

    def test_prompt_and_later_updates_survive_replay_and_repair(self):
        original = '  写 "海潮" 表格\r\n\n# 三行\n'
        saved = contract(original)
        self.assertEqual(saved, {"prompt": original})
        legacy = {k: v for k, v in self.paused.items() if k not in ("workers", "uncertain")}
        update = self.check(dict(self.paused, decisions=["改用清单"],
                                 superseded=["Use a table"]), legacy)
        for repair in (False, True):
            message = prompt(saved, update, repair)
            self.assertIn(json.dumps(saved, ensure_ascii=False), message)
            self.assertIn(json.dumps(update, ensure_ascii=False), message)
            self.assertIn("DRAIN", message)
            if not repair:
                self.assertIn("parallel", message)
                self.assertIn("ESCALATE", message)
                self.assertIn("interrupt_agent", message)

    def test_parallel_receipts_and_interrupted_work(self):
        writer = dict(name="log", task="Save reading", status="completed")
        reviewer = dict(name="check", task="Check readings", status="interrupted")
        paused = dict(self.paused, workers=[writer, reviewer], uncertain=["Review cut short"])
        self.assertEqual(self.check(paused), paused)
        for workers in ([writer, writer], [dict(writer, name="/root/log")],
                        [dict(writer, status="active")], [dict(writer, task="")], [{}]):
            with self.subTest(workers=workers), self.assertRaises(RuntimeError):
                self.check(dict(paused, workers=workers))
        with self.assertRaises(RuntimeError):
            self.check(dict(paused, uncertain=[]))
        for key in ("workers", "uncertain"):
            with self.assertRaises(RuntimeError):
                self.check({k: v for k, v in paused.items() if k != key})

    def test_pause_resume_decision_change_and_completion(self):
        paused = self.check(self.paused)
        resumed = self.check(dict(paused, status="continue", decisions=["Use plain lines"],
                                  superseded=["Use a table"]), paused)
        self.path.write_text("low tide\nhigh tide")
        done = dict(resumed, status="done", unfinished=[], next="",
                    completed=[self.start, dict(self.remaining, owner="append", summary="Added")],
                    evidence=["Verifier counted two readings in metres"])
        self.assertEqual(self.check(done, resumed), done)
        for change in (dict(unfinished=[self.remaining]), dict(evidence=[]),
                       dict(uncertain=["unverified"]),
                       dict(workers=[dict(name="log", task="save", status="partial")]),
                       dict(next="more"), dict(blockers=["not checked"])):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.check(dict(done, **change), resumed)

    def test_inconsistent_or_incomplete_handoff(self):
        other = dict(id="third", owner="supervisor", summary="Check")
        for change in (dict(status="unknown"), dict(status="blocked"), dict(next=""),
                       dict(unfinished=[]), dict(unfinished=[other]),
                       dict(unfinished=[self.start]), dict(unfinished=[other, other]),
                       dict(unfinished=[dict(self.remaining, owner="")]),
                       dict(completed=[]), dict(completed=[dict(self.start, summary="redo")]),
                       dict(artifacts=[]), dict(decisions=[]), dict(superseded=["Use a table"]),
                       dict(evidence=[{}]), dict(transcript="unexpected")):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.check(dict(self.paused, **change), self.paused)
        blocked = dict(self.paused, status="blocked", blockers=["Missing readings"])
        self.assertEqual(self.check(blocked, self.paused), blocked)
        conflicting = '{"status":"done",' + json.dumps(self.paused)[1:]
        for bad in ("incomplete", "[]", "x" * 32001, conflicting):
            with self.assertRaises(RuntimeError):
                parse(bad, self.root, None)

    def test_evidence_files_stay_inside_project_and_detect_changes(self):
        saved = digests(self.paused, self.root)
        self.assertEqual(saved, {"log.txt": hashlib.sha256(b"low tide").hexdigest()})
        self.path.write_text("changed")
        self.assertNotEqual(saved, digests(self.paused, self.root))
        outside = self.root.parent / "outside"
        self.path.rename(outside)
        self.path.symlink_to(outside)
        with self.assertRaises(RuntimeError):
            digests(self.paused, self.root)
        for name in ("log.txt", "missing", ".", str(outside), "../outside", "bad\0name"):
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                self.check(dict(self.paused, artifacts=[name]))
