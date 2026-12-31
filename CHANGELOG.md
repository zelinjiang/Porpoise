# Changelog

## V3 (0.4.0.dev0) · Unreleased changes since V2

- **Follow your task in Codex.** New runs use a native Codex goal. Your original request appears as a user message, and the supervisor writes progress updates and a final answer in plain language. You can read the conversation without decoding a structured handoff.
- **Pick up where the conversation paused.** By default, when allowance returns, Porpoise reactivates the same goal without reposting your request. The supervisor can continue across turns with fresh workers after a reset. A blocked goal stops for review. Open V2 runs keep their original handoff format.
- **See what is happening in the terminal.** Local timestamps, color and status messages show when work actually starts, when progress is saved, how much allowance remains and when the next check is due. Errors identify the stage that failed and point you to the run log.
- **Know when it is safe to close the terminal.** A goal achievement notice can appear before shutdown. Wait for Porpoise to confirm the final reply, stopped agents and server exit. Control-C and `cancel` also distinguish a stop request from a confirmed stop.
- **Review time and usage at a glance.** The [run summary](README.md#read-the-run-summary) appears after completion or a confirmed user stop. Compare work and wait time, five-hour windows and resets, worker outcomes, recorded model calls, input and cache use by role, and total output. A worker can finish a handoff while the task remains unfinished. Missing records can leave figures unavailable.
- **Give active workers time to finish.** Set `--drain-threshold` to stop new assignments independently of `--quota-reserve`. For example, at 30% and 10%, assignments stop at 30% and workers can continue past the former 15-minute limit. The five-hour reserve or 5% weekly remaining still triggers a full pause.
- **Check high reserve settings when upgrading.** The default threshold is now ten points above the reserve, without the old 99% cap. It must exceed the reserve and stay at or below 100%. A threshold of 100% prevents work even with a full allowance.
- **Recover from delayed resets and network outages.** If allowance is still low three minutes after the expected reset, Porpoise checks every ten minutes. If the network stays down during allowance checks, it retries every minute after short initial delays. It checks native history on reconnection so changes made while offline are taken into account.
- **Catch access problems before spending allowance.** Porpoise checks whether Codex can enter, read and write the project without creating a file. It explains when access is denied or cannot be verified. Correct access and resume the saved run. Requests for approval or input still require your attention.
- **Start without installing Porpoise.** Run `./porpoise` from the repository. On macOS, if the shell cannot find Codex, Porpoise also checks the copy bundled with ChatGPT so you can leave your shell settings alone.
- **Keep less old task data on disk.** Starting a new run removes verified checkpoints older than seven days for completed or cancelled runs in that project. Save any checkpoint details you need before then. Logs, project files and unfinished runs are preserved.

## Unreleased · V2 (0.3.0.dev0)

### Starting and finishing work

- **Give Codex a task in ordinary language.** Use `--prompt` for literal text or `--prompt-file` for a UTF-8 (8-bit Unicode Transformation Format) text or Markdown file. A path with spaces, quoted title or Chinese paragraph stays intact after shell quoting. Choose a project with `--project`. Fixed steps and V1 resume are retired.
- **Keep one supervisor by default.** It turns a goal into assignments and acceptance checks. Independent work can run in parallel, such as writing two separate reports. Workers save incremental results and return concise evidence. New assignments use fresh context. Immediate corrections to the same small task can reuse a worker within a window.
- **Keep requirements across handoffs.** The original text stays separate from progress. The supervisor records decisions and later corrections, such as changing a word limit while keeping a deadline. A changed file prompts reconciliation.
- **Choose how to check results.** The supervisor decides when your requirements are met. Porpoise no longer adds a mandatory review worker. Ask for independent review in your prompt if you need it. The supervisor can revise assignments or reopen completed work.
- **Use native project permissions.** Normal runs no longer force project writes or exclude temporary directories. A read-only project stays read-only. Requests needing your approval stop for review without granting access. Repair stays read-only.
- **Keep other threads separate.** Workers can exchange messages and use ordinary tools within Codex permissions. Porpoise follows the supervisor’s descendants, leaving unrelated tasks in the same folder alone.

### Managing allowance

- **Check both windows locally.** Account reads take no model requests. During work they accelerate from once a minute to every ten seconds near a floor. The supervisor gets stage changes. Codex work, handoffs and compaction can consume allowance.
- **Stop assigning early.** The five-hour reserve defaults to 10%. New assignments stop ten points earlier, capped at 99%. With `--quota-reserve 30`, workers can finish at 35% but no fresh assignment starts. If work is still pending, save progress and wait for reset immediately.
- **Save and stop at the reserve or 5% weekly.** Even a jump from 23% to 9% goes straight to cooperative shutdown. A stalled worker can receive a native interruption after a grace period. Its partial file stays unfinished pending inspection. Reporting delays can overshoot a reserve.
- **Check before sleeping.** Porpoise checks native turn states even if the supervisor finishes first. New activity joins the existing pause deadline. After saving and reading back progress it keeps a healthy server open and waits locally until three minutes after the last limiting reset and checks both windows again. Keep the machine and controller running.
- **Resume only the remaining work.** Fresh workers take over after a reset. A writer can inspect a saved first line and append just the missing second one. The supervisor keeps its resolved model and reasoning effort, medium by default, including after an approved replacement.

### Context and recovery

- **Compact only at a verified quota pause.** When allowance permits and estimated occupancy exceeds 70% by default, request native compaction while the cache may still be warm. For example, 75% during active work causes no external compaction. Use `--context-threshold 80` to wait for a longer context. Cached input counts toward occupancy. Savings are not guaranteed.
- **Stay on the same thread.** Old estimates expire during compaction. A missing reading or a successful compaction still above the threshold keeps the original supervisor by default. Only `--allow-new-thread` permits a successor after a confirmed failure or a reliable high estimate, once the old work is reconciled.
- **Recover without repeating work.** Temporary account failures get delayed rechecks. A damaged checkpoint can recover from a matching mirror. One read-only repair can reconstruct a malformed handoff. If allowance runs out, repair waits until reset and runs before new work. Confirmed transient compaction failures get up to three retries. A lost reply triggers a history check to avoid submitting twice.
- **Allow time for shutdown.** Keep the terminal open during up to three one-minute rechecks. A pending shutdown preserves completed work. The log distinguishes the original failure from cleanup trouble.
- **Inspect and stop locally.** Start and resume print a per-task rotating log path. Follow quota, shutdown, compaction and recovery events without a transcript. Use `status` for the checkpoint or `cancel` during work or a wait. A cancelled run retains files and cannot restart itself.

## 0.2.0 · V1 (local baseline)

### Added

- **Ordered tasks.** Run predefined steps with native workers. The arithmetic example counts first, then checks the doubled answer.
- **Exact acceptance checks.** Compare short answers and declared text files. The file example checks the label and its trailing newline.
- **Account checks.** Inspect both usage windows without starting a model turn. Run `porpoise quota`.
- **Between-step waits.** Finish the active step at the reserve and wait before starting another. A check can wait until allowance returns.
- **Checkpointed restart.** Use `--once` to stop after one step, then `porpoise resume PROJECT RUN` to continue.
- **Conditional handoff.** A large uncached input can trigger a new supervisor after recovery. The file example demonstrates this with `--simulate-reset-after label`.
- **Local run controls.** Inspect a run with `porpoise status PROJECT RUN` or abandon a safely stopped run with `porpoise cancel PROJECT RUN`.
