# Looper

Plain Claude Code plus two commands and two subagents, for long research tasks. It is a [Harbor](https://github.com/abundant-ai/harbor-mainline) agent.

There is no controller. A run starts and ends exactly as plain Claude Code does. The task prompt is never changed.

## What the agent gets

| Piece | What it does |
|---|---|
| `snapshot` | Saves a copy of the work and adds a structured entry to a record. Prints the time left. |
| `snapshots` | Lists the saved versions. |
| `explorer` subagent | Reads the work so far and proposes different directions. |
| `digger` subagent | Works one direction through in its own copy and reports a held-out score. |

A short note added to Claude Code's system prompt tells the agent these exist. See [`prompts/`](src/harbor_looper/prompts).

## The record

Each `snapshot` call adds one entry to `snapshots.yaml`:

```yaml
- id: 3
  time: "2026-12-09T14:02+00:00"
  time_left: "11 h 20 min"
  path: "/looper/snapshots/003"
  files_changed: ["app/method/run.py", "app/method/ionpair.py"]
  what: "ion-pair mass rule"
  status: kept
  result: {metric: "macro_f1", value: 0.561, held_out: true}
  next_ideas:
    - "try per-batch thresholds"
```

The agent fills in `what`, `status`, the result and the next ideas. The tool fills in the rest.

## Run it

```bash
harbor run -p <task dir> \
  -a harbor_looper:Looper \
  -m anthropic/claude-opus-5-5 \
  --ak deliverables=/app/method \
  --ak time_budget_sec=72000
```

`deliverables` is required: the sandbox folders to snapshot (the task's graded work). `time_budget_sec` is optional. Without it the commands do not mention time.

Everything else has a default in [`defaults.yaml`](src/harbor_looper/defaults.yaml). To change more, pass `--ak looper=<your.yaml>`. In that file a mapping is merged key by key, and `null` removes a default, for example `subagents: {digger: null}`.

## Where things are

| In the sandbox | What |
|---|---|
| `/looper/snapshots/NNN/` | The saved versions. Unchanged files are hardlinked, so a snapshot costs only what changed. |
| `/looper/work/<name>/` | The diggers' own copies |
| `/logs/agent/looper/snapshots.yaml` | The record |

Harbor collects `/logs/agent`, so the record lands in the trial's logs under `agent/looper/`, next to `resolved.json`, which holds the settings and prompts the trial ran with.

## What it needs

- `python3` (3.6 or newer) in the task image. Setup fails with a clear message if it is missing.
- A `bin_dir` on the agent's PATH (default `/usr/local/bin`). Setup checks this as the agent user.

## How it plugs into Harbor

Looper subclasses Harbor's Claude Code agent and uses three hooks:

1. The system note goes in as the `append_system_prompt` option at construction.
2. `configure()` installs the tool once per trial, so a retry or a resumed run does not reset the clock.
3. `_build_claude_command()` adds the `--agents` flag.

## Known limits

- The agent decides whether to use the tools. Nothing forces it.
- Scores and the held-out flag in the record are the agent's own report.
- Looper tells the agent the time left. Plain Claude Code does not, so that is part of what a comparison measures.
- Subagents add cost. Compare runs at equal cost, not equal turns.
- Claude Code only.

## Develop

```bash
uv sync
uv run pytest -q
uv run ruff check src tests
```
