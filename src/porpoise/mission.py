"""Open-ended supervision. Only a reconciled, idle boundary permits dispatch."""
from contextlib import suppress
import json
import os
import time
import uuid

from . import goals, progress, quota, summary
from .native import Native, CompactFailure, UserStopped
from .members import family, pages
from .server import final_answer, require


def start(journal, spec, args):
    require(0 <= args.quota_reserve <= 100 and 0 < args.context_threshold <= 100,
            "Expected reserve 0–100 and context threshold 1–100")
    drain = quota.drain_line(args.quota_reserve, args.drain_threshold)
    require(args.quota_reserve < drain <= 100,
            "Drain threshold must exceed the reserve and be at most 100% (default reserve + 10)")
    run = uuid.uuid4().hex
    state = dict(native_goal=True, started=time.time(), windows=0, five_windows=0, version=2, run=run,
                 project=str(journal.project),
                 contract=progress.contract(spec), model=args.model,
                 effort=args.reasoning_effort, reserve=args.quota_reserve, drain=drain,
                 threshold=args.context_threshold, allow_new=args.allow_new_thread,
                 status="ready", supervisor=None, head=None, workers={},
                 progress=None, artifacts={}, wake=None, retries=0)
    journal.start(state)
    journal.event(state, "created", reserve=state["reserve"], threshold=state["threshold"])
    return run


def idle(server, tid, parent=None, *, state=None):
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
            if state is not None and thread.get("path"):
                state.setdefault("history_paths", {})[tid] = thread["path"]
            return list(reversed(recent))
    raise RuntimeError("Unconfirmed idle thread: " + tid)


def reconcile(server, state):
    if not state["supervisor"]:
        return
    turns = idle(server, state["supervisor"], state=state)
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
        recent = idle(server, child, receipt["parent"], state=state)
        require(recent, "Missing worker history: " + child)
        if recent[-1]["id"] != receipt["turn"]:
            unexpected.add(child)
        else:
            require(recent[-1]["status"] == receipt.get("status", "completed"),
                    "Worker history changed: " + child)
    if unexpected and state["status"] != "cancelled":
        state.update(repair=False, status="repair", reason="Reconcile additional native work", context=None)
        collect(server, state, {"items": []})
    if state["artifacts"]:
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
        turns = idle(server, child, parent, state=state)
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
    turns = idle(server, state["supervisor"], state=state)
    native = state.get("native_goal") and state["status"] == "running"
    if (state["status"] == "running" and len(turns) == 2
            and turns[0]["id"] == state.get("active")
            and any(i["type"] == "userMessage" for i in turns[1]["items"])):
        # A user addition finished between the completion event and our read.
        collect(server, state, turns[0])
        state.pop("activation_parent", None)
        state.update(head=turns[0]["id"], active=None, status="ready")
        reconcile(server, state)
        return
    # Each native automatic turn is recorded before accepting its result.
    prior = state.get("activation_parent", state["head"]) if native else state["head"]
    require(turns and (turns[-2]["id"] if len(turns) > 1 else None) == prior,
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
    if native:
        goal = goals.read(server, state["supervisor"])
        if goal and goal["status"] == "complete":
            server.event("goal_achieved")
            server.event("checking_agents")
    collect(server, state, turn)
    state.update(head=turn["id"], active=None)
    if native:
        state.pop("activation_parent", None)
        goals.remember(state, turn)
        goals.evidence(state, server.project, turn["items"])
    if state.get("stopped") or (turn["status"] == "interrupted" and not state.get("escalated")
                                and not state.get("request_pending")):
        state.update(status="cancelled", wake=None)
        return
    if state.pop("request_pending", None):
        state.update(status="repair", reason="Review unresolved native request before continuing")
        return
    if native:
        if state.get("escalated"):
            state.update(status="ready", context=None)
        elif state.get("late") or state.get("forced") or turn["status"] != "completed":
            state.update(status="blocked" if state["repair"] else "repair",
                         reason="Reconcile incomplete or interrupted native work")
        else:
            goals.settle(goal, state, turn)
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
            idle(server, state["supervisor"], state=state)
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
            snapshot = fresh_limits(server, state)
            if snapshot is None:
                return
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


def fresh_limits(server, state):
    probing = False

    def wait(seconds):
        nonlocal probing
        probing = True
        while seconds > 0:
            if server.cancelled() or server.attention:
                return False
            server.drain_inbox()
            if server.attention:
                return False
            time.sleep(min(5, seconds))
            seconds -= 5
        return not server.cancelled() and not server.attention

    for delay in (15, 30, 60, None):
        try:
            snapshot = quota.read_limits(server, wait)
        except ValueError:
            if delay is None:
                raise
            server.event("quota_unavailable", retry_seconds=delay)
            time.sleep(delay)
        else:
            if snapshot is None:
                return None
            if probing:
                reconcile(server, state)
                if server.cancelled() or server.attention or state["status"] == "cancelled":
                    return None
            server.event("quota_read", **snapshot)
            return snapshot


def available(snapshot):
    return snapshot["five"]["remaining"] > 0 and snapshot["week"]["remaining"] > 5


def latch(state, snapshot):
    state["quota"] = snapshot
    wake = quota.recheck_at(snapshot, state["reserve"], state.get("drain"))
    if wake:
        state["wake"] = max(state["wake"] or 0, wake)


def dispatch(server, journal, state, snapshot, report):
    replace = state["status"] == "replace"
    prior = None if replace else state["supervisor"]
    repair = state["status"] == "repair"
    server.drain_threshold = state.get("drain")
    server.initial_task = not prior and not replace and not repair
    native = state.get("native_goal")
    line = quota.drain_line(state["reserve"], state.get("drain"))
    if native:
        server.goal_instructions = goals.instructions(state, snapshot, line)
    server.stage = "permissions"
    tid, model = server.open(prior, state["model"], state["effort"], readonly=repair)
    if server.attention:
        return
    server.stage = "repair" if repair else "work"
    if replace:
        require(tid != state["supervisor"], "Expected a new supervisor")
        past = state.setdefault("past_threads", {})
        past[state["supervisor"]] = state["head"]
        for child, receipt in state["workers"].items():
            past[child] = receipt["turn"]
            state.setdefault("past_workers", {})[child] = receipt.get("status")
        state["previous_workers"] = state.get("previous_workers", 0) + len(state["workers"])
        state.update(previous=state["supervisor"], head=None, context=None, workers={})
    if native:
        prompt = state["contract"]["prompt"] if not prior else None
        state.pop("completion_turn", None)
    else:
        # Continue already-open V2 threads under their original handoff protocol.
        prompt = progress.prompt(state["contract"], state["progress"], repair)
        prompt += (f"\nRemaining allowance now: five-hour {snapshot['five']['remaining']}%, "
                   f"weekly {snapshot['week']['remaining']}%. Stop new assignments at "
                   f"{line}% five-hour, PAUSE at {state['reserve']}% "
                   "five-hour or 5% weekly. Porpoise sends stage changes.")
        if state.get("changed"):
            prompt += "\nReconcile these changed paths before planning: " + json.dumps(state["changed"])
        if repair:
            prompt += f"\nRepair reason: {state['reason']}. Interrupted threads: {state.get('forced', [])}."
    if not repair:
        window = [snapshot["five"]["reset"], snapshot["week"]["reset"]]
        if state.get("window") and state["window"] != window:
            state["windows"] = state.get("windows", 0) + 1
            if not native:
                prompt += "\nNew quota window. Use only NEW workers. Reconcile partial work first."
        state.update(window=window, forced=[], batch=[])
    state.update(supervisor=tid, model=model, status="running", active=None, repair=repair,
                 pause=None, context=None, pid=server.proc.pid, escalated=False, late=False)
    journal.save(state)
    report("supervisor", tid, model, state["effort"])

    def record(turn):
        if native:
            state["activation_parent"] = state.get("active") or state["head"]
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
    snapshot = fresh_limits(server, state)
    if snapshot is None:
        return
    if not repair and state["status"] == "repair":
        # A user update arrived while the connection was down.
        return
    if state.get("rechecking"):
        state["quota"] = snapshot
        if quota.draining(snapshot, state["reserve"], state.get("drain")):
            state["wake"] = time.time() + 600
            return
        state.pop("rechecking")
        state["wake"] = None
        server.event("quota_restored", **snapshot)
    else:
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
            snapshot = fresh_limits(server, state)
            if snapshot is None:
                return
            latch(state, snapshot)

    receipt = state["head"] if state.get("native_goal") else state["progress"]
    handed_off = state["status"] == "ready" and bool(receipt)
    if handed_off:
        journal.save(state)
        fields = {}
        if not state.get("native_goal"):
            fields["unfinished"] = len(state["progress"]["unfinished"])
        server.event("checkpoint", turn=state["head"], context=state.get("context"), **fields)
    if state["wake"] and handed_off and (
            (state.get("context") or 0) > state["threshold"]
            and state.get("compact_head") != state["head"]):
        state.update(status="retry", retries=0)
    if state["status"] == "retry" and available(snapshot) and not server.cancelled():
        reconcile(server, state)
        if state["status"] != "retry":
            return
        if state["supervisor"] not in pages(server, "thread/loaded/list"):
            if state.get("native_goal"):
                server.goal_instructions = goals.instructions(
                    state, snapshot, quota.drain_line(state["reserve"], state.get("drain")))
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
    state.update(status="cancelled", wake=None, finished=time.time())
    journal.save(state)
    journal.event(state, "cancelled")


def remaining_text(snapshot):
    return f"Five-hour {snapshot['five']['remaining']}%, weekly {snapshot['week']['remaining']}% remaining."


def local_time(timestamp):
    return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(timestamp))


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
                    if getattr(error, "server_stopped", False):
                        saved.pop("pid", None)
                    journal.save(dict(saved, last_error=str(error)[:240]))
            if saved.get("status") == "closing":
                report("Task completion saved. Server cleanup is unconfirmed. See", journal.log_path(run))
            if (hasattr(error, "cleanup") or not isinstance(error, (TimeoutError, ConnectionError))
                    or attempt == 3):
                report("Failure during", getattr(error, "stage", "lifecycle"), str(error)[:240])
                unconfirmed = (saved.get("pid") or hasattr(error, "cleanup")
                               or saved.get("status") in ("running", "compacting", "closing", "stopping"))
                if getattr(error, "stage", None) == "permissions" and not unconfirmed:
                    report("No task dispatched. After correcting project access, resume this run:",
                           run, journal.log_path(run))
                else:
                    report("Stop unconfirmed." if unconfirmed else "Server stopped.",
                           "Check the log before resuming:", journal.log_path(run))
                raise
            report("Connection lost. Checking native history before continuing.")
            time.sleep(2 ** attempt)


def waiting(state):
    if not state["wake"] or state["status"] in ("running", "compacting"):
        return False
    return state.get("rechecking") or state["status"] != "repair" or not available(state["quota"])


def wait_for_reset(journal, state, cancelled, server=None):
    while not cancelled():
        remaining = state["wake"] - time.time()
        if remaining <= 0:
            state["wake"] = None
            state["rechecking"] = True
            journal.save(state)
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

    stopping = False
    announced_recheck = False

    def cancelled():
        nonlocal stopping
        if not stopping and journal.cancel_requested(run):
            stopping = True
            report("Stopping task...")
        return stopping

    def event(name, **fields):
        nonlocal announced_recheck
        journal.event(state, name, **fields)
        if name == "quota_read":
            summary.observe_window(state, fields["five"]["reset"], time.time())
        if name == "goal_updated" and fields["thread"] == state["supervisor"]:
            # Optional diagnostic evidence only. A reconnect may lack the turn id.
            if (fields["status"] == "complete" and fields.get("turn")
                    and fields["turn"] == state.get("active")):
                state["completion_turn"] = fields["turn"]
                journal.save(state)
            return
        if name == "goal_achieved":
            report("🎯 Goal achieved.")
        elif name == "checking_agents":
            report("🔎 Checking agent status...")
        elif name == "task_started":
            report("🐬 🫧 🫧 🫧")
            report("Porpoise started. Codex is working on your task.")
        elif name in ("drain", "pause"):
            snapshot = fields.get("snapshot")
            message = "Stopping new assignments." if name == "drain" else "Pause requested."
            report(message, remaining_text(snapshot) if snapshot else "")
        elif name == "checkpoint":
            report("💾 Supervisor and workers stopped. Progress saved.")
        elif name in ("compact_complete", "compact_reconciled"):
            report("Context compacted.")
        elif name == "quota_restored":
            announced_recheck = False
            report("🟢 Allowance restored.", remaining_text(fields))
        elif name == "work" and fields.get("resumed"):
            report("▶ Resuming work.")
        elif name == "quota_unavailable" and fields.get("retry_seconds") == 15:
            report("Allowance unavailable. Checking again in 15 seconds.")
        elif name == "network_wait":
            report("Connection unavailable. Checking every minute.")
        elif name == "network_restored":
            report("Connection restored. Checking native history before continuing.")
        if (name == "quota_read" and state["status"] == "running"
                and quota.draining(fields, state["reserve"], state.get("drain"))):
            latch(state, fields)
            journal.save(state)
        if name == "cleanup_unconfirmed":
            # Do not publish partially reconciled in-memory work during unwinding.
            saved = journal.snapshot(run)
            journal.save(dict(saved, pid=fields["pid"]))
        if name == "user_required":
            if state["status"] == "running":
                state["request_pending"] = True
                journal.save(state)
            report("User action required:", fields["request"],
                   "No permission granted. Keeping the last confirmed checkpoint.")
        if name == "workers_pending":
            state["late"] = True
            journal.save(state)
        if name == "supervisor_interrupt":
            state["escalated"] = True
            journal.save(state)

    def announce():
        nonlocal announced_recheck
        wake = state["wake"]
        journal.event(state, "waiting" if wake else state["status"], wake=wake)
        if wake:
            if state.get("rechecking") and announced_recheck:
                return
            announced_recheck = bool(state.get("rechecking"))
            report("⏳ Waiting. Next allowance check", local_time(wake), remaining_text(state["quota"]))
            if announced_recheck:
                report("Allowance still low. Further checks every ten minutes.")
        elif state["status"] == "done":
            report("All agents stopped.")
            report("🍺 Cheers! Your task is complete.")
        elif state["status"] == "cancelled":
            report("🛑 Task stopped by user.")
            report("Saved run", run, journal.log_path(run))
        else:
            report(state["status"], state.get("reason", ""))
        if state["status"] in ("done", "cancelled"):
            report(summary.terminal(state), raw=True)

    if state["status"] in ("stopping", "closing"):
        state.setdefault("finished", time.time())
        state.pop("last_error", None)
        state.update(status="cancelled" if state["status"] == "stopping" else "done", wake=None)
        journal.save(state)
        announce()
        return
    if waiting(state):
        wait_for_reset(journal, state, cancelled)
    if cancelled() and state["status"] not in ("running", "compacting"):
        cancel_run(journal, state)
        announce()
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
            state["finished"] = time.time()
        state.pop("pid", None)
        state.pop("last_error", None)
        journal.save(state)
        if server.attention and not terminal:
            report("Server stopped. Review permissions or required input before resuming:",
                   run, journal.log_path(run))
            return
        if terminal or state["status"] == "blocked" or (once and not immediate):
            announce()
            if state["status"] == "blocked":
                raise RuntimeError(state.get("reason") or str(state["progress"]["blockers"]))
            return
