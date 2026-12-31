"""Codex App Server transport for a persistent supervisor and native compaction."""
import json
import os
import queue
import subprocess
import time

from . import goals, quota
from .members import active_turns, pages
from .server import Server, require


PAUSE_GRACE = 120
ESCALATE_GRACE = 60
INTERRUPT_GRACE = 120
VERIFY_GRACE = 30

DRAIN = (
    "DRAIN now. Do not start or reactivate any workers. "
    "Let current workers finish naturally. As soon as they finish, reconcile "
    "and end this turn with the checkpoint. Use done only if complete, "
    "otherwise paused. Do not wait for the reserve or reset."
)
PAUSE = (
    "PAUSE now. Stop dispatching immediately. Relay PAUSE to every active worker "
    "via send_message. Have each save partial results, report ownership, status, "
    "evidence paths and remaining work, then finish. Let them finish safely. "
    "Reconcile all workers and artifacts, return the paused checkpoint in the "
    "original format, then end this turn. Do not wait for quota recovery."
)
ESCALATE = (
    "ESCALATE. Still no dispatch. Check native worker statuses now. Use "
    "interrupt_agent only on workers still active and unresponsive to PAUSE. "
    "Record interrupted work as unfinished and uncertain, including partial "
    "paths and the last confirmed progress. End with the checkpoint now."
)


class UserStopped(RuntimeError):
    """A user stop must never be retried as a transient work failure."""


class PauseViolation(RuntimeError):
    pass


class _Shutdown:
    """Advance one way only, even if quota changes during the handoff."""

    def __init__(self, server, tid, turn):
        self.server, self.tid, self.turn = server, tid, turn
        self.phase = self.instruction = None
        self.deadline = self.retry = float("inf")
        self.steers = set()
        self.interrupts = set()
        self.active = set()
        self.known = set()
        self.ended = self.stopped = False
        self.scan = float("inf")
        self.supervisor_interrupt = False

    def begin(self, phase, snapshot=None):
        if self.phase and (phase == "drain" or self.phase != "drain"):
            return
        if self.phase is None and self.server.goal_instructions:
            # Prevent automatic dispatch. The active family still needs steering
            # and, if the ordinary grace expires, the existing interrupt checks.
            goals.pause(self.server, self.tid)
        self.phase = phase
        self.deadline = float("inf") if phase == "drain" else time.monotonic() + PAUSE_GRACE
        if self.server.goal_instructions:
            instruction = goals.DRAIN if phase == "drain" else goals.PAUSE
        else:
            instruction = DRAIN if phase == "drain" else PAUSE
        if snapshot:
            instruction += (f" Remaining: five-hour {snapshot['five']['remaining']}%, "
                            f"weekly {snapshot['week']['remaining']}%.")
            if self.server.goal_instructions:
                instruction += (" After the allowance resets the controller reactivates "
                                "this goal. Use new workers only, even on this same thread.")
        self.signal(instruction, snapshot)

    def signal(self, text, snapshot=None):
        self.server.event(self.phase, active=len(self.active), snapshot=snapshot)
        self.instruction = text
        self.steers.clear()
        self.retry = float("inf") if self.ended else 0

    def inspect(self):
        active = active_turns(self.server, self.tid, self.known)
        self.active = set(active)
        self.known.update(active)
        if self.phase in ("interrupt", "verify"):
            for child, turn in active.items():
                if turn and (child, turn) not in self.interrupts:
                    self.interrupts.add((child, turn))
                    self.server.event("worker_interrupt", child=child, turn=turn)
                    self.server._request("turn/interrupt", threadId=child, turnId=turn)
        self.scan = time.monotonic() + 2

    def tick(self, now):
        if now >= self.deadline:
            if self.phase == "pause":
                self.phase = "escalate"
                self.deadline += ESCALATE_GRACE
                self.signal(goals.ESCALATE if self.server.goal_instructions else ESCALATE)
            elif self.phase == "escalate":
                self.phase = "interrupt"
                self.deadline += INTERRUPT_GRACE
                self.retry = float("inf")
                self.scan = now
            elif self.phase == "interrupt":
                self.phase = "verify"
                self.deadline += VERIFY_GRACE
                if not self.ended and self.server.turn_active(self.tid, self.turn):
                    self.server.event("supervisor_interrupt")
                    self.server._request("turn/interrupt", threadId=self.tid, turnId=self.turn)
                    self.supervisor_interrupt = True
            else:
                self.inspect()
                if not self.ended or self.active:
                    raise PauseViolation("Shutdown unconfirmed after interrupt")
        if now >= self.scan:
            self.inspect()
        if self.ended or not self.turn:
            self.retry = float("inf")
        elif now >= self.retry:
            self.steers.add(self.server._request(
                "turn/steer", threadId=self.tid, expectedTurnId=self.turn,
                input=[dict(type="text", text=self.instruction)]))
            self.retry = now + 10 if len(self.steers) < 3 else float("inf")

    def reply(self, msg):
        seq = msg.get("id")
        if seq in self.steers:
            if (msg.get("result") or {}).get("turnId") == self.turn:
                self.retry = float("inf")
                self.server.event("steer_confirmed", phase=self.phase)
            else:
                self.server.event("steer_unconfirmed", phase=self.phase)

    def worker(self, item):
        if item["type"] != "subAgentActivity" or item["kind"] == "interacted":
            return
        kind, child = item["kind"], item["agentThreadId"]
        if kind == "started":
            self.known.add(child)
            self.active.add(child)
        elif kind in ("completed", "interrupted"):
            self.active.discard(child)


class _Context:
    """Track a single turn. A compaction invalidates the previous request size."""

    def __init__(self):
        self.item = self.usage = None

    def observe(self, method, params, compact=False):
        item = params.get("item", {})
        if item.get("type") == "contextCompaction":
            if method == "item/started":
                self.item, self.usage = item["id"], None
            elif method == "item/completed":
                if self.item != item["id"]:
                    self.usage = None
                self.item = None
        if method != "thread/tokenUsage/updated":
            return
        self.usage = None
        reading = params.get("tokenUsage")
        try:
            quota.context_percent(reading)
        except ValueError:
            return
        # Native compaction reports an estimate with zero components just
        # before item/completed. A normal request here can still be pre-compact.
        if (compact or self.item) and any(reading["last"].get(k) != 0 for k in
                                          ("inputTokens", "cachedInputTokens", "outputTokens")):
            return
        self.usage = reading


class CompactFailure(RuntimeError):
    """Definite rejection or terminal failure. Lost replies are never retryable here."""

    def __init__(self, message, retryable, turn_id=None):
        super().__init__(message)
        self.retryable = retryable
        self.turn_id = turn_id


def _transient(info):
    if isinstance(info, dict):
        for key in ("httpConnectionFailed", "responseStreamConnectionFailed",
                    "responseStreamDisconnected", "responseTooManyFailedAttempts"):
            if key in info:
                status = info[key].get("httpStatusCode")
                return status is None or status in (408, 429) or 500 <= status < 600
    return info in ("serverOverloaded", "internalServerError", "rateLimitExceeded",
                    "flexUnavailable", "policyCapacityUnavailable")


class Native(Server):
    stop_snapshot = None
    drain_threshold = None
    goal_instructions = None
    initial_task = False

    @staticmethod
    def cancelled():
        return False

    def event(self, name, **fields):
        pass

    def close(self):
        self.report("Checking server shutdown. Keep the terminal open.")
        try:
            self.proc.stdin.close()
        except BrokenPipeError:
            pass
        for attempt in range(4):
            try:
                code = self.proc.wait(timeout=30 if attempt == 0 else 0)
            except subprocess.TimeoutExpired:
                code = None
            if code is not None:
                try:
                    os.killpg(self.proc.pid, 0)
                except ProcessLookupError:
                    self.proc.stdout.close()
                    if code != 0:
                        self.event("unclean_exit", pid=self.proc.pid, exit_code=code)
                        self.report("Server exited with code", code, "and its group is gone.")
                    return
            if attempt < 3:
                self.report(f"Cleanup pending. Keep Porpoise running. Check {attempt+1}/3 in one minute.")
                # The reader signals EOF on the last writer closing. It is
                # only a wake-up hint, not evidence that the group is gone.
                if self.output_closed.is_set():
                    time.sleep(60)
                else:
                    self.output_closed.wait(60)
        members = []
        try:
            ps = subprocess.run(["ps", "-axo", "pgid=,pid=,ppid=,state=,ucomm="],
                                capture_output=True, text=True, timeout=3)
            members = [line.strip()[:120] for line in ps.stdout.splitlines()
                       if line.split()[:1] == [str(self.proc.pid)]]
        except (OSError, subprocess.TimeoutExpired):
            pass
        self.event("cleanup_unconfirmed", pid=self.proc.pid, exit_code=code,
                   observed=len(members), members=members[:8])
        raise RuntimeError(f"Server group {self.proc.pid} exit unconfirmed (exit code {code}). "
                           "Check the run log. Resume after the group exits. Do not kill unknown processes.")

    def handle_request(self, msg):
        method = msg["method"]
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            self.send(id=msg["id"], result={"decision": "decline"})
        elif method == "item/permissions/requestApproval":
            self.send(id=msg["id"], result={"permissions": {}, "scope": "turn"})
        elif method == "mcpServer/elicitation/request":
            self.send(id=msg["id"], result={"action": "decline", "content": None})
        elif method in ("item/tool/requestUserInput", "tool/requestUserInput"):
            self.send(id=msg["id"], error={"code": -32000, "message": "User input required"})
        else:
            self.send(id=msg["id"], error={"code": -32601, "message": "Requires user intervention"})
        self.attention = method[:120]
        self.event("user_required", request=self.attention, thread=(msg.get("params") or {}).get("threadId"))

    def drain_inbox(self):
        while not self.inbox.empty():
            self.receive(0)
        if self.proc.poll() is not None:
            raise ConnectionError("Idle server exited")

    def _request(self, method, **params):
        self.seq += 1
        self.send(id=self.seq, method=method, params=params)
        return self.seq

    def receive(self, seconds):
        # Keep error envelopes intact so late quota and steer replies cannot
        # be mistaken for failures of a subsequent request.
        try:
            line = self.inbox.get(timeout=max(0, seconds))
        except queue.Empty:
            raise TimeoutError("App Server timeout") from None
        if not line:
            raise ConnectionError("App Server disconnected")
        msg = json.loads(line)
        if "method" in msg and "id" in msg:
            self.handle_request(msg)
            return {}
        return msg

    def call(self, method, **params):
        seq = self._request(method, **params)
        end = time.monotonic() + 30
        while time.monotonic() < end:
            msg = self.receive(end - time.monotonic())
            if msg.get("id") == seq:
                if "error" in msg:
                    raise RuntimeError(msg["error"]["message"][:240])
                return msg["result"]
            if self.monitoring and ("id" in msg or msg.get("method") in (
                    "turn/started", "thread/goal/updated", "turn/completed", "item/started",
                    "item/completed", "thread/tokenUsage/updated")):
                self.deferred.append(msg)
        raise TimeoutError("App Server timeout")

    def turn_active(self, tid, turn):
        latest = self.call("thread/turns/list", threadId=tid, sortDirection="desc",
                           limit=1, itemsView="notLoaded")["data"]
        return bool(latest and latest[0]["id"] == turn and latest[0]["status"] == "inProgress")

    def verify_project(self, start):
        """Run access checks under the supervisor's native policy, without a model turn."""
        profile = start.get("activePermissionProfile")
        sandbox = start.get("sandbox")
        hint = f"Confirm project access in Codex and obtain the required rights before resuming: {self.project}"
        if isinstance(profile, dict) and isinstance(profile.get("id"), str) and profile["id"]:
            options = dict(permissionProfile=profile["id"])
        elif (profile is None and isinstance(sandbox, dict)
              and sandbox.get("type") in ("workspaceWrite", "readOnly")):
            options = dict(sandboxPolicy=sandbox)
        else:
            raise RuntimeError("Unable to verify supervisor permissions. " + hint)
        missing = []
        for flag, label in (("-x", "enter"), ("-r", "read"), ("-w", "write")):
            try:
                result = self.call("command/exec", command=["/bin/test", flag, "."],
                                   cwd=str(self.project), **options)
            except (RuntimeError, OSError) as exc:
                raise RuntimeError(f"Unable to verify supervisor {label} access: {exc}. {hint}") from exc
            if (not isinstance(result, dict) or type(result.get("exitCode")) is not int
                    or result["exitCode"] not in (0, 1) or result.get("stderr")):
                raise RuntimeError(f"Unable to verify supervisor {label} access. {hint}")
            if result["exitCode"] == 1:
                missing.append(label)
        if missing:
            raise RuntimeError("Permission denied for supervisor: " + ", ".join(missing) + ". " + hint)
        self.event("project_verified")

    def open(self, previous, model, effort, readonly=False):
        key = (previous, model, effort, readonly)
        if previous and self.session == key and previous in pages(self, "thread/loaded/list"):
            return previous, model
        options = dict(cwd=str(self.project), config={"agents.max_depth": 1,
                                                       "model_reasoning_effort": effort})
        if self.goal_instructions:
            options["developerInstructions"] = self.goal_instructions
        if model:
            options["model"] = model
        expected = None
        if readonly:
            options.update(sandbox="read-only", approvalPolicy="never")
        elif previous:
            # A resume can replay a previous repair's read-only/never policy.
            # Resolve today's native project policy without submitting a turn.
            defaults = self.call("thread/start", ephemeral=True, **options)
            expected = defaults["sandbox"]
            self.policy_thread = defaults["thread"]["id"]
            mode = {"workspaceWrite": "workspace-write", "readOnly": "read-only"}.get(expected["type"])
            require(mode and defaults["thread"]["ephemeral"], "Cannot confirm native project permissions")
            self.call("thread/unsubscribe", threadId=self.policy_thread)
            options.update(sandbox=mode, approvalPolicy=defaults["approvalPolicy"])
        if previous:
            start = self.call("thread/resume", threadId=previous, excludeTurns=True, **options)
        else:
            start = self.call("thread/start", ephemeral=False, **options)
        thread, sandbox = start["thread"], start["sandbox"]
        require(not thread["ephemeral"] and start["cwd"] == str(self.project), "Unexpected session settings")
        require(thread["id"] == previous if previous else not thread["turns"], "Unexpected history")
        require(sandbox["type"] in ("workspaceWrite", "readOnly"),
                "Unable to verify project access with this native sandbox. Check the project in Codex.")
        if readonly:
            require(sandbox["type"] == "readOnly" and not sandbox.get("networkAccess")
                    and start["approvalPolicy"] == "never", "Expected read-only checkpoint repair")
        elif expected is not None:
            require(sandbox == expected and start["approvalPolicy"] == options["approvalPolicy"],
                    "Resumed permissions differ from native project settings")
        require(start["model"] and (not model or start["model"] == model)
                and start.get("reasoningEffort") == effort, "Model or reasoning effort mismatch")
        if not readonly:
            self.verify_project(start)
        self.session = (thread["id"], start["model"], effort, readonly)
        return thread["id"], start["model"]

    def work(self, tid, model, effort, prompt, snapshot, reserve, on_start):
        self.monitoring = True
        self.late = False
        try:
            return self._work(tid, model, effort, prompt, snapshot, reserve, on_start)
        finally:
            self.monitoring = False
            self.deferred.clear()

    def _work(self, tid, model, effort, prompt, snapshot, reserve, on_start):
        self.stop_snapshot = None
        require(not self.attention, "Resolve the pending native request before resuming")
        if self.cancelled():
            raise UserStopped("Stopped before dispatch")
        poll = time.monotonic() + quota.poll_seconds(snapshot, reserve)
        if self.goal_instructions:
            turn = goals.launch(self, tid, model, effort, prompt, on_start)
        else:
            response = self.call("turn/start", threadId=tid, model=model, effort=effort,
                                 input=[dict(type="text", text=prompt)])
            turn = response["turn"]["id"]
            on_start(turn)
        context = _Context()
        shutdown = _Shutdown(self, tid, turn)
        status = None
        awaiting_next = False
        pending = pause = None
        # A reactivated goal owns its start notification, including one received
        # before the goal/set response. Never manufacture another user message.
        while True:
            now = time.monotonic()
            if self.cancelled():
                shutdown.stopped = True
                shutdown.begin("pause")
            if self.attention:
                shutdown.begin("pause")
            if now >= poll:
                if pending is None:
                    pending = self._request("account/rateLimits/read")
                    poll = now + 30
                else:
                    pending = None
                    poll = now + 10
                    pause = pause or "unavailable"
                    self.event("quota_timeout")
                    shutdown.begin("pause")
            shutdown.tick(now)
            if shutdown.ended and not shutdown.active and (not awaiting_next or shutdown.phase):
                # goal/get can deliver a control notification before its response.
                if not self.goal_instructions or not any(
                        m.get("method") in ("turn/started", "thread/goal/updated")
                        and m["params"]["threadId"] == tid for m in self.deferred):
                    break
            wait = min(poll, shutdown.retry, shutdown.deadline, shutdown.scan) - now
            if self.cancelled is not Native.cancelled:
                wait = min(1, wait)
            try:
                msg = self.deferred.popleft() if self.deferred else self.receive(wait)
            except TimeoutError:
                continue
            if pending is not None and msg.get("id") == pending:
                pending = None
                now = time.monotonic()
                try:
                    snapshot = quota.parse(msg.get("result"), time.time())
                except ValueError:
                    poll = now + 10
                    pause = pause or "unavailable"
                    self.event("quota_unavailable")
                    shutdown.begin("pause")
                else:
                    poll = now + quota.poll_seconds(snapshot, reserve)
                    self.event("quota_read", **snapshot)
                    if quota.draining(snapshot, reserve, self.drain_threshold):
                        if (self.stop_snapshot is None or
                                quota.recheck_at(snapshot, reserve, self.drain_threshold) >=
                                quota.recheck_at(self.stop_snapshot, reserve, self.drain_threshold)):
                            self.stop_snapshot = snapshot
                        pause = "quota"
                        shutdown.begin("pause" if quota.limited(snapshot, reserve) else "drain",
                                       snapshot)
                continue
            if "id" in msg:
                shutdown.reply(msg)
                continue
            method, p = msg.get("method"), msg.get("params", {})
            if p.get("threadId") != tid:
                continue
            if method == "thread/goal/updated" and self.goal_instructions:
                self.event("goal_updated", thread=tid, turn=p.get("turnId"), status=p["goal"]["status"])
                if awaiting_next and p["goal"]["status"] != "active":
                    awaiting_next = False
                continue
            if method == "turn/started" and self.initial_task and p["turn"]["id"] == turn:
                self.initial_task = False
                self.event("task_started", turn=turn)
            if method == "turn/started" and self.goal_instructions:
                next_turn = p["turn"]["id"]
                if next_turn != turn:
                    turn = next_turn
                    awaiting_next = False
                    on_start(turn)
                    context = _Context()
                    shutdown.turn = turn
                    shutdown.ended = False
                    if shutdown.phase:
                        shutdown.signal(shutdown.instruction)
            if not turn or p.get("turnId", p.get("turn", {}).get("id")) != turn:
                continue
            context.observe(method, p)
            if method == "item/completed":
                shutdown.worker(p["item"])
            if method == "turn/completed":
                status = p["turn"]["status"]
                if self.goal_instructions:
                    goal = goals.read(self, tid)
                    if goal and goal["status"] == "active":
                        if not shutdown.phase and status == "completed" and not self.attention:
                            awaiting_next = True
                        else:
                            goals.pause(self, tid)
                shutdown.ended = True
                shutdown.inspect()
                if shutdown.active and not awaiting_next:
                    self.late = True
                    self.event("workers_pending", count=len(shutdown.active))
        if shutdown.stopped or self.cancelled() or (
                status == "interrupted" and not shutdown.supervisor_interrupt and not self.attention):
            raise UserStopped("Supervisor stopped by user")
        require(status in ("completed", "failed", "interrupted"), "Unknown supervisor turn status")
        if status == "failed":
            self.event("work_failed")
        return turn, None if context.item or status != "completed" else context.usage, pause

    def compact(self, tid):
        request = self._request("thread/compact/start", threadId=tid)
        deadline = time.monotonic() + 300
        context = _Context()
        turn = item_id = None
        acknowledged = finished = False
        while time.monotonic() < deadline:
            try:
                msg = self.receive(deadline - time.monotonic())
            except TimeoutError:
                break
            if msg.get("id") == request:
                if "error" in msg:
                    require(turn is None, "Conflicting compaction events")
                    error = msg["error"]
                    raise CompactFailure(error["message"][:240], error["code"] == -32001)
                acknowledged = "result" in msg
                continue
            method, p = msg.get("method"), msg.get("params", {})
            if p.get("threadId") != tid:
                continue
            if method == "turn/started":
                require(turn is None, "Unexpected concurrent turn during compaction")
                turn = p["turn"]["id"]
            if not turn or p.get("turnId", p.get("turn", {}).get("id")) != turn:
                continue
            context.observe(method, p, compact=True)
            if p.get("item", {}).get("type") == "contextCompaction":
                if method == "item/started":
                    require(item_id is None, "Duplicate compaction item")
                    item_id = p["item"]["id"]
                if method == "item/completed":
                    require(not finished and item_id == p["item"]["id"],
                            "Unmatched compaction item")
                    finished = True
            if method == "turn/completed":
                result = p["turn"]
                if result["status"] == "interrupted":
                    raise UserStopped("Compaction interrupted by user")
                require(acknowledged and item_id, "Unconfirmed compaction request")
                if result["status"] == "failed" and not finished:
                    error = result.get("error") or {}
                    raise CompactFailure(error.get("message", "Compaction failed")[:240],
                                         _transient(error.get("codexErrorInfo")), turn)
                require(result["status"] == "completed" and finished, "Unconfirmed compaction")
                return turn, context.usage
        raise RuntimeError("Compaction outcome unknown")
