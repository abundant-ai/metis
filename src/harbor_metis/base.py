"""The only place Metis touches Harbor.

Harbor's Claude Code agent differs between versions: Oddish's workers run one
Harbor, local runs have used another. They build the Claude Code command line
differently (only one has `_build_claude_command`), one appends to
claude-code.txt on a resumed run while the other overwrites it, and they name
the conversation to resume differently. Metis therefore uses only what every
supported version has:

- `options_model`, for Metis's own options,
- `build_cli_flags()`, for extra Claude Code flags,
- `configure()`, `run()` with the `_resume` flag, `render_instruction()`,
- `populate_context_post_run()`, for what Metis reports with the trial.

Both agents subclass MetisClaudeCode. Nothing else in Metis imports from
Harbor's agent internals.
"""

import json
from importlib import metadata
from typing import Any, override

from harbor.agents.installed.claude_code import ClaudeCode
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from harbor_metis.common import MetisOptions

# Where Harbor tees Claude Code's stream-json output, under the agent log dir.
STREAM_FILE = "claude-code.txt"


def harbor_build() -> dict[str, Any]:
    """The installed Harbor's version and, when installed from git, commit."""
    info: dict[str, Any] = {}
    try:
        info["version"] = metadata.version("harbor")
        direct = metadata.distribution("harbor").read_text("direct_url.json")
        if direct:
            vcs = json.loads(direct).get("vcs_info") or {}
            info["commit"] = vcs.get("commit_id")
    except Exception:
        pass
    return info


def init_event(lines: list[str]) -> dict[str, Any] | None:
    """The main session's `system/init` event from stream-json lines (not a
    subagent's, which carries a parent_tool_use_id)."""
    for line in lines:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(event, dict)
            and event.get("type") == "system"
            and event.get("subtype") == "init"
            and not event.get("parent_tool_use_id")
        ):
            return event
    return None


class MetisClaudeCode(ClaudeCode):
    """Harbor's Claude Code agent, reached only through stable hooks."""

    options_model = MetisOptions
    options: MetisOptions

    # ------------------------------------------------------------ for agents

    def extra_cli_flags(self) -> list[str]:
        """Already shell-quoted flags to add to every Claude Code run."""
        return []

    def metis_report(self) -> dict[str, Any]:
        """What the agent adds to the trial's metadata under `metis`."""
        return {}

    def reported_cost_usd(self) -> float | None:
        """The run's cost, when the agent knows it better than Harbor does."""
        return None

    @property
    def sandbox_stream(self) -> str:
        """Claude Code's stream-json output in the sandbox."""
        return (self.environment_logs_dir / STREAM_FILE).as_posix()

    async def run_claude_code(
        self,
        prompt: str,
        environment: BaseEnvironment,
        context: AgentContext,
        *,
        resume_session: str | None = None,
        templated: bool = True,
    ) -> None:
        """One Claude Code run through Harbor's own run(), so auth, env,
        network policy and logging stay Harbor's.

        `resume_session` continues that conversation instead of starting a
        new one. Some Harbor versions resume it by id, others continue the
        most recent one, which is the same conversation here because runs
        are strictly one after another. `templated=False` skips Harbor's
        prompt template, which belongs to the task prompt only.
        """
        template = self._prompt_template_path
        if not templated:
            self._prompt_template_path = None
        self._resume = resume_session is not None
        self._resume_session_id = (
            resume_session  # read by Harbor versions that resume by id
        )
        try:
            await ClaudeCode.run(self, prompt, environment, context)
        finally:
            self._resume = False
            self._prompt_template_path = template

    # ------------------------------------------------------- Harbor's hooks

    @override
    def build_cli_flags(self) -> str:
        parts = [super().build_cli_flags(), *self.extra_cli_flags()]
        return " ".join(part for part in parts if part)

    @override
    def populate_context_post_run(self, context: AgentContext) -> None:
        """Harbor fills tokens, cost and the trajectory only into an empty
        context, so Metis adds its part after that."""
        super().populate_context_post_run(context)
        cost = self.reported_cost_usd()
        if cost is not None:
            context.cost_usd = cost
        report = self.metis_report()
        if report:
            context.metadata = {**(context.metadata or {}), "metis": report}
