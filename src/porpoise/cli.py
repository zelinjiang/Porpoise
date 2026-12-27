"""One local run, one bounded native delegation per step."""
import argparse
import json
from pathlib import Path
import sys

from . import controller
from .journal import Journal
from .server import Server


def report(*parts):
    print(*parts, flush=True)


def parse_args():
    parser = argparse.ArgumentParser(prog="porpoise", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("quota")
    start = commands.add_parser("start")
    start.add_argument("spec", type=Path)
    start.add_argument("--project", type=Path)
    start.add_argument("--simulate-reset-after")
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
        with Server(Path.cwd()) as server:
            print(json.dumps(server.limits()))
        return
    if args.command == "start":
        spec = json.loads(args.spec.read_text())
        controller.validate(spec)
        project = args.project or args.spec.parent / spec["project"]
    else:
        project = args.project
    if args.command == "status":
        print(json.dumps(Journal(project).snapshot(args.run), indent=2))
        return
    with Journal(project) as journal:
        if args.command == "start":
            run_id = controller.start_run(journal, spec, args.simulate_reset_after)
        else:
            run_id = args.run
            state = journal.load(run_id)
        report(run_id, journal.path)
        if args.command == "cancel":
            controller.cancel_run(journal, state)
            report("cancelled")
            return
        controller.advance(journal, run_id, report, args.once)


def main():
    try:
        run(parse_args())
    except (RuntimeError, ValueError, OSError, KeyError, TypeError) as error:
        sys.exit(f"Stopped: {error}")
