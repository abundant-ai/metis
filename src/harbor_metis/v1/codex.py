"""metis-v1-codex: the metis-v1 controller driving Codex instead of Claude Code.

Everything but the engine is metis-v1's (see agent.py): the clock, the
snapshots, the journal and the stop decision. What differs:

- Each session is one `codex exec` through Harbor's Codex agent. A resumed
  session is `codex exec resume`, which continues the conversation Codex
  left in `<agent logs>/sessions` (see MetisCodex in base.py).
- The journal writer runs with `--ephemeral`, so it leaves no conversation
  behind and the work conversation stays the one to continue, and with
  `--output-schema`, so its reply is valid JSON in the journal's shape. Codex has no
  read-only switch that works beside Harbor's sandbox bypass, so the writer
  is only told not to change files. It runs after the session's snapshot.
- Codex reports tokens, not dollars. `turn.completed` holds the
  conversation's running total, so each session counts only the growth over
  the last total seen for its conversation. The cost is that usage at
  LiteLLM's base rates for `pricing_model` (default: the model name). It is
  unknown (0) for a model LiteLLM does not price and for a session cut off
  before its turn ended, so `cost_cap_usd` is only as good as that.
- Harbor keeps only the newest conversation's session files, so its token
  counts would cover that one only. Metis reports its own totals over every
  session and journal run instead.
- A resume whose conversation was not found starts a new conversation
  without an error. Codex reports the id it continued, so Metis sees this
  and makes the next session a fresh one.
- `compaction.window_tokens` becomes Codex's `model_auto_compact_token_limit`:
  the token count at which Codex compacts, not the window size. There is no
  compaction hook. Every resumed session's message already says where the
  journal is.
"""

import json
import shlex
from collections import Counter
from typing import Any, override

from harbor.environments.base import BaseEnvironment

from harbor_metis.base import MetisCodex
from harbor_metis.common import without_resume
from harbor_metis.v1.agent import V1Loop
from harbor_metis.v1.codex_stream import (
    digest_codex,
    estimate_codex_cost,
    parse_codex,
    usage_delta,
)
from harbor_metis.v1.sessions import SessionInfo

# Stops every `codex exec --json` in the sandbox without pkill. A process
# matches only when one of its own arguments is the codex executable (the
# npm launcher codex.js or the native binary it starts), another is exactly
# `exec` and another exactly `--json`, so shells that merely mention them
# are left alone, and this script never matches itself. Exits 1 if a process
# survived SIGKILL.
KILL_CODEX = r"""
sig=TERM
for attempt in 1 2 3; do
  found=
  for d in /proc/[0-9]*; do
    pid=${d#/proc/}
    [ "$pid" = "$$" ] && continue
    args=$(tr '\000' '\n' < "$d/cmdline" 2>/dev/null) || continue
    is_codex=; has_exec=; has_json=
    while IFS= read -r arg; do
      [ "$arg" = "exec" ] && has_exec=1
      [ "$arg" = "--json" ] && has_json=1
      case "$arg" in
        codex|*/codex|*/codex.js) is_codex=1 ;;
      esac
    done <<EOF
$args
EOF
    if [ -n "$is_codex" ] && [ -n "$has_exec" ] && [ -n "$has_json" ]; then
      kill -$sig "$pid" 2>/dev/null && found=1
    fi
  done
  [ -z "$found" ] && exit 0
  sleep 3
  sig=KILL
done
exit 1
"""


def _nullable(schema: dict) -> dict:
    return {"anyOf": [schema, {"type": "null"}]}


# The journal writer's reply (journal.Summary) as a strict JSON schema, the
# form `codex exec --output-schema` needs: every property required, nothing
# else allowed, optional values nullable.
SUMMARY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["tried", "untried_ideas", "improved"],
    "properties": {
        "tried": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["what", "status", "result", "evidence"],
                "properties": {
                    "what": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["kept", "dropped", "failed", "unknown"],
                    },
                    "result": _nullable(
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["metric", "value", "held_out", "source"],
                            "properties": {
                                "metric": {"type": "string"},
                                "value": {"type": "number"},
                                "held_out": {"type": ["boolean", "null"]},
                                "source": _nullable(
                                    {
                                        "type": "object",
                                        "additionalProperties": False,
                                        "required": ["transcript_line"],
                                        "properties": {
                                            "transcript_line": {
                                                "type": ["integer", "null"]
                                            }
                                        },
                                    }
                                ),
                            },
                        }
                    ),
                    "evidence": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "untried_ideas": {"type": "array", "items": {"type": "string"}},
        "improved": {"type": ["boolean", "null"]},
    },
}


class MetisV1Codex(V1Loop, MetisCodex):
    """metis-v1 on Codex."""

    capabilities = without_resume(MetisCodex.capabilities)
    SUMMARIZER_FLAGS = ["--ephemeral"]
    SUMMARIZER_NOTE = " Do not change any file."
    RESUME_KEEPS_ID = True

    @staticmethod
    @override
    def name() -> str:
        return "metis-v1-codex"

    def __init__(self, *args: Any, **kwargs: Any):
        # The last running total seen per conversation, and the run's tokens.
        self._usage_seen: dict[str, Counter] = {}
        self._tokens: Counter = Counter()
        super().__init__(*args, **kwargs)

    @property
    def _schema_path(self) -> str:
        return f"{self._sandbox_dir}/summary.schema.json"

    @override
    async def _setup_engine(self, environment: BaseEnvironment) -> None:
        await self._put_text(
            environment,
            "summary.schema.json",
            json.dumps(SUMMARY_SCHEMA, indent=2),
            self._schema_path,
        )

    @override
    def _summarizer_flags(self) -> list[str]:
        return [
            *self.SUMMARIZER_FLAGS,
            "--output-schema",
            shlex.quote(self._schema_path),
        ]

    @override
    def _configure_compaction(self, window_tokens: int | None) -> None:
        # Codex knows its models' windows. Only an explicit setting is passed.
        self._compaction_flags = (
            ["-c", shlex.quote(f"model_auto_compact_token_limit={int(window_tokens)}")]
            if window_tokens
            else []
        )

    @override
    def extra_cli_flags(self) -> list[str]:
        return [*super().extra_cli_flags(), *self._compaction_flags]

    @override
    def _parse(self, lines: list[str]) -> SessionInfo:
        return parse_codex(lines, self.model_name)

    @override
    def _digest(self, lines: list[str], first_line: int, max_chars: int) -> str:
        return digest_codex(lines, first_line, max_chars)

    @override
    def _estimate_cost(self, info: SessionInfo) -> float | None:
        """Price the session's new usage, and add it to the run's tokens."""
        if not any(info.usage.values()):
            return None
        key = info.session_id or f"no-id-{len(self._usage_seen)}"
        new = usage_delta(info.usage, self._usage_seen.get(key))
        self._usage_seen[key] = Counter(info.usage)
        self._tokens.update(new)
        return estimate_codex_cost(new, self.options.pricing_model or self.model_name)

    @override
    def reported_tokens(self) -> dict[str, int] | None:
        if not self._tokens:
            return None
        return {
            "input": self._tokens["input_tokens"],
            "cache": self._tokens["cached_input_tokens"],
            "output": self._tokens["output_tokens"],
        }

    @override
    async def _kill_agent(self, environment: BaseEnvironment) -> None:
        await self._run_kill_script(environment, KILL_CODEX, "Codex")
