"""Native lifecycle with recorded protocol shapes. No live account or model."""
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from porpoise import goals, mission
from porpoise.native import Native, _Shutdown
from tests.test_mission import MissionFixture, answer, snapshot, usage


def change(status, turn):
    return dict(method="thread/goal/updated",
                params=dict(threadId="root", turnId=turn, goal=dict(status=status)))


def notice(method, turn):
    return dict(method=method, params=dict(threadId="root", turn=dict(id=turn, status="completed")))


def response(seq, **result):
    return dict(id=seq, result=result)


class ProtocolTest(unittest.TestCase):
    def setUp(self):
        self.server = Native(Path.cwd())
        self.server.goal_instructions = goals.GUIDANCE
        self.server.send = Mock()
        self.server.event = Mock()
        self.record = Mock()
        patcher = patch("porpoise.native.active_turns", return_value={})
        self.inspect = patcher.start()
        self.addCleanup(patcher.stop)

    def run_events(self, prompt, *events):
        for event in events:
            self.server.inbox.put(json.dumps(event))
        self.server.inbox.put(None)
        return self.server.work("root", "fixed", "medium", prompt, snapshot(80), 10, self.record)

    def test_prompt_and_goal_share_one_turn_even_with_early_notifications(self):
        prompt = "A single task.\r\n只做一次。"
        result = self.run_events(prompt, notice("turn/started", "first"),
                                 response(1, turn=dict(id="first")), change("active", None),
                                 response(2, goal=dict(status="active")), change("complete", "first"),
                                 notice("turn/completed", "first"), response(3, goal=dict(status="complete")))
        self.assertEqual(result[0], "first")
        sent = [c.kwargs for c in self.server.send.call_args_list]
        self.assertEqual([m["method"] for m in sent], ["turn/start", "thread/goal/set", "thread/goal/get"])
        self.assertEqual(sent[0]["params"]["input"], [dict(type="text", text=prompt)])
        self.record.assert_called_once_with("first")
        self.inspect.assert_called_once()

    def test_start_banner_needs_a_receipt_for_this_supervisor(self):
        self.server.initial_task = True
        self.run_events("work", notice("turn/started", "first"), response(1, turn=dict(id="first")),
                        response(2, goal=dict(status="active")), change("complete", "first"),
                        notice("turn/completed", "first"), response(3, goal=dict(status="complete")))
        self.server.event.assert_any_call("task_started", turn="first")
        self.assertFalse(self.server.initial_task)

    def test_native_reactivation_and_followup_never_repeat_the_prompt(self):
        result = self.run_events(None, notice("turn/started", "a"), response(1, goal=dict(status="active")),
                                 notice("turn/completed", "a"), notice("turn/started", "b"),
                                 response(2, goal=dict(status="active")), change("complete", "b"),
                                 notice("turn/completed", "b"), response(3, goal=dict(status="complete")))
        self.assertEqual(result[0], "b")
        self.assertEqual([c.args[0] for c in self.record.call_args_list], ["a", "b"])
        methods = [c.kwargs["method"] for c in self.server.send.call_args_list]
        self.assertEqual(methods.count("thread/goal/set"), 1)
        self.assertNotIn("turn/start", methods)

    def test_complete_notice_racing_goal_read_is_delivered_before_return(self):
        self.run_events("task", response(1, turn=dict(id="first")), response(2, goal=dict(status="active")),
                        notice("turn/completed", "first"), change("complete", "first"),
                        response(3, goal=dict(status="complete")))
        self.server.event.assert_any_call("goal_updated", thread="root", turn="first", status="complete")

    def test_pausing_goal_still_steers_and_checks_descendants(self):
        self.server.call = Mock(return_value=dict(goal=dict(status="active")))
        stop = _Shutdown(self.server, "root", "w")
        stop.begin("drain")
        stop.tick(0)
        stop.begin("pause")
        stop.tick(1)
        self.assertFalse(stop.ended)
        self.server.call.assert_called_with("thread/goal/set", threadId="root",
                                            status="paused", origin="automatic")
        self.assertEqual([c.kwargs["method"] for c in self.server.send.call_args_list],
                         ["turn/steer", "turn/steer"])
        self.inspect.assert_not_called()


class GoalMissionTest(MissionFixture):
    def read(self, method, **params):
        if method == "thread/goal/get":
            return dict(goal=dict(status=self.goal))
        return super().read(method, **params)

    def work(self, tid, model, effort, prompt, snapshot, reserve, record):
        turns = self.threads[tid]["turns"]
        turn = "turn" + str(len(turns))
        record(turn)
        self.goal, message = self.steps.pop(0)
        self.server.event("goal_updated", thread=tid, turn=turn, status=self.goal)
        turns.append(dict(id=turn, status="completed", items=[answer(message)]))
        return turn, usage(10), "quota" if self.server.stop_snapshot else None

    def test_denied_project_never_dispatches_or_displays_start_banner(self):
        self.server.open.side_effect = RuntimeError("Permission denied for supervisor: write")
        with self.assertRaisesRegex(RuntimeError, "Permission denied.*write"):
            self.start()
        self.server.work.assert_not_called()
        self.assertFalse(any(str(c.args[0]).startswith("🐬") for c in self.report.call_args_list))
        self.assertEqual(self.state()["status"], "ready")

    def test_ordered_completion_banner_only_after_verified_shutdown(self):
        self.steps = [("complete", "All set.")]
        self.start()
        output = [m.args[0] for m in self.report.call_args_list]
        positions = [next(n for n, label in enumerate(output) if prefix in label)
                     for prefix in ("🎯", "🔎", "All agents stopped.", "🍺", "Porpoise · Run summary")]
        self.assertEqual(positions, sorted(positions))

    def test_natural_result_uses_goal_and_never_parses_business_content(self):
        self.steps = [("complete", "Ready to start? The user-facing report is available.")]
        with patch("porpoise.progress.parse", side_effect=AssertionError):
            self.start()
        state = self.state()
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["completion_turn"], state["head"])
        self.assertEqual(self.server.work.call_args.args[3], self.spec)
        self.assertNotIn("JSON", self.server.goal_instructions)
        self.server.work.assert_called_once()

    def test_native_completion_without_an_actor_receipt(self):
        def without_source(*args):
            event = self.server.event
            self.server.event = lambda name, **fields: event(name, **dict(fields, turn=None))
            return self.work(*args)

        self.server.work.side_effect = without_source
        self.steps = [("complete", "Here is the result.")]
        self.start()
        self.assertEqual(self.state()["status"], "done")
        self.assertNotIn("completion_turn", self.state())

    def test_window_handoff_uses_same_thread_without_a_prompt_or_repair(self):
        self.steps = [("paused", "All done."), ("complete", "The answer is 42.")]
        self.server.stop_snapshot = snapshot(10)
        restored = snapshot(75)
        restored["five"]["reset"] += 18000
        self.server.limits.side_effect = [snapshot(80), snapshot(10), restored]
        self.start()
        first = self.state()
        self.assertEqual(first["status"], "ready")
        self.assertEqual(first["progress"]["message"], "All done.")
        self.assertEqual(first["five_windows"], 1)
        self.server.stop_snapshot = None
        self.resume()
        self.assertEqual(self.state()["status"], "done")
        self.assertEqual(self.state()["five_windows"], 2)
        self.assertIn("2 windows (1 reset)", self.report.call_args.args[0])
        self.assertEqual(self.server.open.call_args.args[0], first["supervisor"])
        self.assertIsNone(self.server.work.call_args.args[3])
        self.assertIn("fresh workers", self.server.goal_instructions)
        self.assertEqual(self.server.work.call_count, 2)

    def test_recovery_after_stored_completion_rechecks_history_without_dispatch(self):
        self.steps = [("complete", "The final answer.")]
        original = self.read
        def disconnect(method, **params):
            if method == "thread/goal/get":
                raise ConnectionError("lost after final answer")
            return original(method, **params)
        self.server.call.side_effect = disconnect
        with self.assertRaises(ConnectionError):
            self.start()
        self.assertEqual(self.state()["status"], "running")
        self.server.call.side_effect = original
        self.resume()
        self.assertEqual(self.state()["status"], "done")
        self.server.work.assert_called_once()

    def test_native_file_receipt_records_no_diff_or_business_schema(self):
        (self.project / "example").write_text("work")
        state = {"artifacts": {}}
        goals.evidence(state, self.project, [dict(type="fileChange", status="completed",
                       changes=[dict(path=str(self.project / "example"), kind=dict(type="update"),
                                     diff="private diff")])])
        self.assertEqual(list(state["artifacts"]), ["example"])
        self.assertNotIn("private diff", str(state))

    def test_goal_without_worker_idleness_cannot_finalize(self):
        def late(*args):
            result = self.work(*args)
            self.thread("worker", args[0])
            self.threads["worker"]["status"]["type"] = "active"
            self.threads["worker"]["turns"] = [dict(id="a", status="inProgress", items=[])]
            return result

        self.server.work.side_effect = late
        self.steps = [("complete", "The report is ready.")]
        with self.assertRaisesRegex(RuntimeError, "idle"):
            self.start()
        self.assertEqual(self.state()["status"], "running")
        messages = [str(c.args[0]) for c in self.report.call_args_list]
        self.assertNotIn("All agents stopped.", messages)
        self.assertFalse(any(msg.startswith("🍺") for msg in messages))
        self.server.work.assert_called_once()

    def test_failed_server_cleanup_cannot_show_stopped_or_cheers(self):
        self.steps = [("complete", "Done.")]
        mission.Native.return_value.__exit__.side_effect = RuntimeError("shutdown not verified")
        with self.assertRaisesRegex(RuntimeError, "shutdown not verified"):
            self.start()
        self.assertEqual(self.state()["status"], "closing")
        output = [str(m.args[0]) for m in self.report.call_args_list]
        self.assertNotIn("All agents stopped.", output)
        self.assertFalse(any(msg.startswith("🍺") for msg in output))
        self.assertFalse(any("Porpoise · Run summary" in msg for msg in output))

    def test_status_after_crash_does_not_dispatch_or_repeat_a_final_answer(self):
        def fail_after_answer(*args):
            self.work(*args)
            raise ConnectionError("supervisor reply already saved")
        self.server.work.side_effect = fail_after_answer
        self.steps = [("complete", "Natural response.")]
        self.start()
        self.assertEqual(self.state()["status"], "done")
        self.server.work.assert_called_once()

    def test_plain_handoff_preserves_compaction_instead_of_forcing_a_repair(self):
        self.steps = [("paused", "Work so far."), ("complete", "The result is available.")]
        self.server.stop_snapshot = snapshot(10)
        self.server.limits.side_effect = [snapshot(80), snapshot(10), snapshot(80)]
        self.start("--context-threshold", "1")
        self.assertEqual(self.state()["head"], "compact")
        self.assertEqual(self.state()["progress"]["message"], "Work so far.")
        self.server.stop_snapshot = None
        self.resume()
        self.assertEqual(self.state()["status"], "done")
        self.assertIsNone(self.server.work.call_args.args[3])

    def test_completed_turn_alone_cannot_confirm_completion(self):
        self.steps = [("paused", "Finished.")]
        self.start()
        self.assertEqual(self.state()["status"], "ready")

    def test_interrupted_turn_keeps_the_last_commentary_without_requesting_a_summary(self):
        def forced(*args):
            result = self.work(*args)
            turn = self.threads[args[0]]["turns"][-1]
            turn["status"] = "interrupted"
            turn["items"][0]["phase"] = "commentary"
            self.server.event("supervisor_interrupt")
            return result

        self.steps = [("paused", "I have checked the first file.")]
        self.server.work.side_effect = forced
        self.server.stop_snapshot = snapshot(0)
        self.server.limits.side_effect = [snapshot(80), snapshot(0)]
        self.start()
        state = self.state()
        self.assertEqual(state["progress"]["message"], "I have checked the first file.")
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["wake"], 1180)
        self.server.work.assert_called_once()

    def test_partial_recovery_never_repeats_unknown_work(self):
        self.server.work.side_effect = ConnectionError("lost before acknowledgement")
        with self.assertRaisesRegex(RuntimeError, "ambiguous|Missing"):
            self.start()
        self.assertEqual(self.state()["status"], "running")
        self.server.work.assert_called_once()

    def test_no_final_answer_cannot_publish_success(self):
        def commentary(*args):
            result = self.work(*args)
            self.threads[args[0]]["turns"][-1]["items"][-1]["phase"] = "commentary"
            return result
        self.server.work.side_effect = commentary
        self.steps = [("complete", "Still working.")]
        with self.assertRaisesRegex(RuntimeError, "final"):
            self.start()
        self.assertNotEqual(self.state()["status"], "done")
        self.server.work.assert_called_once()
