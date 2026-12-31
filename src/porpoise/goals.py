"""Native goal lifecycle. Only the supervisor evaluates the task."""
from pathlib import Path

from . import progress
from .server import require


OBJECTIVE = "Complete the user's task in this conversation and report the result to the user."

DRAIN = ("DRAIN. Stop all new assignments. Let active workers finish naturally. "
         "Reconcile their results and end this turn promptly with a natural progress update. "
         "Mark complete only if the task is finished. Otherwise leave the goal paused.")
PAUSE = ("PAUSE. Stop dispatch immediately. Tell every active worker to save partial "
         "work and finish promptly. Reconcile results, summarize progress and remaining "
         "work in natural language, and end this turn without waiting for a reset.")
ESCALATE = ("ESCALATE. No new assignments. Interrupt only active workers unresponsive "
            "to PAUSE. Identify uncertain work and partial paths in your progress update.")


GUIDANCE = """You are the supervisor. Preserve the user's instructions and incorporate later
updates. You decide the plan, progress, acceptance and completion. Use the native
goal to signal completion when the actual user task is satisfied. The controller
attaches it during the first user turn. Never repeat an assignment just because
the goal appeared. Reply naturally in the user's language, with a final answer
after marking the goal complete. Give short useful updates as work progresses.

Coordinate native subagents for substantive analysis, implementation, testing
and validation except for trivial checks. Give each small recoverable unit a
distinct owner, disjoint writes, inputs, constraints, acceptance criteria, paths
and stop rules. Run independent units in parallel as dependencies and capacity
allow. Review concise receipts with evidence, uncertainties and remaining work.
Use a fresh name and fresh context (fork_turns="none" where supported). Reuse
a worker only for immediate corrections or retesting of that same unit in the
same allowance window when cheaper. Always use fresh workers after a quota reset.
Workers may choose reasoning effort. Never delegate recursively or start model
work outside the native family. Never end with active workers.

Porpoise manages allowance. Never poll it or wait for resets. On DRAIN stop
all new assignments, let workers finish naturally and reconcile results. On
PAUSE stop dispatch and relay PAUSE to all active workers, have each preserve
partial results and stop promptly. Interrupt unresponsive workers only on
ESCALATE. Report confirmed progress, uncertain work and next steps naturally.
While winding down keep the goal paused unless the task is genuinely complete.
On reactivation inspect partial results first. Always dispatch NEW workers
after an allowance reset. Never wake workers from a previous window."""


def instructions(state, snapshot, line):
    parts = [GUIDANCE, f"Stop new assignments at {line}% five-hour remaining. "
             f"Pause at {state['reserve']}% five-hour or 5% weekly."]
    window = [snapshot["five"]["reset"], snapshot["week"]["reset"]]
    if state.get("window") and state["window"] != window:
        parts.append("This is a new window. Use fresh workers only.")
    if state["status"] == "repair":
        parts.append("Read-only reconciliation. Inspect preceding work, user updates, "
                     "worker receipts and files. Do not delegate or contact workers, "
                     "rerun tasks, write files or start new verification. Keep uncertain "
                     "work open. Preserve DRAIN or PAUSE and report outstanding work naturally.")
        parts.append("Reconciliation reason: " + state["reason"])
    if state.get("forced"):
        parts.append("Check interrupted work before continuing: " + ", ".join(state["forced"]))
    if state.get("changed"):
        parts.append("Reconcile changed paths: " + ", ".join(state["changed"]))
    if state["status"] == "replace":
        parts.append("Previous supervisor: " + state["supervisor"])
        for tid, receipt in state["workers"].items():
            parts.append(f"Worker {tid}, last turn {receipt['turn']}: {receipt['status']}.")
        if state["artifacts"]:
            parts.append("File receipts: " + ", ".join(state["artifacts"]))
        if state.get("progress"):
            parts.append("Latest supervisor update: " + state["progress"]["message"])
        parts.append("Verify existing progress against the task before delegating anything.")
    return "\n".join(parts)


def read(server, tid):
    return server.call("thread/goal/get", threadId=tid)["goal"]


def pause(server, tid):
    goal = read(server, tid)
    if goal and goal["status"] == "active":
        server.call("thread/goal/set", threadId=tid, status="paused", origin="automatic")


def launch(server, tid, model, effort, prompt, record):
    if prompt is not None:
        # A real user item survives thread/read. Injected history alone does not.
        response = server.call("turn/start", threadId=tid, model=model, effort=effort,
                               input=[dict(type="text", text=prompt)])
        turn = response["turn"]["id"]
        record(turn)
        server.call("thread/goal/set", threadId=tid, objective=OBJECTIVE, origin="user")
        return turn
    # Reactivation itself schedules work. Never follow it with turn/start.
    server.call("thread/goal/set", threadId=tid, status="active", origin="automatic")
    return None


def remember(state, turn):
    """Retain only the latest supervisor update and the turn that produced it."""
    for item in reversed(turn["items"]):
        if item["type"] == "agentMessage" and item.get("text", "").strip():
            state["progress"] = dict(turn=turn["id"], message=item["text"])
            break


def evidence(state, project, items):
    """Only hash project-local file receipts. Never retain patches or infer acceptance."""
    root = Path(project).resolve()
    for item in items:
        if item["type"] != "fileChange" or item.get("status") != "completed":
            continue
        for change in item["changes"]:
            path = Path(change["path"])
            if path.is_absolute() and path.is_relative_to(root):
                path = path.relative_to(root)
            if path.is_absolute() or ".." in path.parts:
                continue
            name = str(path)
            if change["kind"]["type"] == "delete":
                state["artifacts"].pop(name, None)
                continue
            try:
                state["artifacts"].update(progress.digests({"artifacts": [name]}, root))
            except (OSError, RuntimeError):
                # A partial receipt is not evidence of a stable file.
                state["artifacts"].pop(name, None)


def settle(goal, state, turn):
    status = goal["status"] if goal else None
    state["goal_status"] = status
    state["retries"] = 0
    state.pop("reason", None)
    state.pop("changed", None)
    if status == "complete":
        require(turn["status"] == "completed" and any(
            item["type"] == "agentMessage" and item.get("phase") == "final_answer"
            and item.get("text", "").strip() for item in turn["items"]),
            "Unconfirmed final reply")
        state.update(status="done", wake=None)
    elif status == "blocked":
        state.update(status="blocked", reason="Native goal blocked. Review the supervisor thread.")
    else:
        state.update(status="ready")
