# Changelog

Local development history. No public release.

## Unreleased · V2 (0.3.0.dev0)

### Starting and finishing work

- **Give Codex a task in ordinary language.** Use `--prompt` for literal text or `--prompt-file` for a UTF-8 (8-bit Unicode Transformation Format) text or Markdown file. A path with spaces, quoted title or Chinese paragraph stays intact after shell quoting. Choose a project with `--project`. Fixed steps and V1 resume are retired.
- **Keep one supervisor by default.** It turns a goal into assignments and acceptance checks. Independent work can run in parallel, such as writing two separate reports. Workers save incremental results and return concise evidence. New assignments use fresh context. Immediate corrections to the same small task can reuse a worker within a window.
- **Keep requirements across handoffs.** The original text stays separate from progress. The supervisor records decisions and later corrections, such as changing a word limit while keeping a deadline. A changed file prompts reconciliation. Native desktop input and visible worker statuses still need visual testing.
- **Finish when verified.** A fresh independent worker checks the result, for example by comparing a report with saved readings. The supervisor judges acceptance. Missing verification calls for a separate check. A verified task ends even if allowance is low or a reset is near.

### Managing allowance

- **Check both windows locally.** Account reads take no model requests. During work they accelerate from once a minute to every ten seconds near a floor. The supervisor gets stage changes. Codex work, handoffs and compaction can consume allowance.
- **Stop assigning early.** The five-hour reserve defaults to 10%. New assignments stop ten points earlier, capped at 99%. With `--quota-reserve 30`, workers can finish at 35% but no fresh assignment starts. If verification is still pending, save progress and wait for reset immediately.
- **Save and stop at the reserve or 5% weekly.** Even a jump from 23% to 9% goes straight to cooperative shutdown. A stalled worker can receive a native interruption after a grace period. Its partial file stays unfinished pending inspection. Reporting delays can overshoot a reserve.
- **Check before sleeping.** Porpoise compares the handoff with native activity and individual thread states, then saves and reads back the checkpoint. A missing worker receipt cannot authorize another assignment. It waits locally until three minutes after the last limiting reset and checks both windows again. Keep the machine and controller running. Natural reset recovery remains unverified.
- **Resume only the remaining work.** Fresh workers take over after a reset. A writer can inspect a saved first line and append just the missing second one. The supervisor keeps its resolved model and reasoning effort, medium by default, including after an approved replacement.

### Context and recovery

- **Compact only at a verified quota pause.** When allowance permits and estimated occupancy exceeds 70% by default, request native compaction while the cache may still be warm. For example, 75% during active work causes no external compaction. Use `--context-threshold 80` to wait for a longer context. Cached input counts toward occupancy. Savings are not guaranteed.
- **Stay on the same thread.** Old estimates expire during compaction. A missing reading or a successful compaction still above the threshold keeps the original supervisor by default. Only `--allow-new-thread` permits a successor after a confirmed failure or a reliable high estimate, once the old work is reconciled.
- **Recover without repeating work.** Temporary account failures get delayed rechecks. A damaged checkpoint can recover from a matching mirror. One read-only repair can reconstruct a malformed handoff. Confirmed transient compaction failures get up to three retries. A lost reply triggers a history check to avoid submitting twice.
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
