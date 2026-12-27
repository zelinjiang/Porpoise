"""One local run, one bounded native delegation per step."""
import hashlib
import json
from pathlib import Path
import re
import time
import uuid

from . import quota
from .server import Server, final_answer, require


def validate(spec):
    require(len(json.dumps(spec)) <= 32000 and set(spec) == {
        "project", "goal", "constraints", "decisions", "skill", "timeout_seconds",
        "context_threshold", "steps"}, "Expected a compact task specification")
    require(isinstance(spec["goal"], str) and spec["goal"].strip(), "Missing goal")
    for key in ("constraints", "decisions"):
        require(isinstance(spec[key], list) and all(isinstance(v, str) for v in spec[key]), key)
    for key in ("timeout_seconds", "context_threshold"):
        require(type(spec[key]) is int and spec[key] >= (1 if key == "timeout_seconds" else 0), key)
    if spec["skill"] is not None:
        skill = spec["skill"]
        require(set(skill) == {"name", "path"} and Path(skill["path"]).is_absolute()
                and Path(skill["path"]).is_file(), "Expected an absolute skill file")
    steps = spec["steps"]
    require(isinstance(steps, list) and len(steps) >= 2 and steps[-1].get("verify"),
            "End with an independent verification step")
    ids, paths = set(), set()
    for step in steps:
        name = step["id"]
        require(re.fullmatch("[a-z][a-z0-9_]{0,31}", name) and name not in ids, "Invalid step id")
        ids.add(name)
        require(set(step) <= {"id", "task", "verify", "write", "expect", "file", "check_path"}
                and isinstance(step["task"], str) and step["task"].strip()
                and isinstance(step["expect"], str) and 0 < len(step["expect"]) <= 512,
                "Expected a task and a bounded exact answer")
        require(all(type(step.get(k, False)) is bool for k in ("write", "verify")),
                "Invalid permissions")
        if step.get("write"):
            file = step["file"]
            path = file["path"]
            require(not step.get("verify") and re.fullmatch(r"[A-Za-z0-9][\w.-]*", path)
                    and path not in paths and isinstance(file["content"], str),
                    "Write steps require a distinct new project-root file")
            paths.add(path)
        else:
            require("file" not in step, "File creation requires write permission")
        if "check_path" in step:
            require(step.get("verify") and step["check_path"] in paths,
                    "Verification must reference a prior output")


def check_files(state):
    project = Path(state["project"])
    for step in state["steps"]:
        if step.get("write"):
            target = project / step["file"]["path"]
            require(not target.is_symlink(), "Unexpected symlink")
            if step["id"] in state["completed"]:
                expected = step["file"]["content"].encode()
                require(target.is_file() and target.stat().st_size == len(expected)
                        and target.read_bytes() == expected, "Artifact mismatch")
            else:
                require(not target.exists(), "Output already exists")


def inputs_for(state, step):
    context = {k: state[k] for k in ("run", "goal", "constraints", "decisions")}
    context["completed"] = {k: v["result"] for k, v in state["completed"].items()}
    context["pending"] = [s["id"] for s in state["steps"] if s["id"] not in context["completed"]]
    context["task"] = step["task"]
    if step.get("check_path"):
        context["required_command_target"] = step["check_path"]
    role = "independent verifier" if step.get("verify") else "worker"
    name = step["id"]
    prompt = f"""Porpoise {state['run']} / {name}. Execute only this step.
Spawn exactly one NEW native subagent named {name} as {role}. Give it the task,
relevant decisions, constraints and necessary prior results. Require it to return
only the requested short answer. No further delegation, background jobs or external
services. Wait for completion. Use no other supervisor tools. Do not redo prior work.
The controller handles quotas, stopping, scheduling and checkpoints. Do not wait for
quota or launch more steps. Reply only with raw JSON containing run, step (the
string "{name}"), decisions (copy the exact list) and result (the child's exact
answer as a string). Input follows:
""" + json.dumps(context)
    inputs = [dict(type="text", text=prompt)]
    if state["skill"]:
        inputs.append(dict(type="skill", **state["skill"]))
    return inputs


def activity(items, name):
    events = [e for e in items if e["type"] == "subAgentActivity"]
    require([e["kind"] for e in events] == ["started", "completed"],
            "Expected one worker start and one completion")
    child = events[0]["agentThreadId"]
    require(child and all(e["agentThreadId"] == child and e["agentPath"] == "/root/" + name
                          for e in events), "Unexpected child identity")
    for e in items:
        if e["type"] == "collabAgentToolCall":
            require(e["tool"] == "wait" and e["status"] == "completed", "Unexpected dispatch")
        else:
            require(e["type"] in ("agentMessage", "subAgentActivity", "userMessage", "reasoning"),
                    "Unexpected supervisor tool: " + e["type"])
    return child


def verify(server, state, step, items):
    child = activity(items, step["id"])
    require(all(e["child"] != child for e in state["completed"].values()), "Reused worker")
    result, child_turn = server.child_result(state["active"]["supervisor"], child,
                                             step.get("check_path"))
    require(result == step["expect"], "Worker answer failed acceptance")
    answer = json.loads(final_answer(items))
    require(answer == dict(run=state["run"], step=step["id"], decisions=state["decisions"],
                           result=result), "Supervisor receipt mismatch")
    return child, child_turn, result


def next_step(state):
    require(state["version"] == 1 and state["status"] in ("ready", "waiting")
            and "active" not in state, "Run complete or uncertain. No automatic dispatch")
    ids = [s["id"] for s in state["steps"]]
    done = state["completed"]
    require(len(done) < len(ids) and list(done) == ids[:len(done)], "Invalid progress")
    for step in state["steps"][:len(done)]:
        e = done[step["id"]]
        require(e["result"] == step["expect"] and e["clean_exit"] and e["child"]
                and e["turn"] and e["supervisor"], "Incomplete dispatch evidence")
    check_files(state)
    return state["steps"][len(done)]


def dispatch(journal, state, step, server, recovered, report):
    last = list(state["completed"].values())[-1] if state["completed"] else None
    previous = last["supervisor"] if last else None
    if previous:
        server.check_latest(previous, last["turn"])
        server.check_latest(last["child"], last["child_turn"])
    replace = bool(previous and recovered and quota.should_replace(
        last["usage"], state["context_threshold"]))
    tid = server.open_thread(None if replace else previous, step.get("write", False))
    require(not replace or tid != previous, "Expected a new supervisor")
    snapshot = server.limits()
    wake = quota.wake_at(snapshot)
    state["quota"] = snapshot
    if wake:
        return None, wake
    require(time.time() < state["deadline"], "Run deadline reached")
    check_files(state)
    state.update(status="running", active=dict(step=step["id"], supervisor=tid,
                                             pid=server.proc.pid))
    journal.save(state)
    report(step["id"], tid, "new" if replace or not previous else "resumed")
    turn, items, usage, pause = server.execute(tid, inputs_for(state, step), snapshot,
                                              state["deadline"])
    child, child_turn, result = verify(server, state, step, items)
    quota.should_replace(usage, state["context_threshold"])
    evidence = dict(supervisor=tid, turn=turn, child=child, child_turn=child_turn,
                    result=result, usage=usage,
                    pid=server.proc.pid, replaced=replace, finished=int(time.time()))
    if step.get("write"):
        evidence["artifact"] = step["file"]["path"]
        evidence["sha256"] = hashlib.sha256(step["file"]["content"].encode()).hexdigest()
    return evidence, pause


def advance(journal, run, report, once=False):
    while True:
        state = journal.load(run)
        step = next_step(state)
        if state["status"] == "waiting":
            require(state["wake"] < state["deadline"], "Reset beyond deadline")
            time.sleep(max(0, state["wake"] - time.time()))
        require(time.time() < state["deadline"], "Run deadline reached")
        recovered = state["status"] == "waiting"
        evidence = None
        with Server(journal.project, journal.fd) as server:
            state["quota"] = server.limits()
            wake = quota.wake_at(state["quota"])
            if not wake:
                evidence, wake = dispatch(journal, state, step, server, recovered, report)
                if evidence:
                    state["quota"] = server.limits()
                    wake = max(quota.wake_at(state["quota"]) or 0, wake or 0) or None
        if evidence:
            del state["active"]
            evidence["clean_exit"] = True
            state["completed"][step["id"]] = evidence
            check_files(state)
            report("accepted", step["id"], evidence["child"])
        if len(state["completed"]) == len(state["steps"]):
            state.update(status="done", wake=None)
        else:
            if evidence and step["id"] == state["simulate_after"] and not wake:
                wake = int(time.time())
                report("simulated reset boundary")
            state.update(status="waiting" if wake else "ready", wake=wake)
        journal.save(state)
        report(state["status"], state["wake"] or "")
        if once or state["status"] == "done":
            return


def start_run(journal, spec, simulate_after):
    require(not simulate_after or simulate_after in [s["id"] for s in spec["steps"][:-1]],
            "Invalid reset step")
    state = dict(spec, project=str(journal.project), run=uuid.uuid4().hex,
                 version=1, completed={}, status="ready", wake=None,
                 simulate_after=simulate_after,
                 deadline=int(time.time()) + spec["timeout_seconds"])
    next_step(state)
    journal.start(state)
    return state["run"]


def cancel_run(journal, state):
    require(state["status"] in ("ready", "waiting") and "active" not in state,
            "Only a safely stopped run can be cancelled")
    journal.save(dict(state, status="cancelled", wake=None))
