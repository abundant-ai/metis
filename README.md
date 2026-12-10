# Looper

A loop harness for long-horizon research tasks, built as a [Harbor](https://github.com/abundant-ai/harbor-mainline) agent.

The model's own CLI (Claude Code) does the work. A small controller outside the sandbox runs it in a loop and owns three things: the clock, the snapshots and the stop decision. The task prompt is never changed.

## The loop

1. Run a Claude Code session with the task prompt.
2. When the session ends, copy the deliverable to the host as a numbered snapshot.
3. A summarizer reads the session's transcript and adds a structured entry to the journal.
4. Decide. Stop when the time is up, the model declined twice in a row, the cost cap is reached or the sandbox is dead.
5. Otherwise start the next session with a short message: the time left and where the journal is.

The newest snapshot is what gets graded. Snapshots live on the host, so this also covers a sandbox that dies.

## What happens in each case

| Case | What Looper does |
|---|---|
| The model stops normally | Snapshot, journal entry, then the continue message |
| The model stops again without any tool call | Counts as a decline. Two in a row end the run. |
| Time runs out mid-session | The session is stopped and the model gets one wrap-up turn |
| Provider error | Wait and retry, up to a limit |
| Context full | Claude Code compacts. A hook points the agent back to its journal. |
| Resume fails or the CLI crashes twice | A fresh session from the files and the journal |
| Two sessions with no better result | A fresh-eyes session: new conversation, same files and journal |
| The sandbox dies | Stop. Harbor grades the newest host snapshot. |
| The model silently switches (safety fallback) | Continue. Each model's share of the work is recorded. |
| The cost cap is reached | Stop |

## Run it

```bash
harbor run -p <task dir> \
  --agent-import-path harbor_looper:Looper \
  -m anthropic/claude-fable-5-2 \
  --ak time_budget_sec=7200 \
  --ak deliverables=/app/method
```

Two values are required: the time budget (the task's own limit) and the deliverable paths (the task's artifacts). Everything else has a default in [`defaults.yaml`](src/harbor_looper/defaults.yaml). To change more, pass `--ak looper=<your.yaml>`.

## What it writes

Under the agent's log folder, in `looper/`:

| File | What it holds |
|---|---|
| `journal.yaml` | One entry per session: what was tried, the results the agent reported, and pointers to the snapshot and transcript lines |
| `snapshots/NNN/` | The deliverable after session NNN |
| `log.jsonl` | One row per session with a named end reason, cost and each model's share |
| `summary.json` | Why the run stopped, the total cost and which snapshot was newest |

In the sandbox, the agent sees a read-only copy of the journal and the snapshots in `/looper`.

## Rules that do not bend

1. The task prompt is never changed.
2. The harness never runs code from the workspace.
3. Every stop has a named reason in the log.
4. Spending is bounded by the time budget and the cost cap.

## Known limits

- It cannot stop a model from overfitting. Pushing a model to continue can make a good answer worse.
- A crash in the middle of a session loses the work since the last snapshot.
- "Declined" means a resumed session with no tool calls.
- Claude Code only, for now.

## Develop

```bash
uv sync
uv run pytest -q
uv run ruff check src tests
```
