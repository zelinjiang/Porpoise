"""Codex App Server transport for a persistent supervisor and native compaction."""
import json
import os
import queue
import time

from . import quota
from .server import Server, require


DRAIN_GRACE = 900
PAUSE_GRACE = 120
ESCALATE_GRACE = 60
INTERRUPT_GRACE = 120
VERIFY_GRACE = 30

DRAIN = (
    "DRAIN now. Do not start or reactivate any workers, including verifiers. "
    "Let current workers finish naturally. As soon as they finish, reconcile "
    "and end this turn with the checkpoint. Use done only if already verified, "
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
        self.checks = {}
        self.active = set()
        self.finished = set()
        self.possible_restart = set()
        self.violation = self.stopped = False
        self.supervisor_interrupt = False

    def begin(self, phase, snapshot=None):
        if self.phase and (phase == "drain" or self.phase != "drain"):
            return
        self.phase = phase
        self.deadline = time.monotonic() + (DRAIN_GRACE if phase == "drain" else PAUSE_GRACE)
        instruction = DRAIN if phase == "drain" else PAUSE
        if snapshot:
            instruction += (f" Remaining: five-hour {snapshot['five']['remaining']}%, "
                            f"weekly {snapshot['week']['remaining']}%.")
        self.signal(instruction, snapshot)

    def signal(self, text, snapshot=None):
        self.server.event(self.phase, active=len(self.active), snapshot=snapshot)
        self.instruction = text
        self.steers.clear()
        self.retry = 0

    def tick(self, now):
        if now >= self.deadline:
            if self.phase == "drain":
                self.begin("pause")
            elif self.phase == "pause":
                self.phase, self.deadline = "escalate", now + ESCALATE_GRACE
                self.signal(ESCALATE)
            elif self.phase == "escalate":
                self.phase, self.deadline = "interrupt", now + INTERRUPT_GRACE
                self.retry = float("inf")
                # Never interrupt a worker based on a stale start notification.
                for child in sorted(self.active):
                    seq = self.server._request("thread/turns/list", threadId=child,
                                               sortDirection="desc", limit=1, itemsView="notLoaded")
                    self.checks[seq] = child
            elif self.phase == "interrupt":
                self.phase, self.deadline = "verify", now + VERIFY_GRACE
                self.server.event("supervisor_interrupt")
                self.server._request("turn/interrupt", threadId=self.tid, turnId=self.turn)
                self.supervisor_interrupt = True
            else:
                raise PauseViolation("Supervisor shutdown unconfirmed after interrupt")
        if now >= self.retry:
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
        elif seq in self.checks:
            child = self.checks.pop(seq)
            latest = (msg.get("result") or {}).get("data", [])
            if child in self.active and latest and latest[0]["status"] == "inProgress":
                self.server.forced.add(child)
                self.server.event("worker_interrupt", child=child)
                self.server._request("turn/interrupt", threadId=child, turnId=latest[0]["id"])

    def worker(self, item):
        if item["type"] == "collabAgentToolCall" and item["status"] == "completed":
            if self.phase and item["tool"] in ("spawnAgent", "resumeAgent", "followupTask"):
                self.violation = True
            return
        if item["type"] != "subAgentActivity":
            return
        kind, child = item["kind"], item["agentThreadId"]
        if kind == "started":
            if self.phase:
                self.violation = True
            self.active.add(child)
            self.finished.discard(child)
        elif kind == "interacted" and child in self.finished:
            # A send_message can race a completion. Only a new turn or
            # second terminal event demonstrates actual reactivation.
            if self.phase:
                self.possible_restart.add(child)
            self.active.add(child)
            self.finished.discard(child)
        elif kind in ("completed", "interrupted"):
            if child in self.possible_restart:
                self.violation = True
            self.active.discard(child)
            self.finished.add(child)
            if kind == "interrupted":
                self.server.forced.add(child)
                self.server.event("worker_interrupted", child=child)
        if self.violation:
            self.begin("pause")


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

    @staticmethod
    def cancelled():
        return False

    def event(self, name, **fields):
        pass

    def close(self):
        # The server inherits the run lock. Leave it held if shutdown takes too long.
        self.proc.stdin.close()
        code = self.proc.wait(timeout=30)
        self.proc.stdout.close()
        require(code == 0, "Unclean App Server exit")
        for _ in range(50):
            try:
                os.killpg(self.proc.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        raise RuntimeError("App Server process group still exists")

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
        require(not ("method" in msg and "id" in msg), "Unexpected server request")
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
        raise TimeoutError("App Server timeout")

    def open(self, previous, model, effort, readonly=False):
        config = {"agents.max_depth": 1,
                  "model_reasoning_effort": effort,
                  "sandbox_workspace_write.network_access": False,
                  "sandbox_workspace_write.writable_roots": [],
                  "sandbox_workspace_write.exclude_tmpdir_env_var": True,
                  "sandbox_workspace_write.exclude_slash_tmp": True}
        options = dict(cwd=str(self.project), approvalPolicy="never",
                       sandbox="read-only" if readonly else "workspace-write", config=config)
        if model:
            options["model"] = model
        if previous:
            start = self.call("thread/resume", threadId=previous, excludeTurns=True, **options)
        else:
            start = self.call("thread/start", ephemeral=False, **options)
        thread, sandbox = start["thread"], start["sandbox"]
        require(not thread["ephemeral"] and start["cwd"] == str(self.project)
                and start["approvalPolicy"] == "never", "Unexpected session settings")
        require(thread["id"] == previous if previous else not thread["turns"], "Unexpected history")
        require(not sandbox.get("networkAccess"), "Unexpected network access")
        if readonly:
            require(sandbox["type"] == "readOnly", "Expected read-only checkpoint repair")
        else:
            require(sandbox["type"] == "workspaceWrite" and not sandbox.get("writableRoots")
                    and sandbox.get("excludeTmpdirEnvVar") and sandbox.get("excludeSlashTmp"),
                    "Unexpected workspace sandbox")
        require(start["model"] and (not model or start["model"] == model)
                and start.get("reasoningEffort") == effort, "Model or reasoning effort mismatch")
        return thread["id"], start["model"]

    def work(self, tid, model, effort, prompt, snapshot, reserve, on_start):
        self.stop_snapshot = None
        self.forced = set()
        if self.cancelled():
            raise UserStopped("Stopped before dispatch")
        poll = time.monotonic() + quota.poll_seconds(snapshot, reserve)
        response = self.call("turn/start", threadId=tid, model=model, effort=effort,
                             input=[dict(type="text", text=prompt)])
        turn = response["turn"]["id"]
        on_start(turn)
        context = _Context()
        shutdown = _Shutdown(self, tid, turn)
        pending = pause = None
        while True:
            now = time.monotonic()
            if self.cancelled():
                shutdown.stopped = True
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
            wait = min(poll, shutdown.retry, shutdown.deadline) - now
            if self.cancelled is not Native.cancelled:
                wait = min(1, wait)
            try:
                msg = self.receive(wait)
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
                    if quota.draining(snapshot, reserve):
                        if (self.stop_snapshot is None or
                                quota.recheck_at(snapshot, reserve) >=
                                quota.recheck_at(self.stop_snapshot, reserve)):
                            self.stop_snapshot = snapshot
                        pause = "quota"
                        shutdown.begin("pause" if quota.limited(snapshot, reserve) else "drain",
                                       snapshot)
                continue
            if "id" in msg:
                shutdown.reply(msg)
                continue
            method, p = msg.get("method"), msg.get("params", {})
            if (method == "turn/started" and shutdown.phase and
                    (p.get("threadId") in shutdown.finished or
                     p.get("threadId") in shutdown.possible_restart)):
                shutdown.violation = True
                shutdown.begin("pause")
            if p.get("threadId") != tid or p.get("turnId", p.get("turn", {}).get("id")) != turn:
                continue
            context.observe(method, p)
            if method == "item/completed":
                shutdown.worker(p["item"])
            if method == "turn/completed":
                status = p["turn"]["status"]
                if shutdown.stopped or self.cancelled() or (
                        status == "interrupted" and not shutdown.supervisor_interrupt):
                    raise UserStopped("Supervisor stopped by user")
                if shutdown.violation:
                    raise PauseViolation("New worker dispatched after stop signal")
                if status == "interrupted":
                    raise PauseViolation("Supervisor interrupted without a confirmed checkpoint")
                if status == "failed":
                    # Reconcile this exact terminal turn and partial files.
                    # Never replay the original dispatch after a stream failure.
                    self.event("work_failed")
                    return turn, None, pause
                require(status == "completed", "Unknown supervisor turn status")
                return turn, None if context.item else context.usage, pause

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
