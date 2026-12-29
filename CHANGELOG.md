# Changelog

Local development history. No public release.

## Unreleased · V2 (0.3.0.dev0)

### Starting and finishing work

- **Give Codex a task in ordinary language.** Use `--prompt` for literal text or `--prompt-file` for a UTF-8 (8-bit Unicode Transformation Format) text or Markdown file. A path with spaces, quoted title or Chinese paragraph stays intact after shell quoting. Choose a project with `--project`. Fixed steps and V1 resume are retired.
- **Keep one supervisor by default.** It turns a goal into assignments and acceptance checks. Independent work can run in parallel, such as writing two separate reports. Workers save incremental results and return concise evidence. New assignments use fresh context. Immediate corrections to the same small task can reuse a worker within a window.
- **Keep requirements across handoffs.** The original text stays separate from progress. The supervisor records decisions and later corrections, such as changing a word limit while keeping a deadline. A changed file prompts reconciliation. Native desktop input and visible worker statuses still need visual testing.
- **Choose how to check results.** The supervisor decides when your requirements are met. Porpoise no longer adds a mandatory review worker. Ask for independent review in your prompt if you need it. The supervisor can revise assignments or reopen completed work.
- **Use native project permissions.** Normal runs no longer force project writes or exclude temporary directories. A read-only project stays read-only. Requests needing your approval stop for review without granting access. Repair stays read-only.
- **Keep other threads separate.** Workers can exchange messages and use ordinary tools within Codex permissions. Porpoise follows the supervisor’s descendants, leaving unrelated tasks in the same folder alone.

### Managing allowance

- **Check both windows locally.** Account reads take no model requests. During work they accelerate from once a minute to every ten seconds near a floor. The supervisor gets stage changes. Codex work, handoffs and compaction can consume allowance.
- **Stop assigning early.** The five-hour reserve defaults to 10%. New assignments stop ten points earlier, capped at 99%. With `--quota-reserve 30`, workers can finish at 35% but no fresh assignment starts. If work is still pending, save progress and wait for reset immediately.
- **Save and stop at the reserve or 5% weekly.** Even a jump from 23% to 9% goes straight to cooperative shutdown. A stalled worker can receive a native interruption after a grace period. Its partial file stays unfinished pending inspection. Reporting delays can overshoot a reserve.
- **Check before sleeping.** Porpoise checks native turn states even if the supervisor finishes first. New activity joins the existing pause deadline. After saving and reading back progress it keeps a healthy server open and waits locally until three minutes after the last limiting reset and checks both windows again. Keep the machine and controller running. Natural reset recovery remains unverified.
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
