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

- On mounted environments (Docker), the sandbox could plant links in the shared agent log folder and make the host read or write its own files. metis-v1 now keeps its host files in `<trial>/metis`, which is never mounted. Reads and writes in the shared folder refuse links (`safe_fs.py`). Snapshots drop links. Placing a snapshot for grading writes no links either.
- Cleanup after a cancelled run has time limits.
- Claude Code is stopped without `pkill`.
- A cancelled metis-v1 run still joins its rounds and writes its summary.

## 0.1.0

- First release: metis-v1 and metis-v2, working on both Oddish's and mainline Harbor.
