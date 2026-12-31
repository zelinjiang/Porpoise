"""Recorded protocol shapes, simulated timing and account readings. No live work."""
from pathlib import Path
import time
import unittest
from unittest.mock import Mock, patch, call

from porpoise.native import _Shutdown, CompactFailure, Native, PauseViolation, UserStopped


def event(method, **params):
    return dict(method=method, params=dict(threadId="parent", turnId="t", **params))


START = dict(id=1, result=dict(turn=dict(id="t")))
USAGE = event("thread/tokenUsage/updated", tokenUsage=dict(
    modelContextWindow=100, last=dict(totalTokens=48, inputTokens=40, cachedInputTokens=35,
                                     outputTokens=8)))
ESTIMATE = event("thread/tokenUsage/updated", tokenUsage=dict(
    modelContextWindow=100, last=dict(totalTokens=24, inputTokens=0, cachedInputTokens=0,
                                     outputTokens=0)))
DONE = event("turn/completed", turn=dict(id="t", status="completed"))
INTERRUPTED = event("turn/completed", turn=dict(id="t", status="interrupted"))


def worker(kind, child="child"):
    return event("item/completed", item=dict(type="subAgentActivity", kind=kind, agentThreadId=child))


def limits(five, week=70):
    return dict(five=dict(remaining=five, reset=2000), week=dict(remaining=week, reset=3000))


def ack(seq):
    return dict(id=seq, result=dict(turnId="t"))


WORKER = worker("started")
ITEM = dict(type="contextCompaction", id="c")
COMPACT = [dict(id=1, result={}), event("turn/started", turn=dict(id="t")),
           event("item/started", item=ITEM)]
END_ITEM = event("item/completed", item=ITEM)


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.server = Native(Path.cwd())
        self.server.send = Mock()
        self.started = Mock()
        self.active = patch("porpoise.native.active_turns", return_value={})
        self.scans = self.active.start()
        self.addCleanup(self.active.stop)

    def test_requests_are_answered_without_grants(self):
        self.server.report = Mock()
        for method, result in (
            ("item/commandExecution/requestApproval", {"decision": "decline"}),
            ("item/fileChange/requestApproval", {"decision": "decline"}),
            ("item/permissions/requestApproval", {"permissions": {}, "scope": "turn"}),
            ("mcpServer/elicitation/request", {"action": "decline", "content": None}),
        ):
            self.server.handle_request(dict(method=method, id=33))
            self.server.send.assert_called_with(id=33, result=result)
            self.assertEqual(self.server.attention, method)
        self.server.handle_request(dict(method="unknown", id=41))
        self.assertIn("error", self.server.send.call_args.kwargs)

    @patch("porpoise.native.subprocess.run")
    @patch("porpoise.native.os.killpg")
    @patch("porpoise.native.time.sleep")
    def test_cleanup_keeps_primary_error_and_checks_three_times(self, sleep, group, ps):
        self.server.proc = Mock(pid=42)
        self.server.proc.wait.return_value = 0
        self.server.report = Mock()
        self.server.output_closed.set()
        ps.return_value.stdout = "42 44 1 S example"
        error = RuntimeError("collect failed")
        self.server.__exit__(RuntimeError, error, None)
        self.assertEqual(str(error), "collect failed")
        self.assertIn("unconfirmed", str(error.cleanup))
        self.server.proc.stdin.close.assert_called_once()
        self.assertEqual(group.call_args_list, [call(42, 0)] * 4)
        self.assertEqual(sleep.call_args_list, [call(60)] * 3)

    def test_access_probe_uses_native_profile_and_reports_missing_rights(self):
        self.server.call = Mock(side_effect=[dict(exitCode=n, stderr="") for n in (0, 1, 1)])
        with self.assertRaisesRegex(RuntimeError, "Permission denied.*read, write"):
            self.server.verify_project(dict(activePermissionProfile=dict(id="selected")))
        for i, flag in enumerate(("-x", "-r", "-w")):
            self.assertEqual(self.server.call.call_args_list[i], call(
                "command/exec", command=["/bin/test", flag, "."],
                cwd=str(self.server.project), permissionProfile="selected"))

    def test_unsupported_probe_distinguishes_inconclusive_result(self):
        self.server.call = Mock(side_effect=RuntimeError("unavailable"))
        policy = dict(type="workspaceWrite", writableRoots=[])
        with self.assertRaisesRegex(RuntimeError, "Unable to verify"):
            self.server.verify_project(dict(sandbox=policy))
        self.assertEqual(self.server.call.call_args.kwargs["sandboxPolicy"], policy)

    def test_read_only_supervisor_cannot_start_and_does_not_request_a_grant(self):
        self.server.call = Mock(side_effect=[
            dict(thread=dict(id="new", ephemeral=False, turns=[]), cwd=str(self.server.project),
                 approvalPolicy="never", model="selected", reasoningEffort="high",
                 sandbox=dict(type="readOnly", networkAccess=False)),
            dict(exitCode=0, stderr=""), dict(exitCode=0, stderr=""), dict(exitCode=1, stderr="")])
        with self.assertRaisesRegex(RuntimeError, "Permission denied.*write"):
            self.server.open(None, None, "high")
        methods = [m.args[0] for m in self.server.call.call_args_list]
        self.assertEqual(methods, ["thread/start"] + ["command/exec"] * 3)
        self.assertIsNone(self.server.session)
        self.assertNotIn("sandbox", self.server.call.call_args_list[0].kwargs)
        self.assertNotIn("approvalPolicy", self.server.call.call_args_list[0].kwargs)

    def test_unusable_probe_result_is_not_a_denial_or_a_grant(self):
        self.server.call = Mock(return_value=dict(exitCode=1, stderr="could not run test"))
        with self.assertRaisesRegex(RuntimeError, "Unable to verify.*enter"):
            self.server.verify_project(dict(sandbox=dict(type="workspaceWrite")))
        self.server.call.assert_called_once()

    def test_pinned_thread_settings(self):
        response = dict(thread=dict(id="parent", ephemeral=False, turns=[]),
                        cwd=str(Path.cwd()), approvalPolicy="never",
                        model="selected", reasoningEffort="high",
                        sandbox=dict(type="workspaceWrite", networkAccess=False,
                                     writableRoots=[], excludeTmpdirEnvVar=True,
                                     excludeSlashTmp=True))
        def settings(method, **params):
            if method == "command/exec":
                return dict(exitCode=0, stderr="")
            if method == "thread/loaded/list":
                return dict(data=[])
            if method == "thread/start":
                self.assertNotIn("sandbox", params)
                self.assertNotIn("approvalPolicy", params)
            return dict(response, thread=dict(response["thread"], ephemeral=params.get("ephemeral", False)))
        self.server.call = Mock(side_effect=settings)
        for previous in (None, "parent"):
            self.assertEqual(self.server.open(previous, None if not previous else "selected",
                                              "high"), ("parent", "selected"))
            config = next(c.kwargs["config"] for c in reversed(self.server.call.call_args_list)
                          if "config" in c.kwargs)
            self.assertEqual(config["model_reasoning_effort"], "high")
            self.assertEqual(config, {"agents.max_depth": 1, "model_reasoning_effort": "high"})
        for model, effort in (("other", "high"), ("selected", "medium")):
            with self.assertRaisesRegex(RuntimeError, "mismatch"):
                self.server.open("parent", model, effort)

    def work(self, *messages):
        clock = [0]
        events = iter([START, *messages])

        def receive(delay):
            msg = next(events)
            if msg is None:
                clock[0] += delay
                raise TimeoutError
            return msg

        self.server.receive = receive
        snapshot = {"five": {"remaining": 80}, "week": {"remaining": 70}}
        with patch("porpoise.native.time.monotonic", lambda: clock[0]):
            return self.server.work("parent", "selected", "high", "task", snapshot, 50,
                                    self.started)

    def test_steer_only_supervisor_and_drain(self):
        snapshot = limits(49)
        child = dict(method="turn/completed", params=dict(threadId="child", turn=dict(id="w")))
        with patch("porpoise.native.quota.parse", return_value=snapshot):
            result = self.work(WORKER, None, USAGE, dict(id=2, result={}),
                               ack(3), child, worker("interacted"), worker("completed"), DONE)
        self.assertEqual(result, ("t", USAGE["params"]["tokenUsage"], "quota"))
        self.assertEqual(self.server.stop_snapshot, snapshot)
        self.started.assert_called_once_with("t")
        sent = [call.kwargs for call in self.server.send.call_args_list]
        self.assertEqual([msg["method"] for msg in sent],
                         ["turn/start", "account/rateLimits/read", "turn/steer"])
        self.assertEqual(sent[0]["params"]["effort"], "high")
        self.assertEqual(sent[0]["params"]["model"], "selected")
        self.assertEqual(sent[2]["params"]["threadId"], "parent")
        self.assertEqual(sent[2]["params"]["expectedTurnId"], "t")
        self.assertIn("PAUSE", sent[2]["params"]["input"][0]["text"])

    def test_timeout_and_steer_race(self):
        self.assertEqual(self.work(None, None, dict(id=3, error={"message": "ended"}), DONE),
                         ("t", None, "unavailable"))
        self.assertEqual(self.server.send.call_count, 3)

    def test_post_pause_dispatch_is_collected(self):
        self.work(None, dict(id=2, error=dict(code=-32001, message="overload")),
                      dict(id=3, result=dict(turnId="t")), WORKER, DONE)

    def signals(self):
        return [c.kwargs["params"]["input"][0]["text"].split()[0].rstrip(".")
                for c in self.server.send.call_args_list if c.kwargs["method"] == "turn/steer"]

    def test_drain_has_no_elapsed_time_limit(self):
        shutdown = _Shutdown(self.server, "parent", "t")
        shutdown.begin("drain")
        shutdown.tick(time.monotonic() + 901)
        self.assertEqual(shutdown.phase, "drain")
        shutdown.begin("pause")
        self.assertEqual(shutdown.phase, "pause")
        self.assertLess(shutdown.deadline, time.monotonic() + 901)

    def test_early_drain_remains_latched_after_healthier_read(self):
        with patch("porpoise.native.quota.parse", side_effect=[limits(60), limits(90)]):
            result = self.work(WORKER, worker("started", "two"), None, dict(id=2), ack(3),
                               worker("completed"), None, dict(id=4), worker("completed", "two"), DONE)
        self.assertEqual(result, ("t", None, "quota"))
        self.assertEqual(self.server.stop_snapshot, limits(60))
        self.assertEqual(self.signals(), ["DRAIN"])

    def test_escalating_quota_latches_latest_limiting_reset_and_polls_during_pause(self):
        readings = [limits(55), limits(50), limits(49, 5), limits(48)]
        with patch("porpoise.native.quota.parse", side_effect=readings):
            self.work(WORKER, None, dict(id=2), ack(3), None, dict(id=4), ack(5),
                      None, dict(id=6), None, dict(id=7), worker("completed"), DONE)
        self.assertEqual(self.signals(), ["DRAIN", "PAUSE"])
        self.assertEqual(self.server.stop_snapshot, limits(49, 5))

    def test_interaction_after_drain_without_ack_is_not_dispatch(self):
        with patch("porpoise.native.quota.parse", return_value=limits(60)):
            self.work(WORKER, worker("completed"), None, dict(id=2),
                          worker("interacted"), worker("completed"), DONE)

    def test_message_in_flight_at_worker_completion_is_not_reactivation(self):
        with patch("porpoise.native.quota.parse", return_value=limits(50)):
            result = self.work(WORKER, None, dict(id=2), ack(3), worker("completed"),
                               worker("interacted"), DONE)
        self.assertEqual(result, ("t", None, "quota"))

    def test_ack_loss_retries_are_bounded_and_respond_to_late_ack(self):
        with patch("porpoise.native.quota.parse", return_value=limits(50)):
            self.work(None, dict(id=2), None, dict(id=4), ack(3), None, dict(id=6), DONE)
        self.assertEqual(self.signals(), ["PAUSE", "PAUSE"])

    @patch("porpoise.native.PAUSE_GRACE", 2)
    @patch("porpoise.native.ESCALATE_GRACE", 2)
    def test_escalation_interrupts_only_confirmed_active_worker(self):
        paused = worker("started", "paused")
        idle = worker("started", "idle")
        self.scans.side_effect = [{"child": "child-turn"}, {}]
        with patch("porpoise.native.quota.parse", return_value=limits(80, 5)):
            self.work(WORKER, paused, idle, None, dict(id=2), ack(3), worker("completed", "paused"),
                      None, ack(4), None, dict(id=5, result={}), DONE)
        self.assertEqual(self.signals(), ["PAUSE", "ESCALATE"])
        self.server.send.assert_called_with(id=5, method="turn/interrupt",
                                            params=dict(threadId="child", turnId="child-turn"))

    @patch("porpoise.native.PAUSE_GRACE", 2)
    @patch("porpoise.native.ESCALATE_GRACE", 2)
    def test_idle_supervisor_does_not_reset_deadline(self):
        self.scans.side_effect = [{"deep": "t2"}] * 3 + [{}]
        with patch("porpoise.native.quota.parse", return_value=limits(10)):
            self.work(WORKER, None, dict(id=2), ack(3), DONE, None, None, None)
        self.assertEqual(self.signals(), ["PAUSE"])
        self.assertTrue(self.server.late)
        self.server.send.assert_called_with(id=4, method="turn/interrupt",
                                            params=dict(threadId="deep", turnId="t2"))

    @patch("porpoise.native.PAUSE_GRACE", 2)
    def test_supervisor_interrupt_receipt(self):
        with patch("porpoise.native.quota.parse", return_value=limits(50)):
            self.work(WORKER, None, dict(id=2), ack(3), None, ack(4), worker("interrupted"), DONE)
        self.assertIn("child", self.scans.call_args.args[-1])
        self.assertEqual(self.signals(), ["PAUSE", "ESCALATE"])

    @patch("porpoise.native.PAUSE_GRACE", 2)
    @patch("porpoise.native.ESCALATE_GRACE", 2)
    @patch("porpoise.native.INTERRUPT_GRACE", 2)
    @patch("porpoise.native.VERIFY_GRACE", 2)
    def test_stalled_supervisor_does_not_wait_forever_or_claim_success(self):
        self.server.turn_active = Mock(return_value=True)
        with self.assertRaisesRegex(PauseViolation, "unconfirmed"):
            self.work(None, dict(id=2, error={}), ack(3), None, ack(4), None, None,
                      dict(id=5, result={}), None)
        self.server.send.assert_called_with(id=5, method="turn/interrupt",
                                            params=dict(threadId="parent", turnId="t"))

    def test_never_interrupt_changed_supervisor_turn(self):
        self.server.call = Mock(return_value=dict(data=[dict(id="other", status="inProgress")]))
        self.assertFalse(self.server.turn_active("parent", "t"))

    def test_cancellation_before_and_during_dispatch(self):
        self.server.cancelled = lambda: True
        with self.assertRaises(UserStopped):
            self.work()
        self.server.send.assert_not_called()
        self.server.cancelled = lambda: self.started.called
        with self.assertRaises(UserStopped):
            self.work(ack(2), DONE)
        self.assertEqual(self.signals(), ["PAUSE"])

    def test_native_user_interruption_is_terminal(self):
        with self.assertRaises(UserStopped):
            self.work(INTERRUPTED)

    def test_natural_completion_does_not_wait_for_pending_read(self):
        self.assertEqual(self.work(None, DONE), ("t", None, None))
        self.server.receive = Mock(side_effect=[dict(id=2, error={"message": "late"}),
                                               dict(id=3, result={"idle": True})])
        self.assertTrue(self.server.call("thread/read")["idle"])

    def test_compaction_requires_matching_item_and_completion(self):
        self.server.receive = Mock(side_effect=[*COMPACT, ESTIMATE, END_ITEM, DONE])
        self.assertEqual(self.server.compact("parent"), ("t", ESTIMATE["params"]["tokenUsage"]))
        self.server.send.assert_called_once_with(id=1, method="thread/compact/start",
                                                 params={"threadId": "parent"})

    def test_native_compaction_during_work_replaces_old_context(self):
        result = self.work(USAGE, COMPACT[-1], ESTIMATE, END_ITEM, DONE)
        self.assertEqual(result, ("t", ESTIMATE["params"]["tokenUsage"], None))

    def test_work_after_native_compaction_replaces_estimate(self):
        result = self.work(COMPACT[-1], ESTIMATE, END_ITEM, USAGE, DONE)
        self.assertEqual(result, ("t", USAGE["params"]["tokenUsage"], None))

    def test_compaction_without_fresh_usage_invalidates_old_context(self):
        self.assertEqual(self.work(USAGE, COMPACT[-1], USAGE, END_ITEM, DONE), ("t", None, None))

    def test_manual_compaction_ignores_stale_and_invalid_estimates(self):
        wrong_turn = dict(ESTIMATE, params=dict(ESTIMATE["params"], turnId="old"))
        wrong_thread = dict(ESTIMATE, params=dict(ESTIMATE["params"], threadId="other"))
        invalid = event("thread/tokenUsage/updated", tokenUsage=dict(last=dict(totalTokens=40)))
        self.server.receive = Mock(side_effect=[*COMPACT[:2], ESTIMATE, COMPACT[-1], USAGE,
                                                wrong_turn, wrong_thread, END_ITEM, DONE])
        self.assertEqual(self.server.compact("parent"), ("t", None))
        self.server.receive = Mock(side_effect=[dict(id=2, result={}), *COMPACT[1:], ESTIMATE,
                                                invalid, END_ITEM, DONE])
        self.assertEqual(self.server.compact("parent"), ("t", None))

    def test_compaction_mismatched_item_is_ambiguous(self):
        mismatch = event("item/completed", item=dict(ITEM, id="other"))
        self.server.receive = Mock(side_effect=[*COMPACT, mismatch, DONE])
        with self.assertRaisesRegex(RuntimeError, "Unmatched"):
            self.server.compact("parent")

    def test_compaction_inconclusive_does_not_signal_retry(self):
        self.server.receive = Mock(side_effect=[*COMPACT, DONE])
        with self.assertRaisesRegex(RuntimeError, "Unconfirmed") as error:
            self.server.compact("parent")
        self.assertNotIsInstance(error.exception, CompactFailure)

    def test_lost_compaction_response_is_ambiguous(self):
        self.server.receive = Mock(side_effect=TimeoutError)
        with self.assertRaisesRegex(RuntimeError, "outcome unknown") as error:
            self.server.compact("parent")
        self.assertNotIsInstance(error.exception, CompactFailure)
        self.server.send.assert_called_once()

    def test_compaction_rejection(self):
        self.server.receive = Mock(return_value=dict(id=1, error=dict(code=-32001,
                                                                     message="busy")))
        with self.assertRaises(CompactFailure) as error:
            self.server.compact("parent")
        self.assertTrue(error.exception.retryable)
        self.assertIsNone(error.exception.turn_id)

    def test_compaction_interruption_cannot_trigger_retry(self):
        self.server.receive = Mock(side_effect=[*COMPACT, INTERRUPTED])
        with self.assertRaises(UserStopped):
            self.server.compact("parent")

    def test_compaction_failed_turn(self):
        for info, retryable in [("serverOverloaded", True), ("usageLimitExceeded", False),
                                ({"httpConnectionFailed": {"httpStatusCode": 503}}, True),
                                ("badRequest", False)]:
            with self.subTest(info=info):
                server = Native(Path.cwd())
                server.send = Mock()
                turn = dict(id="t", status="failed", error=dict(codexErrorInfo=info))
                server.receive = Mock(side_effect=[*COMPACT, event("turn/completed", turn=turn)])
                with self.assertRaises(CompactFailure) as error:
                    server.compact("parent")
                self.assertEqual(error.exception.retryable, retryable)
                self.assertEqual(error.exception.turn_id, "t")

    def test_failed_work_turn_is_reconciled_without_stale_occupancy(self):
        failure = event("turn/completed", turn=dict(id="t", status="failed"))
        self.assertEqual(self.work(USAGE, failure), ("t", None, None))
        self.server.send.assert_called_once()
