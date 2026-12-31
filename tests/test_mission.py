"""Offline V2 scenarios using the real journal and command entry point."""
import json
import os
from pathlib import Path
import sys
import signal
import tempfile
import unittest
from unittest.mock import call, patch

from porpoise import cli, mission
from porpoise.journal import Journal
from porpoise.native import CompactFailure
from porpoise.members import active_turns


def snapshot(five):
    return dict(five=dict(remaining=five, reset=1000), week=dict(remaining=60, reset=2000))


def usage(total):
    return dict(last=dict(totalTokens=total), modelContextWindow=100)


def answer(text):
    return dict(type="agentMessage", phase="final_answer", text=text)


class MissionFixture(unittest.TestCase):
    # These recorded V2 responses use the old JSON handoff. Replay the same
    # journal format a user resuming an open pre-goal run would have.
    legacy = False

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
        self.paused = dict(uncertain=[], status="paused", completed=[], decisions=[], superseded=[],
                           unfinished=[dict(id="draft", owner="writer", summary="finish")],
                           blockers=[], next="finish", evidence=[], artifacts=["draft"])
        self.patch(patch.dict(os.environ, PORPOISE_HOME=str(root / "state")))
        if self.legacy:
            original = Journal.start

            def legacy_start(journal, state):
                state.pop("native_goal")
                original(journal, state)

            self.patch(patch.object(Journal, "start", legacy_start))
        self.report = self.patch(patch("porpoise.cli.report"))
        self.sleep = self.patch(patch("porpoise.mission.time.sleep"))
        self.clock = self.patch(patch("porpoise.mission.time.time", return_value=500))
        self.sleep.side_effect = lambda delay: setattr(self.clock, "return_value", self.clock.return_value + delay)
        self.server = self.patch(patch("porpoise.mission.Native")).return_value.__enter__.return_value
        self.server.session = None
        self.server.attention = None
        self.server.proc.pid = 9999999
        self.server.project = self.project
        self.server.call.side_effect = self.read
        self.server.stop_snapshot = None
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
        if method == "thread/list":
            return dict(data=[v for v in self.threads.values()
                              if v["parentThreadId"] == params["ancestorThreadId"]])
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
            result = dict(self.paused, status="done", unfinished=[], next="",
                          completed=self.paused["unfinished"])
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

class MissionTest(MissionFixture):
    legacy = True

    def test_compact_before_sleep_and_resume(self):
        state = self.boundary()
        self.assertEqual((state["threshold"], state["reserve"], state["effort"]), (70, 10, "medium"))
        self.assertEqual((state["head"], state["wake"], state["context"]), ("compact", 1180, 20))
        self.sleep.assert_not_called()
        self.resume()
        self.assertEqual(sum(c.args[0] for c in self.sleep.call_args_list), 680)
        self.assertEqual(self.state()["status"], "done")
        self.report.assert_any_call("Context compacted.")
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

    def test_reuse_through_reset(self):
        self.steps = [self.paused, "done"]
        self.server.limits.side_effect = [snapshot(80), snapshot(10), snapshot(80)]
        self.invoke("start", "--project", self.project, "--prompt", self.spec)
        self.assertEqual(self.state()["status"], "done")
        mission.Native.assert_called_once()
        self.assertEqual(self.server.work.call_count, 2)
        self.assertTrue(self.server.drain_inbox.called)

    def test_user_request_preserves_recoverable_state(self):
        self.steps = [{"status": "done"}]
        def request(*args):
            result = self.work(*args)
            self.server.attention = "item/fileChange/requestApproval"
            self.server.event("user_required", request=self.server.attention)
            return result
        self.server.work.side_effect = request
        self.start()
        self.assertEqual(self.state()["status"], "repair")
        self.assertIsNone(self.state()["progress"])
        self.server.work.assert_called_once()

    def test_closing_resume_only_checks_old_group(self):
        self.steps = [{"status": "done"}]
        mission.Native.return_value.__exit__.side_effect = RuntimeError("cleanup pending")
        with self.assertRaisesRegex(RuntimeError, "cleanup pending"):
            self.start()
        self.assertEqual(self.state()["status"], "closing")
        self.assertFalse(any(str(c.args[0]).startswith("🍺") for c in self.report.call_args_list))
        with patch("porpoise.mission.os.killpg", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "Prior server"):
                self.resume()
        with patch("porpoise.mission.os.killpg", side_effect=ProcessLookupError):
            self.resume()
        self.assertEqual(self.state()["status"], "done")
        mission.Native.assert_called_once()
        self.server.work.assert_called_once()

    def test_late_worker_results_require_readonly_repair(self):
        self.steps = [{"status": "done"}, self.paused]
        self.server.late = True
        self.start()
        self.assertEqual(self.state()["status"], "repair")
        self.assertIsNone(self.state()["progress"])
        self.server.late = False
        self.resume()
        self.assertTrue(self.server.open.call_args.kwargs["readonly"])
        self.assertEqual(self.state()["progress"], self.paused)

    def test_zero_at_handoff_requires_no_immediate_reread(self):
        self.steps = ["invalid"]
        self.server.stop_snapshot = snapshot(0)
        self.server.limits.side_effect = [snapshot(80)]
        self.start()
        self.assertEqual(self.state()["status"], "repair")
        self.assertEqual(self.state()["wake"], 1180)

    def test_wait_before_repair_at_zero(self):
        self.steps = ["invalid", self.paused, "done"]
        self.server.limits.side_effect = [snapshot(80), snapshot(0), snapshot(80), snapshot(80), snapshot(80)]
        self.start()
        state = self.state()
        self.assertEqual((state["status"], state["wake"], state["progress"]), ("repair", 1180, None))
        self.resume()
        self.assertTrue(self.server.open.call_args.kwargs["readonly"])
        self.assertEqual(self.state()["status"], "ready")
        self.resume()
        self.assertEqual(self.state()["status"], "done")

    def test_custom_drain_and_ten_minute_rechecks(self):
        self.steps = ["done"]
        (self.project / "draft").write_text("complete")
        self.server.limits.side_effect = [snapshot(96), snapshot(96), snapshot(97)]
        self.invoke("start", "--project", self.project, "--prompt", self.spec,
                    "--quota-reserve", "93", "--drain-threshold", "96")
        self.assertEqual(self.clock.return_value, 1780)
        output = [c.args[0] for c in self.report.call_args_list]
        self.assertEqual(output.count("⏳ Waiting. Next allowance check"), 2)
        self.assertEqual(output.count("🟢 Allowance restored."), 1)
        self.assertIn("Task duration", output[-1])
        self.assertIn("Subagents dispatched", output[-1])
        self.assertIn("Five-hour windows", output[-1])
        self.server.work.assert_called_once()
        self.assertIn("96% five-hour", self.server.work.call_args.args[3])
        self.assertEqual(self.state()["status"], "done")

    def test_resume_does_not_repeat_the_initial_reset_wait(self):
        self.server.limits.side_effect = [snapshot(20), snapshot(20), snapshot(80)]
        self.start()
        self.assertEqual(self.state()["wake"], 1180)
        self.resume()
        saved = self.state()
        self.assertEqual(saved["wake"], 1780)
        self.assertTrue(saved["rechecking"])
        self.steps = ["done"]
        (self.project / "draft").write_text("done")
        self.resume()
        self.assertNotIn("rechecking", self.state())
        self.assertEqual(self.clock.return_value, 1780)
        self.server.work.assert_called_once()

    def test_network_probe_recovers_without_repeated_work(self):
        self.steps = ["done"]
        (self.project / "draft").write_text("complete")
        self.server.limits.side_effect = [RuntimeError("network is down")] * 5 + [snapshot(80)]
        self.start()
        self.assertEqual(self.clock.return_value, 500 + 10 + 20 + 40 + 60 + 60)
        self.server.work.assert_called_once()

    def test_recheck_uses_both_windows_after_reset(self):
        self.steps = ["done"]
        (self.project / "draft").write_text("complete")
        weekly = snapshot(100)
        weekly["week"]["remaining"] = 5
        self.server.limits.side_effect = [snapshot(10), weekly, snapshot(21)]
        self.invoke("start", "--project", self.project, "--prompt", self.spec)
        self.assertEqual(self.clock.return_value, 1780)
        self.server.work.assert_called_once()

    def test_throttle_does_not_enter_endless_network_wait(self):
        self.server.limits.side_effect = RuntimeError("HTTP 429")
        with self.assertRaisesRegex(RuntimeError, "429"):
            self.start()
        self.assertEqual(self.server.limits.call_count, 4)
        self.server.work.assert_not_called()

    def test_cancel_during_network_wait(self):
        self.server.limits.side_effect = RuntimeError("network is unreachable")
        def cancel(delay):
            self.clock.return_value += delay
            if self.clock.return_value > 570:
                self.state()
                Journal(self.project).request_cancel(self.run_id)
        self.sleep.side_effect = cancel
        self.start()
        self.assertEqual(self.state()["status"], "cancelled")
        self.assertEqual(self.server.limits.call_count, 4)
        self.report.assert_any_call("Stopping task...")
        self.report.assert_any_call("🛑 Task stopped by user.")
        self.server.work.assert_not_called()

    def test_stale_after_wait_does_not_start_work(self):
        self.server.limits.side_effect = [snapshot(5), ValueError("stale"), snapshot(5)]
        self.start()
        self.assertEqual(self.state()["wake"], 1180)
        self.resume()
        self.assertEqual(self.state()["wake"], self.clock.return_value + 600)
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

    def test_native_terminal_turn_suffices_without_completion_event(self):
        self.thread("p")
        item = dict(type="subAgentActivity", kind="started", agentPath="/root/w", agentThreadId="w")
        self.thread("w", "p")
        self.threads["w"]["turns"] = [dict(id="tt", status="completed", items=[])]
        state = dict(supervisor="p", workers={})
        mission.collect(self.server, state, dict(items=[item]))
        self.assertEqual(state["workers"]["w"]["turn"], "tt")

    def test_custom_reserve_prevents_first_turn(self):
        self.server.limits.return_value = snapshot(50)
        self.start("--quota-reserve", "50")
        self.assertEqual(self.state()["wake"], 1180)
        self.server.open.assert_not_called()

    def test_explicit_completion_needs_no_verifier(self):
        self.steps = [{"status": "done"}]
        self.start()
        self.assertEqual(self.state()["status"], "done")
        self.server.work.assert_called_once()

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

    def test_keyboard_stop_during_quota_wait(self):
        before = signal.getsignal(signal.SIGINT)
        self.boundary()
        self.sleep.side_effect = lambda _: signal.raise_signal(signal.SIGINT)
        self.resume()
        calls = [c.args[0] for c in self.report.call_args_list]
        self.assertLess(calls.index("Stopping task..."), calls.index("🛑 Task stopped by user."))
        self.assertEqual(signal.getsignal(signal.SIGINT), before)
        self.assertEqual(self.state()["status"], "cancelled")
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
        mission.collect(self.server, state, again)
        self.assertFalse(state.get("late"))
        self.threads["one"]["turns"].append(dict(id="late", status="completed", items=[]))
        mission.collect(self.server, state, again)
        self.assertTrue(state["late"])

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

    def test_sibling_messages_and_deep_member_with_unrelated_root(self):
        self.thread("other")
        self.thread("sibling", "p")
        self.thread("nested", "north")
        for tid in ("sibling", "nested"):
            self.threads[tid]["turns"] = [dict(id=tid, status="completed", items=[])]
        original = self.read
        self.server.call.side_effect = lambda method, **kw: (
            dict(data=["nested", "other"]) if method == "thread/loaded/list" else original(method, **kw))
        state = self.collect_child_activity(dict(type="subAgentActivity", kind="interacted",
                                                 agentThreadId="sibling", agentPath="/root/sibling"))
        self.assertEqual(set(state["workers"]), {"sibling", "nested", "north"})
        self.assertEqual(state["workers"]["nested"]["parent"], "north")

    def test_paginated_tree_only_targets_confirmed_active_turns(self):
        for tid, parent in (("a", "p"), ("b", "a"), ("unrelated", None)):
            self.thread(tid, parent)
            self.threads[tid]["turns"] = [dict(id=tid+"-turn", status="inProgress")]
            self.threads[tid]["status"]["type"] = "active"
        self.threads["a"]["status"]["type"] = "notLoaded"
        def paged(method, **kw):
            if method == "thread/list":
                self.assertEqual(kw["ancestorThreadId"], "p")
                if kw["cursor"] is None:
                    return dict(data=[self.threads["a"]], nextCursor="second")
                return dict(data=[self.threads["b"]])
            if method == "thread/loaded/list":
                return dict(data=["unrelated"])
            return self.read(method, **kw)
        self.server.call.side_effect = paged
        self.assertEqual(active_turns(self.server, "p", set()), {"a": None, "b": "b-turn"})

    def test_child_interaction_does_not_establish_parentage(self):
        event = dict(type="subAgentActivity", kind="interacted", agentThreadId="p",
                     agentPath="/root")
        self.thread("other")
        with self.assertRaisesRegex(RuntimeError, "Conflicting native parentage"):
            self.collect_child_activity(event, parent="other")

    def test_native_interruption_requires_uncertain_handoff(self):
        self.thread("w", "p")
        self.threads["w"]["turns"] = [dict(id="wt", status="interrupted", items=[])]
        item = dict(type="subAgentActivity", kind="started", agentThreadId="w", agentPath="/root/w")
        state = dict(supervisor="p", workers={}, progress=None, head="t")
        mission.collect(self.server, state, dict(items=[item]))
        self.assertEqual(state["forced"], ["w"])
        (self.project / "draft").write_text("partial")
        result = dict(self.paused, status="done", unfinished=[], next="")
        with self.assertRaisesRegex(RuntimeError, "Interrupted work"):
            mission.accept(self.server, state, dict(items=[answer(json.dumps(result))]))
        result = self.paused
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

    def test_contract_and_latest_decisions_survive_update(self):
        self.steps = [dict(self.paused, decisions=["Keep one line"]),
                      dict(self.paused, decisions=["Keep two lines"], superseded=["Keep one line"])]
        self.start()
        original = self.state()
        self.resume()
        updated = self.state()
        self.assertEqual(updated["contract"], original["contract"])
        self.assertNotIn("initial_decisions", updated)
        self.assertEqual(updated["progress"]["decisions"], ["Keep two lines"])
