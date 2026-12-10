# Metis

Two Claude Code harnesses for long research tasks, as [Harbor](https://github.com/abundant-ai/harbor-mainline) agents. Both keep the task prompt unchanged.

| Agent | Import path | Idea |
|---|---|---|
| `metis-v1` | `harbor_metis:MetisV1` | A controller outside the sandbox runs Claude Code in a loop. It keeps snapshots and a journal on the host and decides when the run ends. |
| `metis-v2` | `harbor_metis:MetisV2` | Plain Claude Code plus two commands (`snapshot`, `snapshots`) and two subagents (`explorer`, `digger`). The model decides when it is done. |

## metis-v1

1. Claude Code works on the task until it stops.
2. The controller copies the deliverable folders to the host as a numbered snapshot.
3. A summarizer reads that session's transcript and adds a structured entry to the journal: what was tried, the scores reported, and whether each was held-out.
4. The controller stops when the time is up, when the model declines twice in a row, or at the cost cap. Otherwise it resumes the model with the time left and where the journal is.
5. After two sessions with no better held-out result, the next session starts a fresh conversation from the files and the journal.
6. If time runs out mid-session, the model gets one short turn to leave its best version in place.

The newest snapshot is graded. Snapshots live on the host, so a dead sandbox is graded from the last one.

## metis-v2

| Piece | What it does |
|---|---|
| `snapshot` | Saves a copy of the work and adds a structured entry to a YAML record. Prints the time left. |
| `snapshots` | Lists the saved versions. |
| `explorer` subagent | Works out why the results are where they are, tests the cheap causes, and proposes directions tied to them. |
| `digger` subagent | Works one direction through in its own copy, with a quick held-out check first, and reports against the starting version. |

A short note in Claude Code's system prompt tells the model these exist. See [`prompts/`](src/harbor_metis/v2/prompts).

## Run it

```bash
harbor run -p <task dir> -a harbor_metis:MetisV1 -m anthropic/claude-opus-5-5 \
  --ak deliverables=/app/method --ak time_budget_sec=72000

harbor run -p <task dir> -a harbor_metis:MetisV2 -m anthropic/claude-opus-5-5 \
  --ak deliverables=/app/method --ak time_budget_sec=72000
```

On Oddish, submit agent `claude-code` with the import path above and the same kwargs, so Oddish's Claude Code handling applies.

| Option | metis-v1 | metis-v2 |
|---|---|---|
| `deliverables` | required | required |
| `time_budget_sec` | required | optional (the commands then do not mention time) |
| `metis` | a YAML file or mapping that overrides [`v1/defaults.yaml`](src/harbor_metis/v1/defaults.yaml) | overrides [`v2/defaults.yaml`](src/harbor_metis/v2/defaults.yaml) |

In an override, a mapping is merged key by key and `null` removes a default mapping (for example `subagents: {digger: null}`). Every trial writes the settings and prompts it ran with to `agent/metis/resolved.json`.

## Layout

```
src/harbor_metis/
  common.py        options, settings layering, path checks, resolved.json
  v1/              agent.py (the controller), journal, sessions, snapshots,
                   settings, defaults.yaml, templates/
  v2/              agent.py, settings, defaults.yaml, prompts/,
                   tools/metis_tool.py (runs in the sandbox)
tests/             test_common.py, v1/, v2/
```

## Results so far

lcms task, Claude Opus 5.5, one trial each, so treat these as signals:

| Harness | Reward | Time | Cost |
|---|---|---|---|
| Plain Claude Code (two runs) | 0.00 and 0.29 | 1.8 h and 6.4 h | $14 and $66 |
| metis-v2 | 0.44 | 15.5 h | $50 |
| metis-v1 | 0.61 | 22.3 h | $94 |

The exact code behind the metis-v1 run is on the [`w-controller`](https://github.com/abundant-ai/metis/tree/w-controller) branch.

## Known limits

- Both tell the model the time left. Plain Claude Code does not, so that is part of what a comparison measures.
- Scores and the held-out flag in the journal and the record are the model's own report.
- metis-v2's subagents add cost. Compare runs at equal cost, not equal turns.
- Claude Code only.

## Develop

```bash
uv sync
uv run pytest -q
uv run ruff check src tests
```
