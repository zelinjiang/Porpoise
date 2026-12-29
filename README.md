# Porpoise

Give Codex one task in your own words. Porpoise keeps the local run going across usage windows while your computer stays awake. This is the unreleased V2 build, `0.3.0.dev0`. [Changes](CHANGELOG.md) · [Evidence and limits](V2.md)

**Porpoise manages the run.** It checks the signed-in account, signals when to stop assigning work, checks that everyone has stopped, saves progress, requests native compaction when needed, waits locally and resumes. It runs no extra model of its own. Account checks and waiting need no model requests. Codex work, handoffs, verification, repairs and compaction can all consume allowance.

**The native Codex supervisor manages the task.** It identifies your goal, constraints and acceptance criteria, plans small assignments, chooses which can run in parallel and decides whether the result meets your requirements. Native workers do the substantive work. Ask for independent review when you want it. Porpoise accepts the supervisor’s explicit completion decision once the handoff is readable and all its agents have stopped. A supervisor can reopen work it previously considered complete.

Imagine asking Codex before bed to fix a report exporter and verify that existing reports still open. Leave your Mac awake, connected and the terminal running. If usage gets low, Codex can save a working parser and leave the unfinished exporter for fresh workers. After the limiting allowance resets and passes a fresh check, the same supervisor can continue. In the morning, inspect the files, evidence and outstanding work. The task ends as soon as it passes acceptance. A missing business decision can still block it. We tested this sequence with real work and simulated quota changes. A fully unattended run across a natural reset remains unverified.

## Install

Use Python 3.9 or later on macOS with the signed-in `codex` command on your executable search path. Tested on Python 3.9.6 and Codex 0.180.0-alpha.5.1. There are no third-party Python runtime dependencies or required orchestration skills. From this repository, run the following commands.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
codex login status
porpoise quota
porpoise start --help
```

The quota command prints the remaining percentages and reset times in Unix seconds without starting a model turn. `python -m porpoise` and `porpoise` use the same entry point.

## Start one task

Use an existing trusted project. Codex resolves the project’s normal permissions. An untrusted directory may be read-only. Porpoise supports read-only and workspace-write sessions. It grants no additional permissions. If Codex asks for approval or user input, Porpoise declines or rejects the request, tells you and stops for review. Resolve the request in Codex before resuming. Checkpoint repair runs separately with read-only command access.

Keep the state directory outside the project. Run one Porpoise task per project and state root. Other Codex threads are independent, even in the same directory. They can still use account allowance or change shared files. These examples create real native threads and consume allowance.

```sh
demo=$(mktemp -d)
mkdir "$demo/short" "$demo/long"
porpoise start --project "$demo/short" \
  --prompt 'Create pier.txt with the single line 海湾 "A" $5 and a trailing newline. Verify the exact bytes.'
```

The single quotes protect the double quotes and dollar sign from the shell. `--prompt` always means literal text, even if it looks like a path. For long text, embedded apostrophes or multiple lines, use `--prompt-file` with an 8-bit Unicode Transformation Format (UTF-8) text or Markdown file. Quoting the marker below prevents shell substitutions.

```sh
cat > "$demo/night shift.md" <<'TASK'
# Fictional tide log
Create a three-row log with increasing times and distinct heights in metres.
Write a beginner's guide under 80 words. Label all data fictional.
Check the highest reading in the guide against the saved log.
TASK

porpoise start --project "$demo/long" --prompt-file "$demo/night shift.md" \
  --quota-reserve 10 --context-threshold 70 --reasoning-effort medium
```

Choose exactly one input. Porpoise stores the original text separately from the evolving checkpoint and passes it as data to Codex. It never interprets it as a script or a list of steps. No structured specification is required. Avoid secrets in either input.

| Start option | Default | Effect |
| --- | --- | --- |
| `--project` | Required | Local directory where Codex will work. |
| `--prompt` or `--prompt-file` | One required | Direct instructions or a local text file. |
| `--quota-reserve` | 10 | Five-hour percentage left for wrap-up, integer 0–99. Zero risks exhaustion. The weekly floor stays at 5%. |
| `--context-threshold` | 70 | Request compaction only above this percentage at a verified quota pause, integer 1–100. |
| `--model` | First resolved model | Keep this supervisor model on normal work, resume and any permitted replacement. |
| `--reasoning-effort` | medium | Choose low, medium, high or xhigh where supported. Workers can use different settings. |
| `--allow-new-thread` | Off | Permit a new supervisor after confirmed compaction failure or a reliable estimate still above the threshold. |
| `--once` | Off | Return at the next safe boundary. Also available on resume. Omit for unattended operation. |

## What happens near a limit

1. Porpoise checks both windows before work and every 10–60 seconds during work. Checks get closer together near either floor. The supervisor receives stage changes without a model message for every poll.
2. New assignments stop ten percentage points above the five-hour reserve, normally at 20% remaining. For very high reserves the stop line is capped at 99% so a full window can start. Active workers can finish. If they finish at 15%, the supervisor returns immediately. A task the supervisor has completed can end. Otherwise the controller saves progress and waits for reset, even though 15% is above the 10% reserve. A new run already inside this band waits before starting a supervisor.
3. At the five-hour reserve or 5% weekly, whichever arrives first, the supervisor asks every active worker to save and stop. A missed first line goes straight to this stage. If work stalls, Porpoise escalates to native interruption. Interrupted work needs inspection and remains unfinished. Shared usage, polling and tool delays can overshoot a reserve. The controller never buys allowance or forces a reset.
4. After checking native activity, idle threads, the supervisor's handoff and the saved checkpoint, Porpoise can compact a long context on the same thread while the cache may still be warm. Compaction needs available allowance and may cost more than it saves. Codex manages its own compaction during work. Missing or unreliable readings keep the original supervisor. Even a high estimate after successful compaction keeps that thread by default.
5. Porpoise keeps a healthy local server open and waits until three minutes after the latest limiting reset. It checks both windows again before work. New workers inspect partial results and continue only what remains. Keep the controller running. A terminated process cannot wake itself.

If the supervisor finishes first, Porpoise keeps checking its workers. Messages between workers are fine. An active worker discovered after a pause joins the same deadline. If the handoff needs repair and allowance is exhausted, Porpoise saves the pending repair and waits. Repair runs before the next assignment.

## Inspect, resume or stop

Start and resume print a run identifier, checkpoint path, event log path and, once opened, the native supervisor identifier. Use the same project and state root for subsequent commands.

```sh
PROJECT="$demo/long"
RUN=replace_with_printed_run_identifier
porpoise status "$PROJECT" "$RUN"
```

- Inspect the supervisor in Codex where available. During ordinary work the supervisor is instructed to incorporate new requirements and preserve unaffected decisions. Native history confirmed one supervisor per isolated project. Sidebar placement, visible worker statuses, and sending updates or stopping from the desktop remain unverified. During a quota wait leave the thread idle.
- Use `porpoise resume "$PROJECT" "$RUN"` after `--once` or a recoverable exit. It checks the previous work before continuing. Ordinary quota recovery needs no user action. A changed file is flagged for inspection. A missing or ambiguous completion can stop dispatch to avoid repeating work. Inspect the recorded reason and files.
- Use `porpoise cancel "$PROJECT" "$RUN"` from another terminal, or press Control-C in the controller. An active run receives a stop request. Check status for confirmed cancellation. Cancellation preserves files, prevents automatic resume and ends the task. Start a new task for further work. A run already completed needs no cancellation.

Keep the terminal open during shutdown. Porpoise requests shutdown once and can recheck the process group three times at one-minute intervals. If the run stays in `closing`, the completion decision is saved. Check the log and resume after the old group exits to finish cleanup. Avoid terminating unidentified processes.

### State and logs

The default root is `~/.local/state/porpoise`. Set `PORPOISE_HOME` before starting to choose another local root. Each project has a directory named by a hash of its path. Each run has its own directory. `checkpoint.json` contains the original instructions, latest progress, artifact hashes, native thread and turn identifiers, settings and any wake time. A synchronized mirror can recover a damaged primary of the same generation. Keep these records private. Codex owns conversation history.

Use `tail -f "/path/printed/by/porpoise/events.jsonl"` with the printed log path. Each line is a timestamped event with run and supervisor identifiers. Look for quota reads, drain, pause, interruptions, idle confirmations, checkpoints, compaction, waiting, rechecks, work and errors. The log contains operational metadata and omits task text and transcripts. Each run keeps the active log and up to three older files of about one mebibyte each. Rotation does not delete checkpoints.

## Development

Use `python -m pip install -e .` in the activated environment, then `python -m unittest discover -s tests -v`. The default suite runs offline and skips the optional native history check. [V2 evidence](V2.md) covers that check, measured behavior and remaining limitations. V1 fixed steps are historical and have no execution path.
