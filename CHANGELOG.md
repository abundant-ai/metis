# Changelog

## 0.2.0

### Changed

- The `metis` option is a mapping only. Prompts and templates are package files or inline text. Nothing is read from the host by path.
- metis-v1 writes journal entries with a short Claude Code run in the sandbox, on the trial's key, with a timeout and its cost counted. The LiteLLM summarizer is gone.
- metis-v1 caps the total size of host snapshots (`max_total_snapshot_mb`).
- `host_dir` must be a relative path inside the agent log folder.
- The summary key `graded_from_host_copy` is now `host_copy_for_separate_verifier`.
- metis-v2 keeps its tool and config root-owned. `metis.health` always has `ok`.

### Fixed

- Claude Code is stopped without `pkill`.
- A cancelled metis-v1 run still joins its rounds and writes its summary.

## 0.1.0

- First release: metis-v1 and metis-v2, working on both Oddish's and mainline Harbor.
