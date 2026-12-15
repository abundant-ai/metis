"""metis-v1-codex: the metis-v1 controller driving Codex instead of Claude Code.

Everything but the engine is metis-v1's (see agent.py): the clock, the
snapshots, the journal and the stop decision. What differs:

- Each session is one `codex exec` through Harbor's Codex agent. A resumed
  session is `codex exec resume`, which continues the conversation Codex
  left in `<agent logs>/sessions` (see MetisCodex in base.py).
- The journal writer runs with `--ephemeral`, so it leaves no conversation
  behind and the work conversation stays the one to continue. Codex has no
  read-only switch that works beside Harbor's sandbox bypass, so the writer
  is only told not to change files. It runs after the session's snapshot.
- Codex reports tokens, not dollars, so the cost is LiteLLM's price for the
  tokens in `turn.completed`. It is unknown (0) for a model LiteLLM does not
  price and for a session cut off before its turn ended, so `cost_cap_usd`
  is only as good as that.
- There is no compaction hook. Every resumed session's message already
  says where the journal is.
"""

import shlex
from typing import override

from harbor.environments.base import BaseEnvironment

from harbor_metis.base import MetisCodex
from harbor_metis.v1.agent import V1Loop, without_resume
from harbor_metis.v1.codex_stream import digest_codex, estimate_codex_cost, parse_codex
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


class MetisV1Codex(V1Loop, MetisCodex):
    """metis-v1 on Codex."""

    capabilities = without_resume(MetisCodex.capabilities)
    SUMMARIZER_FLAGS = ["--ephemeral"]

    @staticmethod
    @override
    def name() -> str:
        return "metis-v1-codex"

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
        return estimate_codex_cost(info.usage, self.model_name)

    @override
    async def _kill_agent(self, environment: BaseEnvironment) -> None:
        await self._run_kill_script(environment, KILL_CODEX, "Codex")
