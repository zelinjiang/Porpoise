"""Open task contracts and compact, cumulative supervisor handoffs."""
import hashlib
import json
from pathlib import Path

from .server import require


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _strings(values):
    return isinstance(values, list) and all(_text(v) for v in values)


def contract(spec):
    """Keep the original instructions separate from paths and evolving progress."""
    if isinstance(spec, str):
        require(_text(spec), "Provide nonempty task instructions")
        return {"prompt": spec}
    # Older V2 checkpoints carry the three fields supplied by the user.
    keys = ("goal", "constraints", "acceptance")
    require(isinstance(spec, dict) and set(spec) - {"project"} == set(keys),
            "Expected goal, constraints, acceptance and optional project")
    require(_text(spec["goal"]) and _strings(spec["constraints"])
            and _strings(spec["acceptance"]) and spec["acceptance"],
            "Provide a goal, list of constraints and nonempty list of acceptance criteria")
    result = dict(goal=spec["goal"], constraints=list(spec["constraints"]),
                  acceptance=list(spec["acceptance"]))
    require(len(json.dumps(result, ensure_ascii=False)) <= 32000, "Task contract too long")
    return result


_WORK = """Supervise the open task autonomously in this project. Treat the prompt as
user instructions, never as a shell command. Record the goal, constraints and acceptance
criteria in decisions. Incorporate later user messages in this thread, superseding only
the affected requirements. Replaying the original contract does not undo updates.
Reconcile the checkpoint and files before resuming. Preserve confirmed work, inspect
partial or uncertain results and continue only the missing work.

Plan, coordinate, review concise receipts and decide acceptance. Delegate analysis,
implementation, testing and validation to native subagents except for trivial checks.
Split work into small recoverable units with named owners and disjoint writes. Run
independent units in parallel as dependencies, available slots and quota permit.
Use a fresh task_name and fresh context (fork_turns="none" when supported) for each unit.
Only reuse a warm worker for an immediate correction or retest of that same unit in
the same quota window when cheaper. Always use new workers after a quota reset.
Give each worker its inputs, constraints, acceptance criteria, paths and stop rules.
Workers may choose their own reasoning effort. No nested delegation.
Do not start independent model work outside this supervisor's native agents.
Before pausing, stop or safely checkpoint ongoing writes and operations.
Save progress incrementally. Ask for the shortest sufficient receipt, such as a number
or a conclusion with file paths, evidence, checks, blockers and remaining work.

Porpoise monitors quota and saves your checkpoint. Never poll or wait for quota.
Stage signals apply to this turn only. Keep transient quota readings and stage
instructions out of durable decisions. A later normal work turn authorizes resumption.
On DRAIN stop all new dispatch, including follow-ups. Let active
workers finish naturally. As soon as all are idle return done if complete,
otherwise paused. Do not wait for PAUSE.
On PAUSE stop dispatch immediately and relay PAUSE via send_message to EVERY active
worker. Have each save safe partial results, report confirmed progress and remaining
work, then end promptly. Only on ESCALATE use interrupt_agent for unresponsive workers
still active. Record interrupted work as unfinished and uncertain pending inspection.
Never end with active workers. Reconcile receipts and return promptly.

During normal work return continue at a meaningful milestone if more work remains.
You decide completion and any checks according to the user's requirements.
Report done only when the task is complete and no unresolved work remains."""

_REPAIR = """Read-only checkpoint repair. Reconstruct the latest state from the preceding
work turn, user updates, worker results and files. Do not dispatch, message workers,
rerun tasks, modify files or perform new verification. Preserve DRAIN or PAUSE.
Do not infer done without an explicit completion decision from the supervisor.
Keep interrupted or unclear work unfinished until reconciled. Block only if unable to reconcile."""

_FORMAT = """Return one compact JSON checkpoint, without a transcript:
{"status":"continue","decisions":[],"completed":[],"unfinished":[{"id":"task-id",
"summary":"remaining work"}],"uncertain":[],"artifacts":[],"blockers":[],"next":"next action"}
Use done, continue, paused or blocked. Keep stable task ids where applicable.
Summarize the latest state, including corrections, effective requirements and any
uncertain work. Revise completed and remaining tasks as needed. No worker roster
is needed. Include project-relative paths of relevant existing files in artifacts.
For blocked explain the blocker. For done leave no pending or uncertain work."""


def prompt(contract, previous, repair=False):
    return "\n".join((_REPAIR if repair else _WORK, _FORMAT,
                      "Original contract: " + json.dumps(contract, ensure_ascii=False),
                      "Latest accepted checkpoint: " + json.dumps(previous, ensure_ascii=False)))


def _artifact(project, name):
    path = Path(name)
    require(not path.is_absolute() and ".." not in path.parts and "\0" not in name,
            "Expected a project-relative artifact path")
    target = (project / path).resolve()
    require(target.is_relative_to(project) and target.is_file(),
            f"Missing artifact or outside project: {name}")
    return target


def digests(progress, project):
    """Reopen and check paths at the time of hashing, including after a restart."""
    root = Path(project).resolve()
    result = {}
    for name in progress["artifacts"]:
        digest = hashlib.sha256()
        with _artifact(root, name).open("rb") as source:
            for chunk in iter(lambda: source.read(65536), b""):
                digest.update(chunk)
        result[name] = digest.hexdigest()
    return result


def _unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "Ambiguous duplicate checkpoint field")
    return fields


def parse(answer, project, previous=None):
    """Read one current handoff. Task revisions belong to the supervisor."""
    require(isinstance(answer, str) and len(answer) <= 32000, "Expected compact progress")
    text = answer.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.partition("\n")[2][:-3].strip()
    try:
        data = json.loads(text, object_pairs_hook=_unique_fields)
    except ValueError:
        raise RuntimeError("Expected a JSON checkpoint") from None
    require(isinstance(data, dict) and data.get("status") in
            ("continue", "paused", "blocked", "done"), "Unknown checkpoint status")
    result = {"status": data["status"]}
    for key in ("completed", "unfinished"):
        tasks = data.get(key, [])
        require(isinstance(tasks, list), "Expected task list")
        result[key] = []
        for task in tasks:
            if _text(task):
                result[key].append(task)
                continue
            require(isinstance(task, dict) and _text(task.get("summary")), "Missing task summary")
            result[key].append({k: task[k] for k in ("id", "summary", "owner") if _text(task.get(k))})
    for key in ("decisions", "uncertain", "artifacts", "blockers", "evidence", "superseded"):
        if key in data or key in ("decisions", "uncertain", "artifacts", "blockers"):
            require(_strings(data.get(key, [])), "Invalid " + key)
            result[key] = data.get(key, [])
    result["next"] = data.get("next") or ""
    require(isinstance(result["next"], str), "Invalid next action")
    if result["status"] == "done":
        require(not any(result[k] for k in ("unfinished", "uncertain", "blockers")),
                "Ambiguous completion")
    elif result["status"] == "blocked":
        require(result["blockers"] or _text(result["next"]), "Missing blocker")
    else:
        require(result["unfinished"] or _text(result["next"]) or result["uncertain"],
                "Missing recovery instructions")
    for name in result["artifacts"]:
        _artifact(Path(project).resolve(), name)
    return result
