# Porpoise

Give Codex one task in your own words. Porpoise keeps the local run going across usage windows while your computer stays awake. [Changes since V2](CHANGELOG.md)

**Porpoise manages the run.** It checks the signed-in account, signals when to stop assigning work, checks that everyone has stopped, saves progress, requests native compaction when needed, waits locally and resumes. It runs no extra model of its own. Account checks and waiting need no model requests. Codex work, handoffs, verification, repairs and compaction can all consume allowance.

**The native Codex supervisor manages the task.** It identifies your goal, constraints and acceptance criteria, plans small assignments, chooses which can run in parallel and decides whether the result meets your requirements. Native workers do the substantive work. Ask for independent review when you want it. The supervisor marks its native goal complete. Porpoise waits for the final reply, a completed turn and confirmation that the supervisor and all its descendants have stopped.

Imagine asking Codex before bed to fix a report exporter and verify that existing reports still open. Leave your Mac awake, connected and the terminal running. If usage gets low, Codex can save a working parser and leave the unfinished exporter for fresh workers. After the limiting allowance resets and passes a fresh check, the same supervisor can continue. In the morning, inspect the files, evidence and outstanding work. The task ends as soon as it passes acceptance. A missing business decision can still block it.

## Install

On macOS use Python 3.9 or newer and sign in to Codex. Run from the repository without installation or environment activation.

```sh
./porpoise start --help
./porpoise quota
```

Use `./porpoise` in place of `porpoise` in the examples below. To install the command once with an existing pipx installation, run `pipx install .` from the repository. Keep the installation's command directory on your search path. Porpoise uses the first executable called `codex` on that path, then checks the bundled command in ChatGPT.app under /Applications and ~/Applications. It leaves your global shell settings alone.

The quota command prints the remaining percentages and reset times in Unix seconds without starting a model turn. `python -m porpoise` and `porpoise` use the same entry point.

## Start one task

Use an existing trusted project. Before assigning work, Porpoise checks whether Codex can enter, read and write the project directory without creating a file or requesting extra privileges. If access is denied, review project permissions in Codex. If the check is unavailable, check your Codex configuration and App Server support. After correcting access, resume the saved run.

If Codex needs approval or input, Porpoise preserves confirmed progress and stops for review. It grants no permissions. An externally controlled thread can appear locked in the desktop app, with no approval buttons. Read the terminal message and resolve the request before resuming. Checkpoint repair uses a separate read-only session.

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

Choose one input. Porpoise sends the original text as a user message and attaches a native goal during the same turn. Reactivating a paused goal schedules work automatically. Porpoise never resends the task just to wake that supervisor. Keep sensitive information out of the prompt.

| Start option | Default | Effect |
| --- | --- | --- |
| `--project` | Required | Local directory where Codex will work. |
| `--prompt` or `--prompt-file` | One required | Direct instructions or a local text file. |
| `--quota-reserve` | 10 | Five-hour percentage left for wrap-up, integer 0–100. Zero risks exhaustion. The weekly floor stays at 5%. |
| `--drain-threshold` | Reserve + 10 | Stop new assignments at this five-hour remaining percentage. The value must exceed the reserve and be at most 100. At 100 even a fresh window cannot start. |
| `--context-threshold` | 70 | Request compaction only above this percentage at a verified quota pause, integer 1–100. |
| `--model` | First resolved model | Keep this supervisor model on normal work, resume and any permitted replacement. |
| `--reasoning-effort` | medium | Choose low, medium, high or xhigh where supported. Workers can use different settings. |
| `--allow-new-thread` | Off | Permit a new supervisor after confirmed compaction failure or a reliable estimate still above the threshold. |
| `--once` | Off | Return at the next safe boundary. Also available on resume. Omit for unattended operation. |

## Native goals and task history

New runs use Codex’s experimental native goals. One turn can involve several model calls and end with a progress update. The supervisor decides when your requirements are met and marks the goal complete. After a disconnect, Porpoise relies on the saved goal status, which may omit who changed it. Leave the goal under the supervisor’s control.

## What happens near a limit

1. Porpoise checks both windows before work and every 10–60 seconds during work. Checks get closer together near either floor. The supervisor receives stage changes without a model message for every poll.
2. With the default settings, new assignments stop at 20% remaining in the five-hour window. Active workers can finish. If they finish at 15% and the goal is still open, Porpoise saves progress and waits for a reset even though 15% is above the 10% reserve. A new run already in this range waits before starting a supervisor.
3. At the five-hour reserve or 5% weekly, whichever arrives first, the supervisor asks every active worker to save and stop. A drop from 23% to 9% between checks triggers this step immediately with the default reserve. If work stalls, Porpoise escalates to native interruption. Interrupted work needs inspection and remains unfinished. Shared usage, polling and tool delays can overshoot a reserve. The controller never buys allowance or forces a reset.
4. Once the supervisor and workers are idle and progress is saved, Porpoise can ask Codex to shorten a long conversation on the same thread (compaction). Compaction uses allowance and may cost more than it saves. Codex manages its own compaction during work. Porpoise keeps the original supervisor by default, even if the context is still long or no reliable estimate is available.
5. Porpoise keeps a healthy local server open and waits until three minutes after the latest limiting reset. It checks both windows then. If still low, it checks every ten minutes until the five-hour balance exceeds the dispatch line and weekly remaining exceeds 5%. New workers inspect partial results and continue only what remains. Keep the controller running. A terminated process cannot wake itself.

Pausing a native goal prevents automatic follow-up work. Active workers can still be running even after the supervisor finishes its turn. Porpoise checks that all workers stop before waiting for a reset.

## Inspect, resume or stop

Start and resume print a run identifier, checkpoint path, event log path and, once opened, the native supervisor identifier. Use the same project and state root for subsequent commands.

```sh
PROJECT="$demo/long"
RUN=replace_with_printed_run_identifier
porpoise status "$PROJECT" "$RUN"
```

- Look for the supervisor and its workers under your project in Codex. Use the terminal for run controls. During a quota wait leave the thread idle.
- Use `porpoise resume "$PROJECT" "$RUN"` after `--once` or a recoverable exit. Ordinary quota recovery is automatic. Before assigning more work, Porpoise checks saved progress and compares recorded file hashes. Codex may omit changes made by shell commands or other tools. If completion is unclear, Porpoise can stop to avoid repeating work. Inspect the recorded reason and the project files.
- Use `porpoise cancel "$PROJECT" "$RUN"` from another terminal, or press Control-C in the controller. An active run receives a stop request. Check status for confirmed cancellation. Cancellation preserves files, prevents automatic resume and ends the task. Start a new task for further work. A run already completed needs no cancellation.

For a temporary network failure while reading allowance, the running controller retries after 10, 20 and 40 seconds, then checks once a minute while the network error persists. It reads allowance and checks native history before dispatch. Lost local server connections require separate history reconciliation. Unknown outcomes are never blindly replayed.

Terminal timestamps use local time. The dolphin and bubbles appear when the first supervisor turn starts. A goal achievement notice can appear while workers are still active. A stop request can take several minutes to confirm.

Keep the terminal open during shutdown. Porpoise requests shutdown once and can recheck the process group three times at one-minute intervals. If the run stays in `closing`, the completion decision is saved. Check the log and resume after the old group exits to finish cleanup. Avoid terminating unidentified processes.

### Read the run summary

After confirmed shutdown, look for **Porpoise · Run summary** in the controlling terminal. Check **Status** first. Successful completion and “Task stopped by user” share the same report.

- **Task duration** includes waiting. The report shows local start and end times. Work (green) covers time with at least one active Codex turn. Overlapping turns count once. Wait (gray) covers the rest, including allowance waits and shutdown checks. Five-hour windows and observed resets are counted separately.
- **Subagents dispatched** counts each native worker once. A worker that saves partial work and exits normally during a pause can count as Completed even when the task is unfinished. Interrupted means Codex recorded an interruption. Failed or unknown states do not count as interruptions.
- **Model calls** counts distinct responses recorded by Codex for the supervisor (Main) and its workers (Subagents). One turn can produce several responses. Requests without a recorded response are excluded.
- **Input tokens** include cached tokens. Each role shows its share of total input and its own cache hit rate. The bars use the same scale, with cached input in pink and uncached input in red. The overall hit rate is total cached input divided by total input. **Total output tokens** combines both roles.

These figures cover this run. Other activity on your account can also reduce the allowance shown in the log. Missing records can leave some figures unavailable. Narrow or colorless terminals show the figures without the bars.

### State and logs

The default root is `~/.local/state/porpoise`. Set `PORPOISE_HOME` before starting to choose another local root. Each run has its own directory under the project’s state folder. Protect it. The checkpoint (`checkpoint.json`) can contain your original instructions, the supervisor’s latest message, task and worker identifiers, file hashes, settings and the next wake time. The full conversation stays in Codex. A matching backup can restore a damaged checkpoint. Open V2 runs keep their previous handoff format.

At the start of a new run, Porpoise reclaims its own completed and cancelled checkpoint files older than seven days for that project. It keeps event logs and a small retirement receipt. It skips paused, running, uncertain and unverified records. There is no background cleanup.

Use `tail -f "/path/printed/by/porpoise/events.jsonl"` with the printed log path. Each line is a timestamped event with run and supervisor identifiers. Look for quota reads, drain, pause, interruptions, idle confirmations, checkpoints, compaction, waiting, rechecks, work and errors. The log contains operational metadata and omits task text and transcripts. Each run keeps the active log and up to three older files of about one mebibyte each. Rotation does not delete checkpoints.
