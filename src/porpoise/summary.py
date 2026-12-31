"""Terminal accounting from settled native threads, read once after shutdown."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import json
import os
import shutil
import sys
import time


@dataclass
class Usage:
    calls: int = 0
    inputs: int = 0
    cached: int = 0
    outputs: int = 0

    def add(self, other):
        self.calls += other.calls
        self.inputs += other.inputs
        self.cached += other.cached
        self.outputs += other.outputs


def tokens(record, calls=1):
    values = [record[key] for key in ("input_tokens", "cached_input_tokens", "output_tokens")]
    if any(type(n) is not int or n < 0 for n in values) or values[1] > values[0]:
        raise ValueError("Invalid native usage")
    return Usage(calls, *values)


def observe_window(state, reset, now):
    # Forecasts can drift by seconds before the first call in a new window.
    if "five_windows" in state:
        if now >= state.get("five_reset", 0):
            state["five_windows"] += 1
        state["five_reset"] = reset


def read_thread(path, tid, last_turn, seen, intervals):
    usage = Usage()
    active = {}
    ended = None
    complete = True
    with open(path, "rb") as stream:
        for line in stream:
            if not any(marker in line for marker in
                       (b'"token_usage_record"', b'"task_started"', b'"task_complete"', b'"turn_aborted"')):
                continue
            row = json.loads(line)
            item = row["payload"]
            if row["type"] == "token_usage_record" and item["thread_id"] == tid:
                key = item["response_id"]
                delta = tokens(item["usage"])
                if not key:
                    complete = False
                elif key in seen:
                    if seen[key] != (tid, delta):
                        complete = False
                else:
                    seen[key] = tid, delta
                    usage.add(delta)
                    # Cumulative totals are coverage checks, never additional calls.
                    if tokens(item["thread_token_usage"], usage.calls) != usage:
                        complete = False
            elif row["type"] == "event_msg" and item["type"] in (
                    "task_started", "task_complete", "turn_aborted"):
                stamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
                turn = item["turn_id"]
                if item["type"] == "task_started":
                    active[turn] = stamp
                else:
                    ended = turn
                    intervals.append((active.pop(turn), stamp))
                    if turn == last_turn:
                        break
    if active or not ended or ended != last_turn:
        raise ValueError("Incomplete native turn history")
    return usage if complete and usage.calls else None


def measure(state):
    """Merge overlapping native turns so simultaneous workers count only once."""
    main, subs = Usage(), Usage()
    seen, intervals = {}, []
    complete = True
    threads = state.get("past_threads", {})
    if (state.get("previous") and state["previous"] not in threads
            or state.get("previous_workers", 0) != len(state.get("past_workers", {}))):
        return None, None
    current = {tid: row["turn"] for tid, row in state["workers"].items()}
    if state.get("supervisor"):
        current[state["supervisor"]] = state["head"]
    for tid, turn in {**threads, **current}.items():
        try:
            usage = read_thread(state["history_paths"][tid], tid, turn, seen, intervals)
        except (OSError, KeyError, ValueError, TypeError):
            return None, None
        if usage is None:
            complete = False
        else:
            worker = tid in state["workers"] or tid in state.get("past_workers", {})
            (subs if worker else main).add(usage)
    cursor = state["started"]
    work = 0
    for start, end in sorted(intervals):
        work += max(0, min(end, state["finished"]) - max(start, cursor))
        cursor = max(cursor, end)
    return work, (main, subs) if complete else None


def elapsed(seconds):
    long_run = seconds > 86400
    if seconds >= 3600:
        seconds = round(seconds / 60) * 60
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if long_run:
        days, hours = divmod(hours, 24)
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {seconds}s" if minutes else f"{seconds}s"


def render(state, columns, color):
    width = min(76, columns - 4)
    boxed = width >= 65
    scale = min(48, width - 25)
    rows = []
    title = "Porpoise · Run summary"
    plain_lines = [title]

    def ink(text, code):
        return f"\033[{code}m{text}\033[0m" if color and text else text

    def row(label, value, styled=None, *, graph=None):
        if graph is None or label:
            plain_lines.append((f"{label}: " if label else "") + value)
        if graph is not None:
            value += graph
        rows.append((label, value, styled or value))

    def divider():
        rows.append(None)

    done = state["status"] == "done"
    status = "Task complete" if done else "Task stopped by user"
    row("Status", status, ink(status, "32" if done else "33"))
    divider()
    work, measured = measure(state) if "started" in state else (None, None)
    if "started" in state:
        start, end = map(time.localtime, (state["started"], state["finished"]))
        first = "%Y-%m-%d %H:%M" + (" %Z" if start.tm_zone != end.tm_zone else "")
        last = ("%Y-" if start.tm_year != end.tm_year else "") + "%m-%d %H:%M %Z"
        row("Task duration", time.strftime(first, start) + " → " + time.strftime(last, end))
        duration = state["finished"] - state["started"]
        row("", elapsed(duration))
        if work is not None and duration > 0:
            fraction = work / duration
            left, right = f"{fraction:.1%}", f"{1 - fraction:.1%}"
            size = min(30, scale - len(left + right) - 5) if boxed and color else 0
            count = round(size * fraction)
            bar = ink("█" * count, "32") + ink("█" * (size - count), "90")
            row("Work / Wait", f"{left} / {right}",
                ink(left, "32") + " / " + ink(right, "90") + "  " + bar, graph="  " + "█" * size)
        else:
            row("Work / Wait", "Unavailable")
    n = state.get("five_windows")
    row("Five-hour windows", "Unavailable" if n is None else
        f"{n} window{'s' if n != 1 else ''} ({max(0, n-1)} reset{'s' if n != 2 else ''})")
    workers = dict(state.get("past_workers", {}))
    workers.update({tid: receipt.get("status") for tid, receipt in state["workers"].items()})
    counts = Counter(workers.values())
    count = len(state["workers"]) + state.get("previous_workers", 0)
    extra = count - counts["completed"] - counts["interrupted"] - counts["failed"]
    row("Subagents dispatched", f"{count} (Completed: {counts['completed']}; Interrupted: {counts['interrupted']})")
    if counts["failed"] or extra:
        row("", f"Failed: {counts['failed']}; Unknown: {extra}")
    divider()
    if measured is None:
        row("Model calls", "Unavailable")
        row("Token usage", "Unavailable")
    else:
        main, subs = measured
        total = Usage()
        total.add(main)
        total.add(subs)

        def hit(u):
            return f"  ·  {u.cached / u.inputs:.2%} cache hit" if u.inputs else ""

        row("Model calls", f"{total.calls:,} (Main: {main.calls:,}; Subagents: {subs.calls:,})")
        row("Total input tokens", f"{total.inputs:,}" + hit(total))
        row("Cached input tokens", f"{total.cached:,}")
        peak = max(main.inputs, subs.inputs)
        for label, u in (("Main Agent", main), ("Subagents", subs)):
            share = f"  ({u.inputs / total.inputs:.2%})" if total.inputs else ""
            row(label, f"{u.inputs:,}" + share + hit(u))
            if color and boxed and u.inputs:
                length = round(scale * u.inputs / peak)
                full, part = divmod(round(8 * length * u.cached / u.inputs), 8)
                bar = ink("█" * full, "95")
                if part:
                    bar += ink(" ▏▎▍▌▋▊▉"[part], "95;101")
                bar += ink("█" * (length - full - bool(part)), "91")
                row("", "", bar, graph="█" * length)
        if color and boxed and peak:
            row("", "", ink("■", "95") + " Cached   " + ink("■", "91") + " Uncached",
                graph="■ Cached   ■ Uncached")
        row("Total output tokens", f"{total.outputs:,}")

    if not boxed or 25 + max(len(r[1]) for r in rows if r) > width:
        return "\n".join(plain_lines)
    lines = ["┌" + f"─ {title} ".ljust(width + 2, "─") + "┐"]
    for entry in rows:
        if entry is None:
            lines.append("├" + "─" * (width + 2) + "┤")
        else:
            label, plain, styled = entry
            lines.append(f"│ {label:<25}" + styled + " " * (width - 25 - len(plain)) + " │")
    return "\n".join(lines + ["└" + "─" * (width + 2) + "┘"])


def terminal(state):
    color = sys.stdout.isatty() and os.environ.get("TERM") != "dumb" and "NO_COLOR" not in os.environ
    return render(state, shutil.get_terminal_size().columns, color)
