"""A private stdio Codex App Server per bounded dispatch."""
import json
import os
import queue
import signal
import subprocess
import threading
import time

from . import quota


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def read_lines(pipe, inbox):
    for line in pipe:
        inbox.put(line)
    inbox.put(None)


class Server:
    def __init__(self, project, fd=None):
        self.project = project
        self.fd = fd
        self.seq = 0
        self.inbox = queue.Queue()

    def __enter__(self):
        self.proc = subprocess.Popen(
            ["codex", "app-server", "--stdio"], cwd=self.project, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True,
            pass_fds=() if self.fd is None else (self.fd,))
        threading.Thread(target=read_lines, args=(self.proc.stdout, self.inbox),
                         daemon=True).start()
        try:
            self.call("initialize", clientInfo=dict(name="porpoise", version="0.2"))
            self.send(method="initialized")
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(timeout=5)
            raise
        require(self.proc.returncode == 0, "Unclean App Server exit")
        try:
            os.killpg(self.proc.pid, 0)
        except ProcessLookupError:
            return
        raise RuntimeError("App Server process group still exists")

    def send(self, **message):
        print(json.dumps(message), file=self.proc.stdin, flush=True)

    def receive(self, seconds):
        try:
            line = self.inbox.get(timeout=max(0, seconds))
        except queue.Empty:
            raise TimeoutError("App Server timeout") from None
        require(line, "App Server disconnected")
        msg = json.loads(line)
        require(not ("method" in msg and "id" in msg), "Unexpected server request")
        if "error" in msg:
            raise RuntimeError(msg["error"]["message"][:240])
        return msg

    def call(self, method, **params):
        self.seq += 1
        self.send(id=self.seq, method=method, params=params)
        end = time.monotonic() + 30
        while True:
            msg = self.receive(end - time.monotonic())
            if msg.get("id") == self.seq:
                return msg["result"]

    def limits(self):
        result = self.call("account/rateLimits/read")
        return quota.parse(result, time.time())

    def check_latest(self, thread, turn):
        page = self.call("thread/turns/list", threadId=thread, itemsView="notLoaded",
                         sortDirection="desc", limit=1)
        require([(t["id"], t["status"]) for t in page["data"]] == [(turn, "completed")],
                "Session changed since checkpoint")

    def open_thread(self, previous, write):
        options = dict(cwd=str(self.project), approvalPolicy="never",
                       sandbox="workspace-write" if write else "read-only",
                       config={"agents.max_depth": 1, "agents.max_threads": 1,
                               "sandbox_workspace_write.network_access": False,
                               "sandbox_workspace_write.writable_roots": [],
                               "sandbox_workspace_write.exclude_tmpdir_env_var": True,
                               "sandbox_workspace_write.exclude_slash_tmp": True})
        if previous:
            start = self.call("thread/resume", threadId=previous, excludeTurns=True, **options)
        else:
            start = self.call("thread/start", ephemeral=False, **options)
        thread, sandbox = start["thread"], start["sandbox"]
        require(not thread["ephemeral"] and start["cwd"] == str(self.project)
                and start["approvalPolicy"] == "never", "Unexpected session settings")
        require(thread["id"] == previous if previous else not thread["turns"], "Unexpected history")
        require(sandbox["type"] == ("workspaceWrite" if write else "readOnly")
                and not sandbox.get("networkAccess") and not sandbox.get("writableRoots"),
                f"Unexpected sandbox {sandbox}")
        if write:
            require(sandbox.get("excludeTmpdirEnvVar") and sandbox.get("excludeSlashTmp"),
                    f"Additional temporary roots {sandbox}")
        return thread["id"]

    def execute(self, tid, inputs, snapshot, deadline):
        response = self.call("turn/start", threadId=tid, input=inputs, effort="medium")
        turn = response["turn"]["id"]
        items, usage, pause = [], None, None
        poll = time.time() + quota.interval(snapshot)
        pending = None
        completed = False
        while True:
            if time.time() >= deadline:
                self.send(id=self.seq + 1, method="turn/interrupt",
                          params=dict(threadId=tid, turnId=turn))
                raise TimeoutError("Deadline during dispatch, reconcile manually")
            if time.time() >= poll:
                require(pending is None, "Quota read timed out during dispatch")
                self.seq += 1
                pending = self.seq
                self.send(id=self.seq, method="account/rateLimits/read", params={})
                poll = time.time() + 30
            try:
                msg = self.receive(min(deadline, poll) - time.time())
            except TimeoutError:
                continue
            if pending is not None and msg.get("id") == pending:
                pending = None
                snapshot = quota.parse(msg["result"], time.time())
                pause = max(quota.wake_at(snapshot) or 0, pause or 0) or None
                if completed:
                    break
                poll = time.time() + quota.interval(snapshot)
                continue
            method, p = msg.get("method"), msg.get("params", {})
            if p.get("threadId") != tid:
                continue
            if p.get("turnId", p.get("turn", {}).get("id")) != turn:
                continue
            if method == "item/completed":
                items.append(p["item"])
            if method == "thread/tokenUsage/updated":
                usage = p["tokenUsage"]
            if method == "turn/completed":
                require(p["turn"]["status"] == "completed", "Supervisor turn failed")
                completed = True
                if pending is None:
                    break
        require(usage is not None, "Missing supervisor usage")
        return turn, items, usage, pause

    def child_result(self, parent, child, check_path):
        loaded = self.call("thread/loaded/list")
        require(not loaded["nextCursor"] and set(loaded["data"]) <= {parent, child},
                "Unexpected loaded threads")
        thread = self.call("thread/read", threadId=child, includeTurns=True)["thread"]
        require(thread["id"] == child and thread["parentThreadId"] == parent,
                "Unconfirmed parent relationship")
        require(len(thread["turns"]) == 1, "Unexpected child turn count")
        turn = thread["turns"][0]
        require(turn["status"] == "completed" and turn.get("itemsView","full") == "full",
                "Incomplete child turn")
        checked = False
        for item in turn["items"]:
            require(item["type"] in ("agentMessage", "reasoning", "userMessage",
                                      "commandExecution", "fileChange", "contextCompaction"),
                    "Unexpected child activity: " + item["type"])
            if item["type"] in ("commandExecution", "fileChange"):
                require(item["status"] == "completed", "Failed child tool")
            if item["type"] == "commandExecution":
                require(item["exitCode"] == 0, "Child command failed")
                if check_path and check_path in item["command"]:
                    checked = True
        require(not check_path or checked, "Missing command referencing verification artifact")
        return final_answer(turn["items"]), turn["id"]


def final_answer(items):
    answers = [e["text"] for e in items if e["type"] == "agentMessage"
               and e.get("phase") == "final_answer"]
    require(len(answers) == 1, "Expected one final answer")
    return answers[0].strip()
