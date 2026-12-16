# Metis

Harnesses for long research tasks, as [Harbor](https://github.com/abundant-ai/harbor-mainline) agents. All keep the task prompt unchanged.

| Agent | Import path | Idea |
|---|---|---|
| `metis-v1` | `harbor_metis:MetisV1` | A controller outside the sandbox runs Claude Code in a loop. It keeps snapshots and a journal on the host and decides when the run ends. |
| `metis-v1-codex` | `harbor_metis:MetisV1Codex` | The metis-v1 controller running OpenAI's Codex instead of Claude Code. |
| `metis-v2` | `harbor_metis:MetisV2` | Plain Claude Code plus two commands (`snapshot`, `snapshots`) and two subagents (`explorer`, `digger`). The model decides when it is done. |
| `metis-v2-codex` | `harbor_metis:MetisV2Codex` | metis-v2 on plain Codex. |

## metis-v1

1. Claude Code works on the task until it stops.
2. The controller copies the deliverable folders to the host as a numbered snapshot.
3. A short Claude Code run in the sandbox reads that session's transcript and writes a structured journal entry: what was tried, the scores reported, and whether each was held-out. It uses the trial's own key and route, has its own timeout, and its cost is counted. It runs without saving a session and with only the Read tool, so it never joins the work conversation.
4. The controller stops when the time is up, when the model declines twice in a row, at the cost cap (checked between sessions), when failures run out of retries, or when the sandbox dies. Otherwise it resumes the model with the time left and where the journal is.

   Journal entries are written only in working time. The wrap-up turn gets the time left before the hard stop, so the final snapshot always fits in `finalize_reserve_sec`. A budget must leave at least 5 minutes of work after `wrap_up_sec` and `finalize_reserve_sec`. Sessions, snapshots and journal entries are numbered across the whole trial, so a second step never replaces the first. Harbor's `resume` and `load` are declared unsupported, since the controller runs its own conversations.
5. After two sessions with no better held-out result, the next session starts a fresh conversation from the files and the journal.
6. If time runs out mid-session, the model gets one short turn to leave its best version in place.

The deliverable in the sandbox is graded. Snapshots, the journal and the run log live on the host in `<trial>/metis`, beside `agent/`. Harbor never mounts that folder into the sandbox. The oldest snapshots are removed past `max_total_snapshot_mb`. If the sandbox died, the newest snapshot is copied to the trial's artifacts, for a verifier that runs in its own environment.

### metis-v1-codex

The same controller, snapshots, journal and stop rules, with Codex as the engine. Each session is one `codex exec` and a resumed one is `codex exec resume`. What differs from Claude Code:

- The journal writer runs with `--ephemeral`, so it leaves no conversation behind. Codex cannot be made read-only beside Harbor's sandbox bypass, so the writer is told not to change files. It runs after the session's snapshot.
- Codex reports tokens, not dollars, and its token counts are a running total per conversation. Metis counts each conversation's growth once and prices it at LiteLLM's base rates. Set `pricing_model` when the model name is a private deployment LiteLLM does not know. The cost cap is only as good as that price.
- Harbor keeps only the newest conversation's files, so Metis reports its own token totals over every session.
- If a resume comes back as a new conversation, Metis logs it and starts the next session fresh.
- `compaction.window_tokens` sets Codex's `model_auto_compact_token_limit`, the point where it compacts. There is no compaction hook.

On Oddish, submit agent `codex` with import path `harbor_metis:MetisV1Codex` and an OpenAI model. Oddish runs it on its own Codex wrapper, so the OpenAI key stays outside the sandbox as for stock Codex.

## metis-v2

| Piece | What it does |
|---|---|
| `snapshot` | Saves a copy of the work and adds a structured entry to a YAML record. Prints the time left. |
| `snapshots` | Lists the saved versions. |
| `explorer` subagent | Works out why the results are where they are, tests the cheap causes, and proposes directions tied to them. |
| `digger` subagent | Works one direction through in its own copy, with a quick held-out check first, and reports against the starting version. |

A short note in Claude Code's system prompt tells the model these exist. See [`prompts/`](src/harbor_metis/v2/prompts).

### metis-v2-codex

The same commands, note, subagent prompts and settings on one plain `codex exec`. What differs from Claude Code:

- The note is passed as Codex's `developer_instructions`. Codex tells its model not to start subagents unless asked, and drops the ones still running when the model stops. A short extra note (`codex_note`) therefore asks for them and says to wait for their reports.
- Each subagent is a Codex agent role, a root-owned file in the Metis folder. Codex cannot limit a role's tools, so `tools` must stay `null`.
- `metis.health` reports roles Codex refused and how many subagents of each role were started.
- Metis sums tokens over the main conversation and every subagent, and prices them at LiteLLM's base rates (or `pricing_model`'s). Harbor's own total is empty when one subagent was stopped before its first reply.
- Harbor's `resume` and `load` are declared unsupported. Some Harbor versions resume the newest conversation, which can be a subagent's.
- There is no controller, so the run ends when the model stops, however much time is left.

## Run it

```bash
harbor run -p <task dir> -a harbor_metis:MetisV1 -m anthropic/claude-opus-5-5 \
  --ak deliverables=/app/method --ak time_budget_sec=72000

harbor run -p <task dir> -a harbor_metis:MetisV2 -m anthropic/claude-opus-5-5 \
  --ak deliverables=/app/method --ak time_budget_sec=72000
```

On Oddish, submit agent `claude-code` with the import path above (agent `codex` for `MetisV1Codex` and `MetisV2Codex`, with an OpenAI model). Oddish registers the Claude classes as Claude Code, so its key, network and redaction handling apply. It fills `deliverables` from the task's artifacts and `time_budget_sec` from the agent timeout if they are not given.

| Option | metis-v1 | metis-v2 |
|---|---|---|
| `deliverables` | required | required |
| `time_budget_sec` | required | optional (the commands then do not mention time) |
| `metis` | a mapping that overrides [`v1/defaults.yaml`](src/harbor_metis/v1/defaults.yaml) | a mapping that overrides [`v2/defaults.yaml`](src/harbor_metis/v2/defaults.yaml) |

Settings are never read from files on the machine running Harbor. A prompt or template value is either a file inside this package (such as `templates/continue.md`) or the text itself. In an override, a mapping is merged key by key and `null` removes a default mapping (for example `subagents: {digger: null}`). Every trial writes the settings and prompts it ran with to `agent/metis/resolved.json`.

## Layout

```
src/harbor_metis/
  base.py          the only place Metis touches Harbor (see below): the
                   Claude Code and Codex bases
  common.py        options, settings layering, path checks, resolved.json
  v1/              agent.py (the controller and metis-v1), codex.py and
                   codex_stream.py (metis-v1-codex), journal, sessions,
                   snapshots, settings, defaults.yaml, templates/
  v2/              agent.py, codex.py (metis-v2-codex), settings, defaults.yaml, prompts/,
                   tools/metis_tool.py (runs in the sandbox)
tests/             test_common.py, test_harbor.py, v1/, v2/
```

## Harbor versions

Oddish's workers and local runs have used different Harbor versions, and their Claude Code agents differ inside: how the command line is built, whether `claude-code.txt` is appended to or overwritten on a resumed run, and how the conversation to resume is named. Metis uses only what every supported version has (see [`base.py`](src/harbor_metis/base.py)):

- extra Claude Code flags go through `build_cli_flags()`, and the few private Harbor attributes Metis sets are listed in `HARBOR_PRIVATE_ATTRIBUTES` and checked by a test,
- metis-v1 moves each round's output into its own file (`agent/metis/rounds/NNN.jsonl`) and joins them back into `claude-code.txt` at the end, so it never depends on append or overwrite,
- metis-v1 tracks the conversation to resume itself,
- a round with no readable output counts as unknown, not as a model that did nothing,
- Claude Code is stopped by a `/proc` scan, not `pkill`, which slim images lack,
- on Docker the agent log folder is shared with the sandbox, so every host read or write there goes through `safe_fs.py`, which refuses links, and links in snapshots are dropped,
- if Harbor cancels the run, metis-v1 still joins the rounds and writes its summary,
- metis-v2 checks after the run that its subagents reached the coding agent and reports it as `metis.health`,
- Harbor's Codex agent resumes `--last` on one version and by id on the other. metis-v1-codex leaves no journal conversations in `agent/sessions` (those runs are `--ephemeral`), so both continue the same one. If the model started a Codex subagent itself, `--last` can pick that one, which Metis sees by its id and answers with a fresh session,
- every trial records the Harbor build in `agent/metis/resolved.json`.

The tests run against both Harbor versions in CI. `tests/test_harbor.py` checks the flags in the command Harbor's own `run()` sends.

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
- metis-v2 runs on Claude Code only.

## Develop

```bash
uv sync
uv run pytest -q
uv run ruff check src tests
```
