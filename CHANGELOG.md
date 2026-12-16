# Changelog

## 0.4.0

### Added

- metis-v2-codex (`harbor_metis:MetisV2Codex`): metis-v2 on OpenAI's Codex CLI. The note goes in as developer instructions, the subagents as Codex agent roles. A `codex_note` setting adds what Codex needs to be told about subagents.

### Changed

- metis-v2's engine-neutral part is `V2Tools`. metis-v2 on Claude Code behaves as before.

## 0.3.1

### Fixed

- metis-v1-codex: the journal writer runs with `--output-schema`, so its reply is valid JSON in the journal's shape. A preview run had one entry lost to a reply with a missing quote.

## 0.3.0

### Added

- metis-v1-codex (`harbor_metis:MetisV1Codex`): the metis-v1 controller on OpenAI's Codex CLI, through Harbor's Codex agent. Journal runs are `--ephemeral`. Cost comes from Codex's running token totals, counted once per conversation and priced at LiteLLM's base rates (`pricing_model` names the price for a private deployment). A resume that comes back as a new conversation is logged and followed by a fresh session.
- `MetisCodex` in `base.py`. Each Codex session runs through the next `run()` after Metis in the bases, so a platform's own Codex wrapper (such as a key forwarder) wraps every session.

### Changed

- The metis-v1 controller is engine-neutral (`V1Loop`). metis-v1 on Claude Code behaves as before.
- The run summary has `lost_conversations`, and each log row `conversation_lost`.

## 0.2.1

### Fixed

- metis-v1: the wrap-up turn gets only the time left before the hard stop, and journal entries are never written in wrap-up time, so the final snapshot fits in `finalize_reserve_sec`.
- metis-v1: sessions, snapshots and journal entries are numbered across the trial, so a second step no longer replaces the first step's snapshots.
- metis-v1: Harbor's `resume` and `load` are declared unsupported instead of being silently ignored.
- metis-v1: a `time_budget_sec` that leaves under 5 minutes of work is refused. Retry waits never run into the wrap-up time.
- Paths at `/` or under `/logs`, `/proc`, `/sys` or `/dev` are refused, and `sandbox_dir` may not be in a system folder.
- metis-v2: a file is hardlinked from the previous snapshot only if that saved copy still matches. Saved files are read-only, and hashes are of the saved copies. A failed `health.json` write is logged, not raised.

## 0.2.0

### Changed

- The `metis` option is a mapping only. Prompts and templates are package files or inline text. Nothing is read from the host by path.
- metis-v1 writes journal entries with a short Claude Code run in the sandbox, on the trial's key, with a timeout and its cost counted. The LiteLLM summarizer is gone.
- metis-v1 caps the total size of host snapshots (`max_total_snapshot_mb`).
- `host_dir` is one plain folder name in the trial folder, beside `agent/`. It is never mounted into the sandbox.
- The summary key `graded_from_host_copy` is now `host_copy_for_separate_verifier`.
- metis-v2 keeps its tool and config root-owned. `metis.health` always has `ok`.

### Fixed

- On mounted environments (Docker), the sandbox could plant links in the shared agent log folder and make the host read or write its own files. metis-v1 now keeps its host files in `<trial>/metis`, which is never mounted. Reads and writes in the shared folder refuse links (`safe_fs.py`). Snapshots drop links. Placing a snapshot for grading writes no links either.
- Cleanup after a cancelled run has time limits.
- Claude Code is stopped without `pkill`.
- A cancelled metis-v1 run still joins its rounds and writes its summary.

## 0.1.0

- First release: metis-v1 and metis-v2, working on both Oddish's and mainline Harbor.
