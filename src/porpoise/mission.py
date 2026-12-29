"""Open-ended supervision. Only a reconciled, idle boundary permits dispatch."""
from contextlib import suppress
import json
import os
import re
import time
import uuid

from . import progress, quota
from .native import Native, CompactFailure, PauseViolation, UserStopped
from .server import final_answer, require


def start(journal, spec, args):
    require(0 <= args.quota_reserve < 100 and 0 < args.context_threshold <= 100,
            "Expected reserve 0–99 and context threshold 1–100")
    run = uuid.uuid4().hex
    state = dict(version=2, run=run, project=str(journal.project),
                 contract=progress.contract(spec), model=args.model,
                 effort=args.reasoning_effort, reserve=args.quota_reserve,
                 threshold=args.context_threshold, allow_new=args.allow_new_thread,
                 status="ready", supervisor=None, head=None, workers={},
                 progress=None, artifacts={}, wake=None, retries=0)
    journal.start(state)
    journal.event(state, "created", reserve=state["reserve"], threshold=state["threshold"])
    return run


def idle(server, tid, parent=None):
    for delay in (0, 1, 2, 4):
        if delay:
            time.sleep(delay)
        thread = server.call("thread/read", threadId=tid, includeTurns=False)["thread"]
        require(thread["id"] == tid and thread["parentThreadId"] == parent
                and thread["cwd"] == str(server.project), "Wrong thread or project: " + tid)
        recent = server.call("thread/turns/list", threadId=tid, sortDirection="desc",
                             limit=2, itemsView="full")["data"]
        if thread["status"]["type"] in ("idle", "notLoaded") and all(
                t["status"] in ("completed", "interrupted", "failed")
                and t.get("itemsView", "full") == "full" for t in recent):
            return list(reversed(recent))
    raise RuntimeError("Unconfirmed idle thread: " + tid)


def reconcile(server, state):
    if not state["supervisor"]:
        return
    turns = idle(server, state["supervisor"])
    if (turns[-1]["id"] if turns else None) != state["head"]:
        # A completed user addition belongs to the same native history. Have
        # that supervisor reconcile the new instruction before any handoff.
        require(turns and (turns[-2]["id"] if len(turns) > 1 else None) == state["head"]
                and any(i["type"] == "userMessage" for i in turns[-1]["items"]),
                "Supervisor changed without an attributable user turn")
        state.update(repair=False, forced=[])
        collect(server, state, turns[-1])
        state.update(head=turns[-1]["id"], context=None, status="repair",
                     reason="Incorporate the latest native user update")
        if turns[-1]["status"] == "interrupted":
            state["status"] = "cancelled"
    for child, receipt in state["workers"].items():
        recent = idle(server, child, receipt["parent"])
        require(recent and recent[-1]["id"] == receipt["turn"]
                and recent[-1]["status"] == receipt.get("status", "completed"),
                "Worker changed outside its assignment: " + child)
    if state["progress"]:
        changed = []
        for name, digest in state["artifacts"].items():
            try:
                actual = progress.digests({"artifacts": [name]}, server.project)[name]
            except (OSError, RuntimeError):
                actual = None
            if digest != actual:
                changed.append(name)
        if changed:
            state.update(changed=changed, context=None)
            if state["status"] in ("replace", "retry", "closing"):
                state["status"] = "ready"


def verifier(server, state, child):
    receipt = state["workers"][child]
    name = receipt["path"].split("/")[-1]
    if name != "verify" and not name.startswith("verify_"):
        return False
    turns = idle(server, child, receipt["parent"])
    if (len(turns) != 1 or turns[0]["id"] != receipt["turn"]
            or turns[0]["status"] != "completed"):
        return False
    items = turns[0]["items"]
    answer = final_answer(items)
    if (re.match(r"^PASS[.:!]?\s+\S", answer)
            and not any(i["type"] == "fileChange" for i in items)):
        state["verification"] = dict(child=child, evidence=answer[:512])
        return True
    return False


def collect(server, state, turn):
    """Join activity with actual native child turns, including warm corrections."""
    parent = state["supervisor"]
    events = []
    stopping = False
    for item in turn["items"]:
        if item["type"] == "userMessage":
            stopping |= any(p.get("text", "").startswith(("DRAIN now.", "PAUSE now.", "ESCALATE."))
                            for p in item.get("content", []))
        if item["type"] == "subAgentActivity":
            if stopping and item["kind"] == "started":
                state["violation"] = "New worker dispatched after stop signal"
            events.append(item)
    workers = state["workers"]
    paths = {i["agentThreadId"]: i["agentPath"] for i in events}
    loaded = server.call("thread/loaded/list")
    require(not loaded.get("nextCursor") and set(loaded["data"]) <= {parent, *paths, *workers},
            "Unaccounted native thread")
    for child in set(loaded["data"]) - {parent, *paths}:
        receipt = workers[child]
        turns = idle(server, child, receipt["parent"])
        require(turns and turns[-1]["id"] == receipt["turn"], "Unreported worker activity")
    if state.get("repair"):
        require(not paths, "Unexpected delegation during repair")
        return state.get("verified", False)

    forced = set(state.get("forced", []))
    active = set()
    fresh = set()
    for event in events:
        child, kind = event["agentThreadId"], event["kind"]
        if kind == "started":
            if child not in workers:
                fresh.add(child)
            active.add(child)
        elif kind in ("completed", "interrupted"):
            active.discard(child)
            if kind == "interrupted":
                forced.add(child)
    for child, path in paths.items():
        old = workers.get(child)
        require(child in fresh or (old and old["parent"] == parent and old["path"] == path
                and old.get("window") == state.get("window")), "Unattributed or cross-window worker")
        turns = idle(server, child, parent)
        require(turns, "Missing worker history")
        latest = turns[-1]
        # Native workers can report back to the parent verified by idle().
        for child_turn in turns:
            for item in child_turn["items"]:
                if item["type"] == "subAgentActivity":
                    require(item.get("kind") == "interacted"
                            and item.get("agentThreadId") == parent
                            and item.get("agentPath") == "/root", "Nested delegation")
        if latest["status"] != "completed":
            forced.add(child)
        else:
            require(child not in active or child in forced, "Unreconciled worker activity")
            final_answer(latest["items"])
        workers[child] = dict(turn=latest["id"], path=path, parent=parent,
                              window=state.get("window"), status=latest["status"])
    require(forced <= paths.keys(), "Unattributed interruption")
    state.update(batch=list(paths), forced=sorted(forced))
    # Verification must be independent, fresh and after every producer.
    last = events[-1]["agentThreadId"] if events else None
    last_start = max((n for n, e in enumerate(events) if e["kind"] == "started"), default=0)
    independent = last in fresh and all(e["agentThreadId"] == last for e in events[last_start:])
    state["verified"] = bool(independent and not forced and not state.get("stopped")
                             and verifier(server, state, last))
    return state["verified"]


def request_verification(result, head):
    result.update(status="continue", next="Only reverify the current files with a fresh "
                  "independent verifier. Do not redo previous work. Block on discrepancies.",
                  unfinished=[dict(id="recheck-" + head, owner="supervisor",
                                   summary="Recheck current artifacts against effective requirements")])


def accept(server, state, turn):
    """Validate the supervisor's claims against the separate worker receipts."""
    result = progress.parse(final_answer(turn["items"]), server.project, state["progress"])
    records = {w["name"]: w for w in result["workers"]}
    names = {c: state["workers"][c]["path"].split("/")[-1] for c in state["batch"]}
    require(set(records) == set(names.values()), "Worker list does not match native activity")
    for child in state["forced"]:
        name = names[child]
        require(records[name]["status"] in ("interrupted", "uncertain") and result["uncertain"]
                and result["unfinished"], "Interrupted work requires reconciliation")
    if result["status"] == "done" and not state["verified"]:
        require(not state.get("rechecking"), "Missing independent verification")
        request_verification(result, state["head"])
        state["rechecking"] = True
    require(result != state["progress"] or state.get("pause"), "No progress")
    hashes = progress.digests(result, server.project)
    state.pop("reason", None)
    state.pop("changed", None)
    # Keep the initial interpretation apart from later effective decisions.
    if result["decisions"] and "initial_decisions" not in state:
        state["initial_decisions"] = result["decisions"].copy()
    status = result["status"]
    state.update(progress=result, artifacts=hashes, retries=0,
                 status=status if status in ("done", "blocked") else "ready")


def recover(server, state):
    """Consume the recorded completion. Never resend an ambiguous request."""
    turns = idle(server, state["supervisor"])
    if (state["status"] == "running" and len(turns) == 2
            and turns[0]["id"] == state.get("active")
            and any(i["type"] == "userMessage" for i in turns[1]["items"])):
        # A user addition finished between the completion event and our read.
        collect(server, state, turns[0])
        state.update(head=turns[0]["id"], active=None, status="ready")
        reconcile(server, state)
        return
    require(turns and (turns[-2]["id"] if len(turns) > 1 else None) == state["head"],
            "Missing or ambiguous native completion")
    turn = turns[-1]
    if state["status"] == "compacting":
        require(turn["status"] == "completed" and
                [i["type"] for i in turn["items"]] == ["contextCompaction"],
                "Unknown compaction outcome")
        state.update(head=turn["id"], status="ready", context=None, retries=0,
                     note="Recovered native compaction without occupancy reading")
        return
    require(state.get("active") == turn["id"], "Unknown dispatch outcome")
    collect(server, state, turn)
    state.update(head=turn["id"], active=None)
    if state.get("stopped") or (turn["status"] == "interrupted" and not state.get("escalated")):
        state.update(status="cancelled", wake=None)
        return
    if state.get("violation"):
        state.update(status="blocked", reason=state["violation"])
        return
    try:
        require(turn["status"] == "completed", "Reconstruct the unsuccessful work turn")
        accept(server, state, turn)
    except (ValueError, RuntimeError, OSError) as error:
        state.update(status="blocked" if state["repair"] else "repair", reason=str(error)[:240])


def occupancy(usage):
    try:
        return quota.context_percent(usage)
    except ValueError:
        return None


def fallback(state, reason):
    state.update(note=reason, status="replace" if state["allow_new"] else "ready")


def compact(server, journal, state):
    while not server.cancelled():
        state.update(status="compacting", pid=server.proc.pid)
        journal.save(state)
        server.event("compact_start", attempt=state["retries"] + 1, context=state["context"])
        try:
            turn, usage = server.compact(state["supervisor"])
        except UserStopped:
            idle(server, state["supervisor"])
            state.update(status="cancelled", wake=None)
            return
        except CompactFailure as error:
            if error.turn_id:
                state["head"] = error.turn_id
            reconcile(server, state)
            server.event("compact_failed", retryable=error.retryable)
            if state["status"] != "compacting":
                return
            if not error.retryable or state["retries"] >= 3:
                fallback(state, str(error)[:240])
                return
            state.update(status="retry", retries=state["retries"] + 1)
            journal.save(state)
            time.sleep(5 * 2 ** (state["retries"] - 1))
            snapshot = fresh_limits(server)
            latch(state, snapshot)
            if not available(snapshot):
                return
        except (TimeoutError, ConnectionError, RuntimeError):
            server.event("compact_unknown")
            for delay in (0, 2, 5):
                if delay:
                    time.sleep(delay)
                try:
                    recover(server, state)
                    break
                except RuntimeError:
                    if delay == 5:
                        raise
            server.event("compact_reconciled", turn=state["head"])
            return
        else:
            state.update(head=turn, context=occupancy(usage), status="ready", retries=0)
            reconcile(server, state)
            server.event("compact_complete", turn=turn, context=state["context"])
            if state["context"] is None:
                state["note"] = "No post-compaction occupancy reading"
            elif state["context"] > state["threshold"]:
                fallback(state, "Context remains above threshold after native compaction")
            return


def fresh_limits(server):
    for delay in (15, 30, 60, None):
        try:
            snapshot = quota.read_limits(server)
            server.event("quota_read", **snapshot)
            return snapshot
        except ValueError:
            if delay is None:
                raise
            server.event("quota_unavailable", retry_seconds=delay)
            time.sleep(delay)


def available(snapshot):
    return snapshot["five"]["remaining"] > 0 and snapshot["week"]["remaining"] > 5


def latch(state, snapshot):
    state["quota"] = snapshot
    wake = quota.recheck_at(snapshot, state["reserve"])
    if wake:
        state["wake"] = max(state["wake"] or 0, wake)


def dispatch(server, journal, state, snapshot, report):
    replace = state["status"] == "replace"
    prior = None if replace else state["supervisor"]
    repair = state["status"] == "repair"
    tid, model = server.open(prior, state["model"], state["effort"], readonly=repair)
    if replace:
        require(tid != state["supervisor"], "Expected a new supervisor")
        state.update(previous=state["supervisor"], head=None, context=None)
    prompt = progress.prompt(state["contract"], state["progress"], repair)
    prompt += (f"\nRemaining allowance now: five-hour {snapshot['five']['remaining']}%, "
               f"weekly {snapshot['week']['remaining']}%. Stop new assignments at "
               f"{quota.drain_line(state['reserve'])}% five-hour, PAUSE at {state['reserve']}% "
               "five-hour or 5% weekly. Porpoise sends stage changes.")
    if state.get("changed"):
        prompt += "\nReconcile these changed paths before planning: " + json.dumps(state["changed"])
    if repair:
        names = [state["workers"][c]["path"].split("/")[-1] for c in state.get("batch", [])]
        interrupted = [state["workers"][c]["path"].split("/")[-1] for c in state.get("forced", [])]
        prompt += f"\nRepair reason: {state['reason']}. Workers: {names}. Interrupted: {interrupted}."
    else:
        window = [snapshot["five"]["reset"], snapshot["week"]["reset"]]
        if state.get("window") and state["window"] != window:
            prompt += "\nNew quota window. Use only NEW workers. Reconcile partial work first."
        state.update(window=window, forced=[], batch=[], verified=False)
    state.update(supervisor=tid, model=model, status="running", active=None, repair=repair,
                 pause=None, context=None, pid=server.proc.pid, escalated=False)
    journal.save(state)
    report("supervisor", tid, model, state["effort"])

    def record(turn):
        state["active"] = turn
        journal.save(state)
        server.event("repair" if repair else "work", turn=turn, replacement=replace,
                     resumed=prior is not None)

    try:
        turn, usage, pause = server.work(tid, model, state["effort"], prompt,
                                         snapshot, state["reserve"], record)
    except UserStopped:
        state["stopped"] = True
        if not state["active"]:
            state.update(status="cancelled", wake=None)
            return
    except PauseViolation as exc:
        if not state.get("escalated"):
            state["violation"] = str(exc)
    else:
        require(turn == state["active"], "Unexpected work turn")
        state.update(context=occupancy(usage), pause=pause)
    if server.stop_snapshot:
        latch(state, server.stop_snapshot)
    state["forced"] = sorted(set(state["forced"]).union(server.forced))
    journal.save(state)
    recover(server, state)
    for child in state.get("batch", []):
        receipt = state["workers"][child]
        server.event("worker_idle", child=child, turn=receipt["turn"], status=receipt["status"])
    server.event("supervisor_idle", turn=state["head"], context=state["context"])


def round_trip(server, journal, state, report):
    recovering = state["status"] in ("running", "compacting")
    if recovering:
        recover(server, state)
        server.event("reconciled", turn=state["head"], status=state["status"])
    if state["status"] in ("done", "blocked", "cancelled"):
        return
    reconcile(server, state)
    if state["status"] == "cancelled" or server.cancelled():
        state.update(status="cancelled", wake=None)
        return
    snapshot = fresh_limits(server)
    latch(state, snapshot)
    repair = state["status"] == "repair"
    if repair and state["wake"]:
        require(available(snapshot), "Insufficient allowance to repair paused checkpoint")
    if not recovering and (repair or (state["status"] != "retry" and not state["wake"])):
        dispatch(server, journal, state, snapshot, report)
        if state["status"] in ("done", "blocked", "cancelled"):
            state["wake"] = None
            return
        if state["pause"] == "unavailable":
            time.sleep(10)
        snapshot = fresh_limits(server)
        latch(state, snapshot)

    if state["status"] == "ready" and state["progress"]:
        journal.save(state)
        server.event("checkpoint", turn=state["head"], context=state.get("context"),
                     unfinished=len(state["progress"]["unfinished"]))
    if state["wake"] and state["status"] == "ready" and state["progress"] and (
            (state.get("context") or 0) > state["threshold"]
            and state.get("compact_head") != state["head"]):
        state.update(status="retry", retries=0)
    if state["status"] == "retry" and available(snapshot) and not server.cancelled():
        reconcile(server, state)
        if state["status"] != "retry":
            return
        if state["supervisor"] not in server.call("thread/loaded/list")["data"]:
            server.open(state["supervisor"], state["model"], state["effort"])
        compact(server, journal, state)
        if state["status"] in ("ready", "replace"):
            state["compact_head"] = state["head"]


def cancel_run(journal, state):
    require(state["status"] in ("ready", "retry", "replace", "blocked", "repair")
            and not state.get("pid") and not state.get("active"), "Not safely stopped")
    journal.save(dict(state, status="cancelled", wake=None))
    journal.event(state, "cancelled")


def advance(journal, run, report, once=False):
    for attempt in range(4):
        try:
            return _advance(journal, run, report, once)
        except (RuntimeError, ValueError, OSError) as error:
            with suppress(RuntimeError, ValueError, OSError):
                saved = journal.snapshot(run)
                journal.event(saved, "error", kind=type(error).__name__, status=saved["status"])
                if saved["status"] not in ("cancelled", "done", "blocked"):
                    journal.save(dict(saved, last_error=str(error)[:240]))
            if not isinstance(error, (TimeoutError, ConnectionError)) or attempt == 3:
                raise
            time.sleep(2 ** attempt)


def _advance(journal, run, report, once):
    while True:
        state = journal.load(run)
        require(state.get("version") == 2 and state["status"] not in ("cancelled", "done", "blocked"),
                state.get("reason", "Run is " + state["status"]))
        if state.get("pid"):
            try:
                os.killpg(state["pid"], 0)
            except ProcessLookupError:
                pass
            else:
                raise RuntimeError("Prior server group still exists")
        def cancelled():
            return journal.cancel_requested(run)

        if state["status"] == "stopping":
            state.pop("pid", None)
            journal.save(dict(state, status="cancelled", wake=None))
            journal.event(state, "cancelled")
            report("cancelled")
            return
        if state["wake"] and state["status"] not in ("running", "compacting", "repair"):
            remaining = max(0, state["wake"] - time.time())
            while remaining > 0 and not cancelled():
                interval = min(5, remaining)
                time.sleep(interval)
                remaining -= interval
            state["wake"] = None
            if not cancelled():
                journal.event(state, "recheck")
        if cancelled() and state["status"] not in ("running", "compacting", "closing"):
            state.pop("pid", None)
            cancel_run(journal, state)
            report("cancelled")
            return

        def event(name, **fields):
            journal.event(state, name, **fields)
            if (name == "quota_read" and state["status"] == "running"
                    and quota.draining(fields, state["reserve"])):
                latch(state, fields)
                journal.save(state)
            if name in ("worker_interrupt", "worker_interrupted", "supervisor_interrupt"):
                if name == "supervisor_interrupt":
                    state["escalated"] = True
                elif fields["child"] not in state["forced"]:
                    state["forced"].append(fields["child"])
                journal.save(state)

        with Native(journal.project, journal.fd) as server:
            server.cancelled = cancelled
            server.event = event
            if state["status"] == "closing":
                reconcile(server, state)
                if state["status"] == "closing":
                    state["status"] = "done"
            else:
                round_trip(server, journal, state, report)
            state["pid"] = server.proc.pid
            if cancelled() and state["status"] != "done":
                state.update(status="cancelled", wake=None)
            terminal = state["status"] if state["status"] in ("done", "cancelled") else None
            if terminal or state["status"] == "blocked":
                state["wake"] = None
            if terminal:
                state["status"] = "closing" if terminal == "done" else "stopping"
            journal.save(state)
        if terminal:
            state["status"] = terminal
        state.pop("pid", None)
        state.pop("last_error", None)
        journal.save(state)
        # Repair in a new read-only server on the same thread, before sleep.
        if state["wake"] and state["status"] == "repair":
            journal.event(state, "repair_needed")
            continue
        journal.event(state, "waiting" if state["wake"] else state["status"], wake=state["wake"])
        report(state["status"], state.get("reason", ""),
               "waiting until " + str(state["wake"]) if state["wake"] else "")
        if state["status"] == "blocked":
            raise RuntimeError(state.get("reason") or str(state["progress"]["blockers"]))
        if once or terminal:
            return
