"""Open-ended supervision. Only a reconciled, idle boundary permits dispatch."""
from contextlib import suppress
import json
import os
import time
import uuid

from . import progress, quota
from .native import Native, CompactFailure, UserStopped
from .members import family, pages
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
                and (parent is not None or thread["cwd"] == str(server.project)), "Wrong thread or project: " + tid)
        recent = server.call("thread/turns/list", threadId=tid, sortDirection="desc",
                             limit=2 if parent is None else 1,
                             itemsView="full" if parent is None else "notLoaded")["data"]
        if thread["status"]["type"] in ("idle", "notLoaded") and all(
                t["status"] in ("completed", "interrupted", "failed")
                and (parent is not None or t.get("itemsView", "full") == "full") for t in recent):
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
    members = family(server, state["supervisor"], state["workers"])
    # A settled extra turn is recoverable. Never trust an earlier handoff for it.
    unexpected = members.keys() - state["workers"].keys()
    for child, receipt in state["workers"].items():
        recent = idle(server, child, receipt["parent"])
        require(recent, "Missing worker history: " + child)
        if recent[-1]["id"] != receipt["turn"]:
            unexpected.add(child)
        else:
            require(recent[-1]["status"] == receipt.get("status", "completed"),
                    "Worker history changed: " + child)
    if unexpected and state["status"] != "cancelled":
        state.update(repair=False, status="repair", reason="Reconcile additional native work", context=None)
        collect(server, state, {"items": []})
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


def collect(server, state, turn):
    """Persist native identities and terminal turns, independent of business reports."""
    root = state["supervisor"]
    workers = state["workers"]
    started = {i["agentThreadId"] for i in turn["items"]
               if i["type"] == "subAgentActivity" and i["kind"] == "started"}
    members = family(server, root, started.union(workers))
    batch = []
    forced = set(state.get("forced", []))
    for child, row in members.items():
        parent = row["parentThreadId"]
        turns = idle(server, child, parent)
        require(turns, "Missing worker history: " + child)
        latest = turns[-1]
        old = workers.get(child)
        if old and latest["id"] == old["turn"]:
            require(old["parent"] == parent and latest["status"] == old.get("status", "completed"),
                    "Worker history changed: " + child)
            continue
        require(not state.get("repair"), "Unexpected delegation during repair")
        if old and old.get("window") != state.get("window"):
            state["late"] = True
        if latest["status"] != "completed":
            forced.add(child)
        if (turn.get("completedAt") is not None and latest.get("completedAt") is not None
                and latest["completedAt"] > turn["completedAt"]):
            state["late"] = True
        workers[child] = dict(turn=latest["id"], parent=parent,
                              window=state.get("window"), status=latest["status"])
        batch.append(child)
    require(forced <= workers.keys(), "Unattributed interruption")
    state.update(batch=batch, forced=sorted(forced))


def accept(server, state, turn):
    """The supervisor decides completion. The controller confirms recoverability."""
    result = progress.parse(final_answer(turn["items"]), server.project)
    if state.get("forced"):
        require(result["status"] != "done" and (result["uncertain"] or result["unfinished"]),
                "Interrupted work requires reconciliation")
    hashes = progress.digests(result, server.project)
    state.pop("reason", None)
    state.pop("changed", None)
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
    if state.get("stopped") or (turn["status"] == "interrupted" and not state.get("escalated")
                                and not state.get("request_pending")):
        state.update(status="cancelled", wake=None)
        return
    if state.pop("request_pending", None):
        state.update(status="repair", reason="Review unresolved native request before continuing")
        return
    try:
        require(not state.get("late"), "Reconcile worker results after the supervisor handoff")
        require(turn["status"] == "completed", "Reconstruct the unsuccessful work turn")
        accept(server, state, turn)
    except (ValueError, RuntimeError, OSError) as error:
        state.update(status="blocked" if state["repair"] else "repair", reason=str(error)[:240])
        server.event("handoff_unconfirmed", turn=turn["id"], reason=state["reason"])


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
    if server.attention:
        return
    if replace:
        require(tid != state["supervisor"], "Expected a new supervisor")
        state.update(previous=state["supervisor"], head=None, context=None, workers={})
    prompt = progress.prompt(state["contract"], state["progress"], repair)
    prompt += (f"\nRemaining allowance now: five-hour {snapshot['five']['remaining']}%, "
               f"weekly {snapshot['week']['remaining']}%. Stop new assignments at "
               f"{quota.drain_line(state['reserve'])}% five-hour, PAUSE at {state['reserve']}% "
               "five-hour or 5% weekly. Porpoise sends stage changes.")
    if state.get("changed"):
        prompt += "\nReconcile these changed paths before planning: " + json.dumps(state["changed"])
    if repair:
        prompt += f"\nRepair reason: {state['reason']}. Interrupted threads: {state.get('forced', [])}."
    else:
        window = [snapshot["five"]["reset"], snapshot["week"]["reset"]]
        if state.get("window") and state["window"] != window:
            prompt += "\nNew quota window. Use only NEW workers. Reconcile partial work first."
        state.update(window=window, forced=[], batch=[])
    state.update(supervisor=tid, model=model, status="running", active=None, repair=repair,
                 pause=None, context=None, pid=server.proc.pid, escalated=False, late=False)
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
    else:
        require(turn == state["active"], "Unexpected work turn")
        state.update(context=occupancy(usage), pause=pause)
    state["late"] = server.late is True
    if server.stop_snapshot:
        latch(state, server.stop_snapshot)
    journal.save(state)
    server.stage = "collect"
    recover(server, state)
    if state["status"] not in ("done", "cancelled"):
        journal.save(state)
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
    repair = state["status"] == "repair"
    if repair and server.session and not server.session[3]:
        # Reconciliation can discover a user update on a warm work server.
        return
    server.stage = "quota"
    snapshot = fresh_limits(server)
    latch(state, snapshot)
    if server.attention or (repair and not available(snapshot)):
        return
    if not recovering and (repair or (state["status"] != "retry" and not state["wake"])):
        server.stage = "repair" if repair else "work"
        dispatch(server, journal, state, snapshot, report)
        if server.attention:
            return
        if state["status"] in ("done", "blocked", "cancelled"):
            state["wake"] = None
            return
        if state.get("wake") and any(w["remaining"] == 0 for w in state["quota"].values()):
            # A confirmed exhausted window already supplies the next safe read.
            snapshot = state["quota"]
        else:
            if state["pause"] == "unavailable":
                time.sleep(10)
            server.stage = "quota"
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
        if state["supervisor"] not in pages(server, "thread/loaded/list"):
            server.open(state["supervisor"], state["model"], state["effort"])
        if server.attention:
            return
        server.stage = "compact"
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
            saved = {}
            with suppress(RuntimeError, ValueError, OSError):
                saved = journal.snapshot(run)
                journal.event(saved, "error", kind=type(error).__name__, status=saved["status"],
                              stage=getattr(error, "stage", "lifecycle"), detail=str(error)[:240],
                              turn=saved.get("active"), pid=saved.get("pid"))
                if hasattr(error, "cleanup"):
                    journal.event(saved, "cleanup_error", detail=str(error.cleanup)[:240],
                                  pid=saved.get("pid"))
                if saved["status"] not in ("cancelled", "done", "blocked"):
                    journal.save(dict(saved, last_error=str(error)[:240]))
            if saved.get("status") == "closing":
                report("Task completion saved. Server cleanup is unconfirmed. See", journal.log_path(run))
            if (hasattr(error, "cleanup") or not isinstance(error, (TimeoutError, ConnectionError))
                    or attempt == 3):
                raise
            time.sleep(2 ** attempt)


def waiting(state):
    return (state["wake"] and state["status"] not in ("running", "compacting")
            and not (state["status"] == "repair" and available(state["quota"])))


def wait_for_reset(journal, state, cancelled, server=None):
    while not cancelled():
        remaining = state["wake"] - time.time()
        if remaining <= 0:
            state["wake"] = None
            journal.event(state, "recheck")
            return
        if server:
            server.drain_inbox()
            if server.attention:
                return
        time.sleep(min(5, remaining))


def _advance(journal, run, report, once):
    state = journal.load(run)
    require(state.get("version") == 2 and state["status"] not in ("cancelled", "done", "blocked"),
            state.get("reason", "Run is " + state["status"]))
    if state.get("pid"):
        try:
            os.killpg(state["pid"], 0)
        except ProcessLookupError:
            state.pop("pid")
        else:
            raise RuntimeError("Prior server group still exists")

    def cancelled():
        return journal.cancel_requested(run)

    def event(name, **fields):
        journal.event(state, name, **fields)
        if (name == "quota_read" and state["status"] == "running"
                and quota.draining(fields, state["reserve"])):
            latch(state, fields)
            journal.save(state)
        if name == "cleanup_unconfirmed":
            # Do not publish partially reconciled in-memory work during unwinding.
            saved = journal.snapshot(run)
            journal.save(dict(saved, pid=fields["pid"]))
        if name == "user_required" and state["status"] == "running":
            state["request_pending"] = True
            journal.save(state)
        if name == "workers_pending":
            state["late"] = True
            journal.save(state)
        if name == "supervisor_interrupt":
            state["escalated"] = True
            journal.save(state)

    def announce():
        wake = state["wake"]
        journal.event(state, "waiting" if wake else state["status"], wake=wake)
        report(state["status"], state.get("reason", ""),
               "waiting until " + str(wake) if wake else "")

    if state["status"] in ("stopping", "closing"):
        state.pop("last_error", None)
        state.update(status="cancelled" if state["status"] == "stopping" else "done", wake=None)
        journal.save(state)
        announce()
        return
    if waiting(state):
        wait_for_reset(journal, state, cancelled)
    if cancelled() and state["status"] not in ("running", "compacting"):
        cancel_run(journal, state)
        report("cancelled")
        return

    while True:
        instance = Native(journal.project, journal.fd)
        instance.report = report
        instance.event = event
        with instance as server:
            server.cancelled = cancelled
            server.event = event
            state["pid"] = server.proc.pid
            journal.save(state)
            while True:
                server.stage = "reconcile"
                readonly = state["status"] == "repair"
                if cancelled() and state["status"] not in ("running", "compacting"):
                    state["status"] = "cancelled"
                else:
                    round_trip(server, journal, state, report)
                if cancelled() and state["status"] != "done":
                    state.update(status="cancelled", wake=None)
                terminal = state["status"] if state["status"] in ("done", "cancelled") else None
                if terminal or state["status"] == "blocked":
                    state["wake"] = None
                if terminal:
                    state["status"] = "closing" if terminal == "done" else "stopping"
                server.stage = "checkpoint"
                journal.save(state)
                immediate = state["status"] == "repair" and state["wake"] and not waiting(state)
                if terminal or state["status"] == "blocked" or server.attention or (once and not immediate):
                    break
                if immediate:
                    event("repair_needed")
                else:
                    announce()
                if waiting(state):
                    server.stage = "wait"
                    wait_for_reset(journal, state, cancelled, server)
                    if server.attention:
                        break
                # Never switch a loaded work session in place to/from read-only repair.
                if readonly != (state["status"] == "repair"):
                    break
            server.stage = "shutdown"
        if terminal:
            state["status"] = terminal
        state.pop("pid", None)
        state.pop("last_error", None)
        journal.save(state)
        if server.attention:
            report("Review the native request and resume this run:", run)
            return
        if terminal or state["status"] == "blocked" or (once and not immediate):
            announce()
            if state["status"] == "blocked":
                raise RuntimeError(state.get("reason") or str(state["progress"]["blockers"]))
            return
