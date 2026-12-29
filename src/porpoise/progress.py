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
Workers may choose their own reasoning effort. No nested delegation or detached jobs.
Save progress incrementally. Ask for the shortest sufficient receipt, such as a number
or a conclusion with file paths, evidence, checks, blockers and remaining work.

Porpoise monitors quota and saves your checkpoint. Never poll or wait for quota.
Stage signals apply to this turn only. Keep transient quota readings and stage
instructions out of durable decisions. A later normal work turn authorizes resumption.
On DRAIN stop all new dispatch, including follow-ups and verification. Let active
workers finish naturally. As soon as all are idle return done if already verified,
otherwise paused. Do not wait for PAUSE.
On PAUSE stop dispatch immediately and relay PAUSE via send_message to EVERY active
worker. Have each save safe partial results, report confirmed progress and remaining
work, then end promptly. Only on ESCALATE use interrupt_agent for unresponsive workers
still active. Record interrupted work as unfinished and uncertain pending inspection.
Never end with active workers. Reconcile receipts and return promptly.

During normal work return continue at a meaningful milestone if more work remains.
Before done, the LAST worker must be a fresh independent read-only verifier named
verify_<suffix>. Give it the original contract, effective updates and paths. Ask it
to check every criterion independently and begin its final answer with PASS followed
by concrete evidence only if all pass. Include its findings in evidence. Resolve
failures and seek a fresh check before declaring done."""

_REPAIR = """Read-only checkpoint repair. Reconstruct the preceding work turn's checkpoint
from its latest attempt, user updates, worker results and files. Report that work turn's
workers, including interrupted ones. Do not dispatch, message workers, rerun tasks,
modify files or perform new verification. Preserve DRAIN or PAUSE. Report done only
if the latest work already ended with an independent verifier's documented PASS.
Keep unverified work unfinished and uncertain. Block only if unable to reconcile."""

_FORMAT = """Reply only with one compact raw JSON object, no fences or transcript:
{"status":"continue","decisions":[],"superseded":[],"completed":[],
"unfinished":[{"id":"task-id","owner":"supervisor","summary":"progress and remaining work"}],
"workers":[{"name":"task_name","task":"assignment","status":"completed"}],"uncertain":[],
"artifacts":[],"evidence":[],"blockers":[],"next":"specific next action"}
Use this exact shape. List each native worker of THIS work turn once in workers,
including verifiers, using its short task_name, assignment and final status
(completed, partial, interrupted or uncertain). Use [] if none. Explain interrupted
or uncertain results and what needs checking in uncertain. Both completed and
unfinished contain objects with unique stable string id,
owner and summary. Copy completed entries unchanged. Keep every unfinished id until
moved to completed with its outcome (record discarded plans explicitly). Include all
unfinished work and its owner, including pending verification. All other lists contain
nonempty strings. Keep effective decisions in decisions, moving obsolete ones verbatim
to superseded. Retain previous superseded decisions and artifact paths. If a user
update removes a file, record its path in superseded instead. List durable
outputs and partial results as existing project-relative files in artifacts. Summarize
checks in evidence. Status is continue, paused, blocked or done. Only blocked has
blockers, which must explain what prevents progress. Only done has no unfinished tasks
and next set to the empty string. Done requires completed work, verification evidence
and empty uncertain. Never count partial files as verified."""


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


def _tasks(entries):
    require(isinstance(entries, list), "Expected a task list")
    result = {}
    for task in entries:
        require(isinstance(task, dict) and set(task) == {"id", "owner", "summary"}
                and all(_text(v) for v in task.values()), "Incomplete task record")
        name = task["id"]
        require(name.strip() == name and name not in result, "Invalid or duplicate task id")
        result[name] = task
    return result


def _workers(entries, uncertain, done):
    require(isinstance(entries, list), "Expected worker receipts")
    names = set()
    for worker in entries:
        require(isinstance(worker, dict) and set(worker) == {"name", "task", "status"}
                and _text(worker["name"]) and _text(worker["task"]), "Invalid worker receipt")
        name, status = worker["name"], worker["status"]
        require(name == name.strip() and "/" not in name and name not in names,
                "Invalid or duplicate worker name")
        names.add(name)
        require(status in ("completed", "partial", "interrupted", "uncertain"),
                "Invalid worker status")
        require(status not in ("interrupted", "uncertain") or uncertain,
                "Missing uncertainty from interrupted or unconfirmed work")
        require(not done or status == "completed", "Incomplete worker at completion")


def _unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "Ambiguous duplicate checkpoint field")
    return fields


def parse(answer, project, previous):
    """Check structure, continuity and file references. The verifier judges meaning."""
    require(isinstance(answer, str) and len(answer) <= 32000, "Expected compact progress")
    try:
        data = json.loads(answer, object_pairs_hook=_unique_fields)
    except ValueError as exc:
        raise RuntimeError("Expected a JSON checkpoint") from exc
    lists = ("decisions", "superseded", "artifacts", "evidence", "blockers", "uncertain")
    require(isinstance(data, dict) and set(data) == {
        "status", "completed", "unfinished", "workers", "next", *lists}
        and all(_strings(data[k]) for k in lists), "Invalid checkpoint fields")
    status = data["status"]
    require(status in ("continue", "paused", "blocked", "done"), "Invalid progress status")
    require(bool(data["blockers"]) == (status == "blocked"), "Inconsistent blockers")
    _workers(data["workers"], data["uncertain"], status == "done")
    done = _tasks(data["completed"])
    pending = _tasks(data["unfinished"])
    require(not done.keys() & pending.keys(), "Task both completed and unfinished")
    if status == "done":
        require(done and not pending and not data["uncertain"] and data["evidence"] and data["next"] == "",
                "Completion requires finished tasks and independent verification evidence")
    else:
        require(pending and _text(data["next"]), "Missing outstanding work or next action")

    current, retired = set(data["decisions"]), set(data["superseded"])
    require(not current & retired, "Conflicting decisions")
    if previous:
        require(all(done.get(t["id"]) == t for t in previous["completed"]),
                "Completed work changed or lost")
        require(all(t["id"] in done or t["id"] in pending for t in previous["unfinished"]),
                "Unfinished work lost")
        require(set(previous["decisions"]) <= current | retired
                and set(previous["superseded"]) <= retired, "Decision history lost")
        require(set(previous["artifacts"]) <= set(data["artifacts"]) | retired, "Artifact reference lost")
    root = Path(project).resolve()
    for name in data["artifacts"]:
        _artifact(root, name)
    return data
