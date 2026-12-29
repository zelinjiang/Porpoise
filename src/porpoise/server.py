"""A private stdio Codex App Server for native supervision."""
import json
import queue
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
            self.call("initialize", clientInfo=dict(name="porpoise", version="0.3.0.dev0"))
            self.send(method="initialized")
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_):
        self.close()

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
