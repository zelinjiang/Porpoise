"""Run a natural-language task with local Codex supervision."""
import argparse
import json
from pathlib import Path
import signal
import sys
import time

from . import mission, summary
from .journal import Journal, JournalBusy
from .native import Native


def report(*parts, raw=False):
    message = " ".join(map(str, parts))
    if raw:
        print(message, flush=True)
        return
    stamp = mission.local_time(time.time())
    if sys.stdout.isatty():
        color = "32" if message.startswith(("🍺", "All agents stopped.", "🟢")) else "36"
        if message.startswith(("Failure", "Stop unconfirmed", "Server cleanup also failed",
                               "No task dispatched")):
            color = "31"
        elif message.startswith(("Pause", "Stopping", "⏳", "🛑", "User action", "Stopped",
                                 "Connection unavailable", "Allowance unavailable")):
            color = "33"
        message = f"\033[{color}m{message}\033[0m"
    print(f"[{stamp}] {message}", flush=True)


def parse_args():
    parser = argparse.ArgumentParser(prog="porpoise", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("quota")
    start = commands.add_parser("start", allow_abbrev=False)
    source = start.add_mutually_exclusive_group(required=True)
    source.add_argument("--prompt", metavar="TEXT", help="literal task instructions")
    source.add_argument("--prompt-file", type=Path, metavar="PATH",
                        help="local UTF-8 text or Markdown file with task instructions")
    start.add_argument("--project", type=Path, required=True)
    start.add_argument("--quota-reserve", type=int, default=10, metavar="PERCENT",
                       help="five-hour reserve (default 10). Set the higher drain line with --drain-threshold")
    start.add_argument("--drain-threshold", type=int, metavar="PERCENT",
                       help="stop new assignments above the reserve (default: reserve + 10)")
    start.add_argument("--context-threshold", type=int, default=70, metavar="PERCENT",
                       help="compact above this occupancy at a pause (default 70)")
    start.add_argument("--allow-new-thread", action="store_true",
                       help="allow fallback only after compaction fails or stays too long")
    start.add_argument("--model", help="pin supervisor model (default: resolve at first turn)")
    start.add_argument("--reasoning-effort", default="medium",
                       choices=["low", "medium", "high", "xhigh"],
                       help="supervisor reasoning effort (default medium)")
    resume = commands.add_parser("resume")
    status = commands.add_parser("status")
    cancel = commands.add_parser("cancel")
    for cmd in (resume, status, cancel):
        cmd.add_argument("project", type=Path)
        cmd.add_argument("run")
    for cmd in (start, resume):
        cmd.add_argument("--once", action="store_true", help="stop at the next safe boundary")
    return parser.parse_args()


def run(args):
    if args.command == "quota":
        native = Native(Path.cwd())
        native.report = lambda *parts: print(*parts, file=sys.stderr, flush=True)
        with native as server:
            print(json.dumps(server.limits()))
        return
    journal = Journal(args.project)
    if args.command == "status":
        print(json.dumps(journal.snapshot(args.run), ensure_ascii=False, indent=2))
        return
    try:
        with journal:
            if args.command == "start":
                # Decoding bytes avoids universal-newline translation in read_text().
                text = (args.prompt_file.read_bytes().decode("utf-8")
                        if args.prompt_file is not None else args.prompt)
                run_id = mission.start(journal, text, args)
            else:
                run_id = args.run
                state = journal.load(run_id)
                if state.get("version") != 2:
                    raise ValueError("Only V2 open tasks are supported")
            report(run_id, journal.path)
            report("log", journal.log_path(run_id))
            if args.command == "cancel":
                if state["status"] in ("running", "compacting", "closing", "stopping"):
                    journal.request_cancel(run_id)
                    mission.advance(journal, run_id, report, once=True)
                else:
                    report("Stopping task...")
                    mission.cancel_run(journal, state)
                    report("🛑 Task stopped by user.")
                    report(summary.terminal(state), raw=True)
                return
            report("Checking project and allowance." if args.command == "start" else "Checking saved task.")
            previous = signal.signal(signal.SIGINT, lambda *_: journal.request_cancel(run_id))
            try:
                mission.advance(journal, run_id, report, args.once)
            finally:
                signal.signal(signal.SIGINT, previous)
    except JournalBusy:
        if args.command != "cancel":
            raise
        pending = journal.request_cancel(args.run)
        report("Stopping task... cancellation requested" if pending else "already stopped", args.run)


def main():
    try:
        run(parse_args())
    except (RuntimeError, ValueError, OSError, KeyError, TypeError) as error:
        sys.exit(f"[{mission.local_time(time.time())}] Failed: {error}")
