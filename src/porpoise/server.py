"""A private stdio Codex App Server for native supervision."""
from collections import deque
import json
import queue
from pathlib import Path
import shutil
import subprocess
import threading
import time

from . import quota


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def read_lines(pipe, inbox, closed):
    for line in pipe:
        inbox.put(line)
    inbox.put(None)
    closed.set()


def codex_path():
    command = shutil.which("codex")
    if command:
        return command
    bundled = "ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
    for root in (Path("/Applications"), Path.home() / "Applications"):
        command = shutil.which(str(root / bundled))
        if command:
            return command
    raise FileNotFoundError("Codex executable missing. Check your command search path "
                            "or the ChatGPT application in /Applications or ~/Applications.")


class Server:
    def __init__(self, project, fd=None):
        self.project = project
        self.fd = fd
        self.seq = 0
        self.inbox = queue.Queue()
        self.output_closed = threading.Event()
        self.policy_thread = None
        self.deferred = deque()
        self.monitoring = False
        self.attention = None
        self.session = None
        self.report = print
        self.stage = "initialize"

    def __enter__(self):
        self.proc = subprocess.Popen(
            [codex_path(), "app-server", "--stdio"], cwd=self.project, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True,
            pass_fds=() if self.fd is None else (self.fd,))
        threading.Thread(target=read_lines, args=(self.proc.stdout, self.inbox, self.output_closed),
                         daemon=True).start()
        try:
            self.call("initialize", capabilities=dict(experimentalApi=True),
                      clientInfo=dict(name="porpoise", version="0.4.0.dev0"))
            self.send(method="initialized")
        except BaseException as error:
            self.__exit__(type(error), error, error.__traceback__)
            raise
        return self

    def __exit__(self, kind, error, traceback):
        if error is not None:
            error.stage = self.stage
        try:
            self.close()
            if error is not None:
                error.server_stopped = True
        except Exception as cleanup:
            if error is None:
                cleanup.stage = "shutdown"
                raise
            error.cleanup = cleanup
            self.report("Server cleanup also failed:", str(cleanup)[:240])

    def send(self, **message):
        print(json.dumps(message), file=self.proc.stdin, flush=True)

    def limits(self):
        result = self.call("account/rateLimits/read")
        return quota.parse(result, time.time())


def final_answer(items):
    answers = [e["text"] for e in items if e["type"] == "agentMessage"
               and e.get("phase") == "final_answer"]
    require(len(answers) == 1, "Expected one final answer")
    return answers[0].strip()
