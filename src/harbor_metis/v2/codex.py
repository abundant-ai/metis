"""metis-v2 on OpenAI's Codex CLI (agent `metis-v2-codex`).

The commands, the note, the subagent prompts and the settings are metis-v2's
(agent.py). Only how they reach the coding agent differs:

- The note goes in as Codex's `developer_instructions`, with a short extra
  note (`codex_note`): Codex tells its model not to start subagents unless it
  is asked to, and it drops those still running when the model stops.
- Each subagent is a Codex agent role: a root-owned TOML file in the Metis
  folder, named by `agents.<name>.config_file`. A role file replaces the
  main agent's developer instructions for that subagent and inherits the
  rest, including the model, the provider and web search being off. Codex
  has a built-in role called `explorer`, which ours replaces.
- A role Codex cannot read is skipped with a warning in its JSON output, so
  `health()` looks for that warning.
- Tokens and cost are summed here from Codex's session files, because
  Harbor reports none at all if one subagent was stopped before its first
  reply. Prices are LiteLLM's base rates, as for metis-v1-codex.

Harbor's `resume` is declared unsupported. Older Harbors resume the newest
conversation, and after a run with subagents that can be a subagent's.
"""

import json
import re
import shlex
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any, override

from harbor_metis.base import MetisCodex
from harbor_metis.common import without_resume
from harbor_metis.safe_fs import read_inside
from harbor_metis.v1.codex_stream import USAGE_KEYS, estimate_codex_cost
from harbor_metis.v2.agent import V2Tools

# A role name is also a config key and a file name.
_ROLE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


# Newer models get another set of subagent tools, and with it a message that
# withdraws earlier requests to use subagents. This setting replaces that
# message. Codex ignores it for the other models.
_MODE_HINT = "features.multi_agent_v2.multi_agent_mode_hint_text"
_MODE_HINT_TEXT = (
    "You are asked to use the {names} subagents whenever they would help, as "
    "described in the notes above."
)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _events(lines: list[str]) -> Iterator[dict[str, Any]]:
    """The JSON objects among the lines. The sandbox can write to these
    files, so a line that is anything else is skipped."""
    for line in lines:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict):
            yield event


def toml_string(text: str) -> str:
    """A TOML basic string. JSON's escapes are a subset of TOML's, except
    that TOML has no surrogate pairs (so no ASCII-only output) and wants
    DEL escaped."""
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


def role_toml(name: str, agent: dict[str, Any]) -> str:
    """One subagent as a Codex agent role file."""
    fields = {
        "name": name,
        "description": agent["description"],
        "developer_instructions": agent["prompt"],
    }
    if "model" in agent:
        fields["model"] = agent["model"]
    return "".join(f"{key} = {toml_string(text)}\n" for key, text in fields.items())


class MetisV2Codex(V2Tools, MetisCodex):
    """metis-v2 on Codex."""

    capabilities = without_resume(MetisCodex.capabilities)

    @staticmethod
    @override
    def name() -> str:
        return "metis-v2-codex"

    def __init__(self, logs_dir: Path, *args: Any, **kwargs: Any):
        self._prepare(kwargs, "codex_note")
        for name, agent in self._agents.items():
            if not _ROLE_NAME.match(name):
                raise ValueError(
                    f"subagents.{name}: a Codex role name may only have letters, "
                    "digits, '-' and '_'"
                )
            if "tools" in agent:
                raise ValueError(
                    f"subagents.{name}.tools: Codex cannot limit a subagent's tools"
                )
        super().__init__(logs_dir, *args, **kwargs)
        # The trial's own Codex config may have developer instructions. The
        # command line flag replaces them, so they are put in front of the note.
        own = self._base_config.get("developer_instructions")
        if own:
            self._note = f"{own}\n\n{self._note}"
        self._save_resolved()

    def _role_path(self, name: str) -> str:
        return f"{self.layout.home}/role-{name}.toml"

    @override
    def extra_files(self) -> dict[str, str]:
        return {
            self._role_path(name): role_toml(name, agent)
            for name, agent in self._agents.items()
        }

    @override
    def extra_cli_flags(self) -> list[str]:
        settings = {"developer_instructions": self._note}
        if self._agents:
            names = " and ".join(f"`{name}`" for name in self._agents)
            settings[_MODE_HINT] = _MODE_HINT_TEXT.format(names=names)
        for name in self._agents:
            settings[f"agents.{name}.config_file"] = self._role_path(name)
        flags = []
        for key, value in settings.items():
            flags += ["-c", shlex.quote(f"{key}={toml_string(value)}")]
        return flags

    def _sessions(self) -> list[tuple[str | None, Counter | None]]:
        """Every conversation Codex saved, as (subagent role, token totals).
        The role is None for the main one. The totals are None when Codex was
        stopped before the conversation's first reply."""
        logs, found = Path(self.logs_dir), []
        for path in sorted((logs / "sessions").rglob("*.jsonl")):
            try:
                # The log folder may be shared with the sandbox: no links.
                data = read_inside(logs, path.relative_to(logs).as_posix())
            except OSError:
                continue
            role, usage = None, None
            for event in _events(data.decode(errors="replace").splitlines()):
                payload = _mapping(event.get("payload"))
                if event.get("type") == "session_meta":
                    source = _mapping(payload.get("source"))
                    spawn = _mapping(source.get("subagent")).get("thread_spawn")
                    if isinstance(spawn, dict):
                        role = str(spawn.get("agent_role") or "default")
                elif payload.get("type") == "token_count":
                    info = _mapping(payload.get("info"))
                    total = _mapping(info.get("total_token_usage"))
                    if total:  # a running total, so the last one counts
                        usage = Counter(
                            {
                                key: total[key]
                                for key in USAGE_KEYS
                                if isinstance(total.get(key), int)
                            }
                        )
            found.append((role, usage))
        return found

    def _usage(self) -> Counter:
        """Tokens of the main conversation and all subagents. Harbor's own
        total is empty when any one subagent has none."""
        return sum((usage for _, usage in self._sessions() if usage), Counter())

    @override
    def reported_tokens(self) -> dict[str, int] | None:
        usage = self._usage()
        if not usage:
            return None
        return {
            "input": usage["input_tokens"],
            "cache": usage["cached_input_tokens"],
            "output": usage["output_tokens"],
        }

    @override
    def reported_cost_usd(self) -> float | None:
        usage = self._usage()
        if not usage:
            return None
        return estimate_codex_cost(usage, self.options.pricing_model or self.model_name)

    @override
    def health(self) -> dict[str, Any]:
        """Codex warns in its JSON output about each role file it skips. The
        subagents it started are in its session files."""
        lines = self._stream_lines()
        if lines is None:
            return {"ok": False, "stream": "missing"}
        began, warnings = False, []
        for event in _events(lines):
            began = began or event.get("type") == "thread.started"
            item = _mapping(event.get("item"))
            message = str(item.get("message") or "")
            if (
                item.get("type") == "error"
                and "agent role" in message
                # Not a role file of the task's own. Some warnings name no file.
                and (f"{self.layout.home}/" in message or "/" not in message)
                and message not in warnings
            ):
                warnings.append(message)
        if not began:
            return {"ok": False, "stream": "no start event"}
        if warnings:
            self.logger.error(f"Codex skipped Metis subagents: {warnings}")
        return {
            "subagents_expected": sorted(self._agents),
            "subagents_started": dict(Counter(r for r, _ in self._sessions() if r)),
            "role_warnings": warnings,
            "ok": not warnings,
        }
