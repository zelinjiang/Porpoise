# Porpoise

Porpoise runs one bounded task through local Codex sessions. A Python controller schedules the steps and checks allowance without model calls. A Codex supervisor delegates each step to one native worker. The last step uses a separate read-only verifier. The controller checks short answers and optional file contents independently.

## Install the command-line tool

Use Python 3.9 or newer on macOS with an authenticated Codex command line installation on PATH. Porpoise has no third-party Python runtime dependencies. Tested with Python 3.9.6 and Codex 0.180.0-alpha.5.1. Other versions and platforms are unverified. See the [official App Server protocol](https://learn.chatgpt.com/docs/app-server) and [native subagent guide](https://learn.chatgpt.com/docs/agent-configuration/subagents?surface=app).

From the repository root, create a virtual environment and install Porpoise. The package is internal to the command-line tool. It provides no supported Python programming interface.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install .
porpoise --help
```

With the environment active, `porpoise` and `python -m porpoise` run the same command from any directory. The examples below use paths relative to the repository root.

## Develop and test

For development, use an editable install in the activated environment so source changes take effect immediately. Run the offline tests from the repository root. They use simulated responses and do not require Codex login.

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
```

## Run the examples

Check your Codex setup. The quota command contacts the signed-in account without starting a model turn.

```sh
codex --version
codex login status
porpoise quota
```

The following examples use real model allowance and create persistent Codex sessions. Use empty, trusted directories. Keep the same state directory across restarts. The shell variable below isolates demo state from normal runs.

```sh
demo=$(mktemp -d)
export PORPOISE_HOME="$demo/state"
mkdir "$demo/files" "$demo/math"
porpoise start examples/file-handoff.json --project "$demo/files" --simulate-reset-after label
cat "$demo/files/label.txt"
```

Expect a run identifier, checkpoint path, one accepted label step, a simulated wait boundary, a different supervisor for inspection, then done. The file contains `ocean-blue` and one newline. The example uses a zero threshold to exercise replacement when uncached input is positive. The flag simulates the boundary only. All real quota and safety checks remain active.

To test an intentional stop and restart, run the next command. Set RUN to the printed 32-character run identifier before using the remaining commands.

```sh
porpoise start examples/arithmetic.json --project "$demo/math" --once
RUN=replace_with_printed_identifier
porpoise status "$demo/math" "$RUN"
porpoise resume "$demo/math" "$RUN"
```

Expect 41 followed by 82 with one supervisor and different workers if no replacement is due. Start each repeat in a fresh target directory. The controller never overwrites an existing declared output.

## Task contract

Copy a fixture and supply a goal, constraints, decisions and an ordered list of steps. The project path is relative to the specification unless overridden. The specification must fit within 32,000 characters after serialization. Keep secrets out of it.

- Give every step a unique lowercase name, task and exact short string `expect` (up to 512 characters). Expected answers stay out of the controller prompt. Specify how to format the answer in the task.
- Set `verify` to true on the last step. State the independent acceptance procedure explicitly. A distinct worker does not guarantee independent reasoning.
- Steps are read-only by default. A write step declares `write: true` and one new top-level text file encoded as UTF-8 (8-bit Unicode Transformation Format) with exact content. The controller rechecks declared outputs before dispatch and after completion. A verifier's optional `check_path` requires a successful command mentioning a previously declared path. That check alone cannot prove what the command read.
- The sandbox allows workspace writes across the target project for a write step. The file contract is an acceptance check, not a path-specific sandbox. Use a dedicated workspace. The controller requests no network access for shell work and never grants approval requests. Keep tools, project instructions and skills trusted.
- Leave `skill` null or supply `{"name":"example","path":"/absolute/path/to/SKILL.md"}` for a compatible task policy. The controller passes a native skill input. Avoid skills that also own waiting or dispatch. Arbitrary skill integration is unverified.
- `timeout_seconds` sets the total run deadline, including stopped time. Allow enough time for a real reset. `context_threshold` is a nonnegative number of uncached input tokens. Fixture thresholds are demonstrations.

## Quota and continuity

Both the five-hour and weekly windows must be current and included usage must be allowed. Missing, blocked or unrecognized responses stop execution. The controller never purchases credits or requests a reset. It checks before dispatch and after completion. During longer turns it polls every 240, 60 or 40 seconds as the lower remaining percentage falls from above 40 to 20–40 to below 20.

At 10% or less in five hours or 5% or less weekly, the controller stops new steps and lets the current bounded turn drain. Polling cannot guarantee an exact reserve. After a clean stop it sleeps locally until three minutes after the latest limiting reset, then reads both windows again. No background service wakes a terminated controller.

After recovery only, replace the supervisor if the latest input minus its cached portion exceeds the threshold. Otherwise resume the same native thread. The latest input approximates context and cache hits describe the previous request. Neither predicts the next bill. Cumulative totals count repeated prompts and model context capacity is a separate field. No controlled efficiency comparison has been made.

## State and failure boundaries

One project lock covers the run including waits. The default state root is `~/.local/state/porpoise`. Keep it stable, local and outside the project. Avoid overlapping workspaces and external writers. Codex owns native history. Porpoise saves a compact specification, remaining work implied by ordered step identifiers, receipts, artifact digests, process and thread references, usage and reset timestamps. It never archives a transcript or sends old messages to a new supervisor.

Before dispatch, a synchronized atomic checkpoint records running status. To advance, require a matching child start and completion, completed parent and child turns, accepted answers, verified files and a clean dedicated server exit with no remaining process group. A checksum detects accidental checkpoint damage. It cannot detect removal of the entire state store or a valid rollback.

- Use `porpoise status PROJECT RUN` for the latest atomic snapshot, including during a wait. Use `--once` to stop at the next safe boundary. Use `porpoise resume PROJECT RUN` to continue a ready or waiting checkpoint. A stopped ready or waiting run can be abandoned with `porpoise cancel PROJECT RUN`. Cancellation leaves artifacts in place.
- A deadline, unknown quota, mismatch or unexpected tool event can stop progress. An uncertain running checkpoint blocks automatic retries and new runs on that project. Inspect the recorded sessions and files manually. There is no automated repair for an ambiguous write.
- Do not send extra turns or run external writers during a run. Interruption during a turn can require manual reconciliation. The local lock cannot control detached processes or other clients.

The examples have been tested with live Codex sessions and simulated quota resets. Recovery across a natural reset and manual intervention during execution remain unverified.
