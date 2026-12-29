"""Offline V2 scenarios using the real journal and command entry point."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import call, patch

from porpoise import cli, mission
from porpoise.journal import Journal
from porpoise.native import CompactFailure


def snapshot(five):
    return dict(five=dict(remaining=five, reset=1000), week=dict(remaining=60, reset=2000))


def usage(total):
    return dict(last=dict(totalTokens=total), modelContextWindow=100)


def answer(text):
    return dict(type="agentMessage", phase="final_answer", text=text)


class MissionTest(unittest.TestCase):
    def setUp(self):
        base = tempfile.TemporaryDirectory()
        self.addCleanup(base.cleanup)
        root = Path(base.name).resolve()
        self.project = root / "work"
        self.project.mkdir()
        self.spec = "write and check"
        self.threads = {}
        self.steps = []
        self.total = 71
        self.paused = dict(workers=[], uncertain=[], status="paused", completed=[], decisions=[], superseded=[],
                           unfinished=[dict(id="draft", owner="writer", summary="finish")],
                           blockers=[], next="finish", evidence=[], artifacts=["draft"])
        self.patch(patch.dict(os.environ, PORPOISE_HOME=str(root / "state")))
        self.patch(patch("porpoise.cli.report"))
        self.sleep = self.patch(patch("porpoise.mission.time.sleep"))
        self.patch(patch("porpoise.mission.time.time", return_value=500))
        self.server = self.patch(patch("porpoise.mission.Native")).return_value.__enter__.return_value
        self.server.proc.pid = 9999999
        self.server.project = self.project
        self.server.call.side_effect = self.read
        self.server.stop_snapshot = None
        self.server.forced = set()
        self.server.open.side_effect = self.open
        self.server.limits.return_value = snapshot(80)
        self.server.work.side_effect = self.work
        self.server.compact.side_effect = self.compact

    def patch(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def invoke(self, *args):
        with patch.object(sys, "argv", ["porpoise", *map(str, args)]):
            cli.run(cli.parse_args())

    def start(self, *options):
        self.invoke("start", "--prompt", self.spec, "--project", self.project, "--once", *options)

    def state(self):
        journal = Journal(self.project)
        self.run_id = next(d.name for d in journal.root.iterdir() if d.is_dir())
        return journal.snapshot(self.run_id)

    def resume(self):
        self.invoke("resume", self.project, self.run_id, "--once")

    def read(self, method, **params):
        if method == "thread/loaded/list":
            return dict(data=[], nextCursor=None)
        if method == "thread/turns/list":
            return dict(data=self.threads[params["threadId"]]["turns"][-2:][::-1])
        self.assertEqual(method, "thread/read")
        return dict(thread=self.threads[params["threadId"]])

    def thread(self, tid, parent=None):
        self.threads[tid] = dict(id=tid, cwd=str(self.project), parentThreadId=parent,
                                 status=dict(type="idle"), turns=[])

    def open(self, prior, model, effort, readonly=False):
        if not prior:
            prior = "parent" + str(len(self.threads))
            self.thread(prior)
        return prior, model or "fixed"

    def work(self, tid, model, effort, prompt, snapshot, reserve, record):
        turns = self.threads[tid]["turns"]
        turn = "t" + str(len(turns))
        record(turn)
        items = []
        result = self.steps.pop(0)
        if result == "done":
            self.thread("verifier", tid)
            self.threads["verifier"]["turns"].append(dict(
                id="v", status="completed", items=[answer("PASS\nread draft")]))
            items = [dict(type="subAgentActivity", kind=k, agentPath="/root/verify",
                          agentThreadId="verifier") for k in ("started", "completed")]
            result = dict(self.paused, status="done", unfinished=[], next="",
                          completed=self.paused["unfinished"], evidence=["read"],
                          workers=[dict(name="verify", task="check", status="completed")])
        else:
            (self.project / "draft").write_text("saved")
        items.append(answer(json.dumps(result)))
        turns.append(dict(id=turn, status="completed", items=items))
        return turn, usage(self.total), "quota" if self.server.stop_snapshot else None

    def compact(self, tid):
        self.threads[tid]["turns"].append(dict(id="compact", status="completed",
                                               items=[dict(type="contextCompaction")]))
        return "compact", usage(20)

    def boundary(self, *options):
        self.steps = [self.paused, "done"]
        self.server.stop_snapshot = snapshot(10)
        self.server.limits.side_effect = [snapshot(80), snapshot(10)] + [snapshot(80)] * 10
        self.start(*options)
        self.server.stop_snapshot = None
        return self.state()

    def test_compact_before_sleep_and_resume(self):
        state = self.boundary()
        self.assertEqual((state["threshold"], state["reserve"], state["effort"]), (70, 10, "medium"))
        self.assertEqual((state["head"], state["wake"], state["context"]), ("compact", 1180, 20))
        self.sleep.assert_not_called()
        self.resume()
        self.assertEqual(sum(c.args[0] for c in self.sleep.call_args_list), 680)
        self.assertEqual(self.state()["status"], "done")
        args = self.server.work.call_args.args
        self.assertEqual(args[:3], (state["supervisor"], "fixed", "medium"))
        for data in (state["contract"], state["progress"]):
            self.assertIn(json.dumps(data), args[3])

    def test_custom_settings_and_no_compact_at_equality(self):
        self.boundary("--model", "abc", "--reasoning-effort", "high",
                      "--quota-reserve", "50", "--context-threshold", "71")
        self.server.compact.assert_not_called()
        self.resume()
        self.assertEqual(self.server.work.call_args.args[1:3], ("abc", "high"))
        self.assertEqual(self.server.work.call_args.args[5], 50)

    def test_failed_retries_keep_original_by_default(self):
        self.server.compact.side_effect = CompactFailure("busy", True)
        self.boundary()
        self.assertEqual(self.server.compact.call_count, 4)
        self.assertEqual(self.sleep.call_args_list, [call(5), call(10), call(20)])
        self.assertEqual(self.state()["status"], "ready")
        self.server.work.assert_called_once()

    def test_replace_only_after_failure(self):
        self.server.compact.side_effect = CompactFailure("unsupported", False)
        first = self.boundary("--allow-new-thread")
        self.assertEqual(first["status"], "replace")
        self.resume()
        self.assertNotEqual(first["supervisor"], self.state()["supervisor"])
        self.assertEqual(self.server.work.call_args.args[1:3], ("fixed", "medium"))
        self.server.compact.assert_called_once()

    def test_still_long(self):
        def long(tid):
            return self.compact(tid)[0], usage(80)
        self.server.compact.side_effect = long
        self.assertEqual(self.boundary("--allow-new-thread")["status"], "replace")

    def test_lost_reply_after_compaction(self):
        def lost(tid):
            self.compact(tid)
            raise TimeoutError
        self.server.compact.side_effect = lost
        self.boundary("--allow-new-thread")
        self.assertEqual(self.state()["status"], "ready")
        self.server.compact.assert_called_once()
        self.assertEqual(self.state()["head"], "compact")

    def test_changed_artifact_requires_supervisor_reconciliation(self):
        self.boundary()
        (self.project / "draft").write_text("external")
        self.resume()
        self.assertIn('changed paths before planning: ["draft"]', self.server.work.call_args.args[3])
        self.assertEqual(self.state()["status"], "done")

    def test_repair_without_dispatching_workers(self):
        self.steps = ["invalid", self.paused]
        self.start()
        self.assertEqual(self.state()["status"], "repair")
        self.resume()
        self.assertTrue(self.server.open.call_args.kwargs["readonly"])
        self.assertEqual(self.state()["progress"], self.paused)

    def test_crash_after_work_and_damaged_primary(self):
        self.steps = [self.paused]
        def crash(*args):
            self.work(*args)
            raise RuntimeError("crash")
        self.server.work.side_effect = crash
        with self.assertRaisesRegex(RuntimeError, "crash"):
            self.start()
        self.assertEqual(self.state()["status"], "running")
        journal = Journal(self.project)
        (journal.root / self.run_id / "checkpoint.json").write_text("{")
        self.resume()
        self.assertEqual(self.state()["progress"], self.paused)
        self.server.work.assert_called_once()

    def test_missing_completion_is_not_replayed(self):
        self.server.work.side_effect = ConnectionError()
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            self.start()
        self.state()
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            self.resume()
        self.server.work.assert_called_once()

    def test_verifier_variants_and_false_positives(self):
        self.thread("v", "p")
        state = dict(workers={"v": dict(turn="vt", path="/root/verify_2", parent="p")})
        for prefix in ("PASS ", "PASS. ", "PASS:\n", "PASS\n\n", "FAIL ", "PASSING ", "PASS"):
            text = prefix + "saw saved bytes" if prefix != "PASS" else prefix
            self.threads["v"]["turns"] = [dict(id="vt", status="completed", items=[answer(text)])]
            self.assertEqual(mission.verifier(self.server, state, "v"),
                             prefix in ("PASS ", "PASS. ", "PASS:\n", "PASS\n\n"))

    def test_stale_after_wait_does_not_start_work(self):
        self.server.limits.side_effect = [snapshot(5), ValueError("stale"), snapshot(5)]
        self.start()
        self.assertEqual(self.state()["wake"], 1180)
        self.resume()
        self.assertEqual(self.state()["wake"], 1180)
        self.server.work.assert_not_called()
        self.assertEqual(self.sleep.call_args_list, [call(5)] * 136 + [call(15)])

    def test_no_retry_if_unknown_compact_submission(self):
        self.server.compact.side_effect = TimeoutError()
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            self.boundary("--allow-new-thread")
        self.state()
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            self.resume()
        self.server.compact.assert_called_once()

    def test_only_safe_states_cancel(self):
        state = self.boundary()
        self.invoke("cancel", self.project, state["run"])
        self.assertEqual(self.state()["status"], "cancelled")
        with self.assertRaises(RuntimeError):
            self.resume()

    def test_no_successor_with_missing_child_completion(self):
        self.thread("p")
        item = dict(type="subAgentActivity", kind="started", agentPath="/root/w", agentThreadId="w")
        self.thread("w", "p")
        self.threads["w"]["turns"] = [dict(id="tt", status="completed", items=[])]
        with self.assertRaisesRegex(RuntimeError, "Unreconciled"):
            mission.collect(self.server, dict(supervisor="p", workers={}), dict(items=[item]))

    def test_custom_reserve_prevents_first_turn(self):
        self.server.limits.return_value = snapshot(50)
        self.start("--quota-reserve", "50")
        self.assertEqual(self.state()["wake"], 1180)
        self.server.open.assert_not_called()

    def test_unverified_completion_requires_fresh_check(self):
        proposed = dict(self.paused, status="done", unfinished=[], next="",
                        completed=self.paused["unfinished"], evidence=["claimed"])
        self.steps = [proposed]
        self.start()
        state = self.state()
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["progress"]["completed"], proposed["completed"])
        self.assertIn("reverify", state["progress"]["next"])
        self.assertTrue(state["progress"]["unfinished"])

    def test_definite_failure_retry_then_success(self):
        outcomes = iter([CompactFailure("overload", True), None])
        def attempt(tid):
            failure = next(outcomes)
            if failure:
                raise failure
            return self.compact(tid)
        self.server.compact.side_effect = attempt
        state = self.boundary("--allow-new-thread")
        self.assertEqual((state["head"], state["status"]), ("compact", "ready"))
        self.assertEqual(self.server.compact.call_count, 2)

    def test_stop_when_saved_worker_or_supervisor_changes(self):
        self.boundary()
        self.threads[self.state()["supervisor"]]["turns"].append(
            dict(id="external", status="completed", items=[]))
        with self.assertRaisesRegex(RuntimeError, "Supervisor changed"):
            self.resume()
        self.assertIn("Supervisor changed", self.state()["last_error"])
        self.server.work.assert_called_once()

    def test_early_drain_waits_despite_remaining_above_reserve(self):
        self.steps = [self.paused, "done"]
        self.server.stop_snapshot = snapshot(15)
        self.start("--context-threshold", "100")
        self.assertEqual(self.state()["wake"], 1180)
        self.server.stop_snapshot = None
        self.server.limits.return_value = snapshot(15)
        self.resume()
        self.server.work.assert_called_once()
        self.server.limits.return_value = snapshot(100)
        self.resume()
        self.assertEqual(self.state()["status"], "done")

    def test_no_external_compact_during_work_or_completion(self):
        self.total = 99
        self.steps = [dict(self.paused, status="continue"), "done"]
        self.start()
        self.assertIsNone(self.state()["wake"])
        self.server.stop_snapshot = snapshot(10)
        self.resume()
        self.assertEqual(self.state()["status"], "done")
        self.assertIsNone(self.state()["wake"])
        self.server.compact.assert_not_called()

    def test_default_continues_after_high_estimate(self):
        self.server.compact.side_effect = lambda tid: (self.compact(tid)[0], usage(90))
        first = self.boundary()
        self.assertEqual(first["status"], "ready")
        self.resume()
        self.assertEqual(self.state()["supervisor"], first["supervisor"])
        self.assertEqual(self.state()["status"], "done")

    def test_invalid_estimate_never_replaces(self):
        self.server.compact.side_effect = lambda tid: (self.compact(tid)[0], usage(1000))
        first = self.boundary("--allow-new-thread")
        self.assertIsNone(first["context"])
        self.resume()
        self.assertEqual(self.state()["supervisor"], first["supervisor"])

    def test_interrupt_during_compaction_is_terminal(self):
        self.server.compact.side_effect = mission.UserStopped()
        first = self.boundary("--allow-new-thread")
        self.assertEqual(first["status"], "cancelled")
        with self.assertRaises(RuntimeError):
            self.resume()
        self.server.work.assert_called_once()

    def test_live_cancel_during_reset_wait(self):
        first = self.boundary()
        self.sleep.side_effect = lambda _: Journal(self.project).request_cancel(first["run"])
        self.resume()
        self.assertEqual(self.state()["status"], "cancelled")
        self.server.work.assert_called_once()

    def test_manual_stop_during_turn_cannot_resume(self):
        def interrupt(*args):
            turn, _, _ = self.work(*args)
            self.threads[args[0]]["turns"][-1]["status"] = "interrupted"
            raise mission.UserStopped()
        self.steps = [self.paused]
        self.server.work.side_effect = interrupt
        self.start()
        self.assertEqual(self.state()["status"], "cancelled")
        with self.assertRaises(RuntimeError):
            self.resume()
        self.server.work.assert_called_once()
        self.server.compact.assert_not_called()

    def test_external_instruction_is_reconciled_without_replacement(self):
        first = self.boundary()
        self.threads[first["supervisor"]]["turns"].append(
            dict(id="update", status="completed", items=[dict(type="userMessage")]))
        self.steps = [dict(self.paused, decisions=["use two lines"])]
        self.resume()
        self.assertTrue(self.server.open.call_args.kwargs["readonly"])
        self.assertEqual(self.state()["progress"]["decisions"], ["use two lines"])
        self.assertEqual(self.state()["contract"], first["contract"])

    def test_parallel_workers_and_warm_retest(self):
        state = dict(supervisor="p", workers={}, window=1000)
        events = []
        for child in ("one", "two"):
            self.thread(child, "p")
            self.threads[child]["turns"] = [dict(id=child, status="completed", items=[answer("ok")])]
            events.append(dict(type="subAgentActivity", kind="started", agentThreadId=child,
                               agentPath="/root/" + child))
        events += [dict(item, kind="completed") for item in reversed(events)]
        mission.collect(self.server, state, dict(items=events))
        self.assertEqual(len(state["workers"]), 2)
        self.threads["one"]["turns"].append(dict(id="fix", status="completed", items=[answer("ok")]))
        again = dict(items=[dict(events[0], kind="interacted"), events[-1]])
        mission.collect(self.server, state, again)
        self.assertEqual(state["workers"]["one"]["turn"], "fix")
        state["window"] = 2000
        with self.assertRaisesRegex(RuntimeError, "cross-window"):
            mission.collect(self.server, state, again)

    def collect_child_activity(self, event, parent="p"):
        self.thread("north", parent)
        self.threads["north"]["turns"] = [dict(id="nt", status="completed",
                                               items=[event, answer("saved")])]
        items = [dict(type="subAgentActivity", kind=kind, agentThreadId="north",
                      agentPath="/root/north") for kind in ("started", "completed")]
        state = dict(supervisor="p", workers={})
        mission.collect(self.server, state, dict(items=items))
        return state

    def test_child_interaction_with_verified_supervisor(self):
        event = dict(type="subAgentActivity", kind="interacted", agentThreadId="p",
                     agentPath="/root")
        state = self.collect_child_activity(event)
        self.assertEqual(state["batch"], ["north"])
        self.assertEqual(state["workers"]["north"]["turn"], "nt")

    def test_child_activity_still_rejects_delegation_and_unknown_targets(self):
        for kind, target, path in (("started", "other", "/root/north/helper"),
                                   ("started", "p", "/root"),
                                   ("interacted", "other", "/root"),
                                   ("interacted", "p", "/root/other"),
                                   ("unknown", "p", "/root")):
            with self.subTest(kind=kind, target=target, path=path):
                with self.assertRaisesRegex(RuntimeError, "Nested delegation"):
                    self.collect_child_activity(dict(type="subAgentActivity", kind=kind,
                                                     agentThreadId=target, agentPath=path))

    def test_child_interaction_does_not_establish_parentage(self):
        event = dict(type="subAgentActivity", kind="interacted", agentThreadId="p",
                     agentPath="/root")
        with self.assertRaisesRegex(RuntimeError, "Wrong thread or project"):
            self.collect_child_activity(event, parent="other")

    def test_native_interruption_requires_uncertain_handoff(self):
        self.thread("w", "p")
        self.threads["w"]["turns"] = [dict(id="wt", status="interrupted", items=[])]
        item = dict(type="subAgentActivity", kind="started", agentThreadId="w", agentPath="/root/w")
        state = dict(supervisor="p", workers={}, progress=None, head="t")
        mission.collect(self.server, state, dict(items=[item]))
        self.assertEqual(state["forced"], ["w"])
        (self.project / "draft").write_text("partial")
        record = dict(name="w", task="draft", status="completed")
        result = dict(self.paused, workers=[record])
        with self.assertRaisesRegex(RuntimeError, "Interrupted work"):
            mission.accept(self.server, state, dict(items=[answer(json.dumps(result))]))
        record["status"] = "interrupted"
        result["uncertain"] = ["Check partial draft"]
        mission.accept(self.server, state, dict(items=[answer(json.dumps(result))]))
        self.assertEqual(state["progress"]["unfinished"], self.paused["unfinished"])

    def test_auto_recovery_of_completed_turn_after_disconnect(self):
        self.steps = [self.paused]
        def disconnected(*args):
            self.work(*args)
            raise ConnectionError()
        self.server.work.side_effect = disconnected
        self.start()
        self.assertEqual(self.state()["progress"], self.paused)
        self.server.work.assert_called_once()

    def test_weekly_reset_requires_new_workers_even_with_same_five_hour_window(self):
        first = self.boundary()
        newer = snapshot(80)
        newer["week"]["reset"] += 604800
        self.server.limits.side_effect = [newer]
        self.resume()
        self.assertIn("Use only NEW workers", self.server.work.call_args.args[3])
        self.assertNotEqual(first["window"], self.state()["window"])

    def test_pause_repairs_before_wait_and_compaction(self):
        self.steps = ["malformed", self.paused]
        self.server.stop_snapshot = snapshot(10)
        self.start()
        self.assertEqual(self.state()["head"], "compact")
        self.assertTrue(self.server.open.call_args_list[1].kwargs["readonly"])
        self.sleep.assert_not_called()
        log = Journal(self.project).log_path(self.run_id)
        events = [json.loads(line)["event"] for line in log.read_text().splitlines()]
        self.assertLess(events.index("repair"), events.index("checkpoint"))
        self.assertLess(events.index("checkpoint"), events.index("compact_start"))
        self.assertLess(events.index("compact_complete"), events.index("waiting"))

    def test_weekly_floor_defers_compaction(self):
        weekly = snapshot(80)
        weekly["week"]["remaining"] = 5
        self.steps = [self.paused, "done"]
        self.server.stop_snapshot = weekly
        self.server.limits.side_effect = [snapshot(80), weekly, snapshot(80), snapshot(80)]
        self.start()
        self.assertEqual(self.state()["wake"], 2180)
        self.server.compact.assert_not_called()
        self.server.stop_snapshot = None
        self.resume()
        self.server.compact.assert_called_once()
        self.assertEqual(self.state()["status"], "ready")
        self.resume()
        self.assertEqual(self.state()["status"], "done")

    def test_external_user_turn_racing_completion(self):
        self.steps = [self.paused]
        def updated(*args):
            result = self.work(*args)
            self.threads[args[0]]["turns"].append(
                dict(id="update", status="completed", items=[dict(type="userMessage")]))
            return result
        self.server.work.side_effect = updated
        self.start()
        self.assertEqual(self.state()["status"], "repair")
        self.assertEqual(self.state()["head"], "update")
        self.assertIsNone(self.state()["context"])

    def test_unverified_worker_blocks_compaction_and_wait(self):
        self.steps = [self.paused]
        def active(*args):
            result = self.work(*args)
            self.thread("w", args[0])
            self.threads["w"]["status"] = dict(type="active")
            self.threads[args[0]]["turns"][-1]["items"].insert(
                0, dict(type="subAgentActivity", kind="started", agentPath="/root/w",
                        agentThreadId="w"))
            return result
        self.server.work.side_effect = active
        self.server.stop_snapshot = snapshot(10)
        with self.assertRaisesRegex(RuntimeError, "Unconfirmed idle"):
            self.start()
        self.assertEqual(self.state()["status"], "running")
        self.server.compact.assert_not_called()
        self.assertNotIn('"waiting"', Journal(self.project).log_path(self.run_id).read_text())

    def test_manual_user_instruction_does_not_trigger_replacement(self):
        self.steps = [self.paused]
        self.server.stop_snapshot = snapshot(10)
        self.server.compact.side_effect = mission.CompactFailure("busy", False)
        self.start("--allow-new-thread")
        first = self.state()
        self.assertEqual(first["status"], "replace")
        self.threads[first["supervisor"]]["turns"].append(
            dict(id="added", status="completed", items=[dict(type="userMessage")]))
        self.server.stop_snapshot = None
        self.steps = [dict(self.paused, decisions=["Keep the new label"])]
        self.resume()
        self.assertEqual(self.state()["supervisor"], first["supervisor"])
        self.assertEqual(self.state()["progress"]["decisions"], ["Keep the new label"])

    def test_cancel_after_crash_reconciles_but_never_dispatches(self):
        self.steps = [self.paused]
        def crash(*args):
            self.work(*args)
            raise RuntimeError("crash")
        self.server.work.side_effect = crash
        with self.assertRaisesRegex(RuntimeError, "crash"):
            self.start()
        state = self.state()
        self.invoke("cancel", self.project, state["run"])
        self.assertEqual(self.state()["status"], "cancelled")
        self.server.work.assert_called_once()
        self.server.compact.assert_not_called()

    def test_initial_and_effective_decisions_survive_update(self):
        self.steps = [dict(self.paused, decisions=["Keep one line"]),
                      dict(self.paused, decisions=["Keep two lines"], superseded=["Keep one line"])]
        self.start()
        original = self.state()
        self.resume()
        updated = self.state()
        self.assertEqual(updated["contract"], original["contract"])
        self.assertEqual(updated["initial_decisions"], ["Keep one line"])
        self.assertEqual(updated["progress"]["decisions"], ["Keep two lines"])
