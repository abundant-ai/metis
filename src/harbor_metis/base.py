"""The only place Metis touches Harbor.

Metis runs on Harbor's Claude Code agent (MetisClaudeCode) or on its Codex
agent (MetisCodex). Both give the agents the same few calls: `run_agent()`
for one run of the coding agent, `sandbox_stream` for the file Harbor tees
its JSON output to, and the reporting hooks in MetisHooks.

Harbor's Claude Code agent differs between versions: Oddish's workers run one
Harbor, local runs have used another. They build the Claude Code command line
differently (only one has `_build_claude_command`), one appends to
claude-code.txt on a resumed run while the other overwrites it, and they name
the conversation to resume differently. Harbor's Codex agent resumes with
`codex exec resume --last` on the Oddish Harbor and by an id it keeps in
`_loaded_session_id` on newer ones. Metis therefore uses only what every
supported version has:

- `options_model`, for Metis's own options,
- `build_cli_flags()`, for extra flags,
- `configure()`, `run()`, `render_instruction()`, `exec_as_agent()`,
- `populate_context_post_run()`, for what Metis reports with the trial.

It also sets a few private attributes, listed in HARBOR_PRIVATE_ATTRIBUTES
and HARBOR_CODEX_PRIVATE_ATTRIBUTES. tests/test_harbor.py checks that each
still exists and still has the effect Metis relies on, so a Harbor upgrade
that changes one fails the tests rather than a trial.

Nothing else in Metis touches Harbor's agent internals.
"""

import json
from importlib import metadata
from typing import Any

from harbor.agents.installed.claude_code import ClaudeCode
from harbor.agents.installed.codex import Codex
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from harbor_metis.common import MetisCodexOptions, MetisOptions

# Where Harbor tees Claude Code's stream-json output, under the agent log dir.
STREAM_FILE = "claude-code.txt"
# Where Harbor tees `codex exec --json` output, under the agent log dir.
CODEX_STREAM_FILE = "codex.txt"

# Private ClaudeCode attributes Metis sets, and why. Every supported Harbor
# has these.
HARBOR_PRIVATE_ATTRIBUTES = {
    "_resume": "run() continues the latest conversation when it is true",
    "_prompt_template_path": "run() renders the prompt through it when set",
    "_resolved_env_vars": "env passed to every Claude Code run",
}
# Set only on Harbor versions that have it: run() resumes this exact id.
# Versions without it continue the latest conversation, which is the same one
# here because runs are strictly one after another.
HARBOR_OPTIONAL_RESUME_ID = "_resume_session_id"

# The same for Harbor's Codex agent. Every supported Harbor has these.
HARBOR_CODEX_PRIVATE_ATTRIBUTES = {
    "_resume": "run() runs `codex exec resume` when it is true",
    "_base_config": "the trial's own Codex config, read for its instructions",
    "_prompt_template_path": "run() renders the prompt through it when set",
}
# Set only on Harbor versions that have it: `codex exec resume <id>`. Older
# versions resume `--last`: the newest conversation in the session files
# Harbor copies back from `<agent logs>/sessions`.
HARBOR_CODEX_OPTIONAL_RESUME_ID = "_loaded_session_id"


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


class MetisHooks:
    """What every Metis base adds to its Harbor agent: extra CLI flags, and
    the cost and report Metis writes after Harbor's own. It comes before the
    Harbor agent in the bases, so these methods override the agent's."""

    STREAM_FILE = STREAM_FILE
    _one_off_flags: list[str]

    # ------------------------------------------------------------ for agents

    def extra_cli_flags(self) -> list[str]:
        """Already shell-quoted flags to add to every run."""
        return []

    def metis_report(self) -> dict[str, Any]:
        """What the agent adds to the trial's metadata under `metis`."""
        return {}

    def reported_cost_usd(self) -> float | None:
        """The run's cost, when the agent knows it better than Harbor does."""
        return None

    def reported_tokens(self) -> dict[str, int] | None:
        """The run's token counts (`input`, `cache`, `output`), when the agent
        knows them better than Harbor does."""
        return None

    @property
    def sandbox_stream(self) -> str:
        """The coding agent's JSON output in the sandbox."""
        logs = self.environment_logs_dir  # type: ignore[attr-defined]
        return (logs / self.STREAM_FILE).as_posix()

    # ------------------------------------------------------- Harbor's hooks

    def build_cli_flags(self) -> str:
        parts = [
            super().build_cli_flags(),  # type: ignore[misc]
            *self.extra_cli_flags(),
            *self._one_off_flags,
        ]
        return " ".join(part for part in parts if part)

    def populate_context_post_run(self, context: AgentContext) -> None:
        """Harbor fills tokens, cost and the trajectory only into an empty
        context, so Metis adds its part after that."""
        super().populate_context_post_run(context)  # type: ignore[misc]
        cost = self.reported_cost_usd()
        if cost is not None:
            context.cost_usd = cost
        tokens = self.reported_tokens()
        if tokens is not None:
            context.n_input_tokens = tokens["input"]
            context.n_cache_tokens = tokens["cache"]
            context.n_output_tokens = tokens["output"]
        report = self.metis_report()
        if report:
            context.metadata = {**(context.metadata or {}), "metis": report}


class MetisClaudeCode(MetisHooks, ClaudeCode):
    """Harbor's Claude Code agent, reached only through stable hooks."""

    STREAM_FILE = STREAM_FILE
    options_model = MetisOptions
    options: MetisOptions

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._resumes_by_id = hasattr(self, HARBOR_OPTIONAL_RESUME_ID)
        self._one_off_flags: list[str] = []

    def set_claude_env(self, name: str, value: str) -> None:
        """An environment variable for every Claude Code run, unless the
        trial already sets it."""
        self._resolved_env_vars.setdefault(name, value)

    async def run_agent(self, *args: Any, **kwargs: Any) -> None:
        """One run of the coding agent (see run_claude_code)."""
        await self.run_claude_code(*args, **kwargs)

    async def run_claude_code(
        self,
        prompt: str,
        environment: BaseEnvironment,
        context: AgentContext,
        *,
        resume_session: str | None = None,
        templated: bool = True,
        one_off_flags: list[str] | None = None,
    ) -> None:
        """One Claude Code run through Harbor's own run(), so auth, env,
        network policy and logging stay Harbor's.

        `resume_session` continues that conversation instead of starting a
        new one. Some Harbor versions resume it by id, others continue the
        most recent one, which is the same conversation here because runs
        are strictly one after another. `templated=False` skips Harbor's
        prompt template, which belongs to the task prompt only.
        `one_off_flags` (already shell-quoted) apply to this run only.
        """
        template = self._prompt_template_path
        self._one_off_flags = list(one_off_flags or [])
        if not templated:
            self._prompt_template_path = None
        self._resume = resume_session is not None
        if self._resumes_by_id:
            setattr(self, HARBOR_OPTIONAL_RESUME_ID, resume_session)
        try:
            await ClaudeCode.run(self, prompt, environment, context)
        finally:
            self._resume = False
            self._prompt_template_path = template
            self._one_off_flags = []


class MetisCodex(MetisHooks, Codex):
    """Harbor's Codex agent, reached only through stable hooks."""

    STREAM_FILE = CODEX_STREAM_FILE
    options_model = MetisCodexOptions
    options: MetisCodexOptions

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._resumes_by_id = hasattr(self, HARBOR_CODEX_OPTIONAL_RESUME_ID)
        self._one_off_flags: list[str] = []

    async def run_agent(self, *args: Any, **kwargs: Any) -> None:
        """One run of the coding agent (see run_codex)."""
        await self.run_codex(*args, **kwargs)

    async def run_codex(
        self,
        prompt: str,
        environment: BaseEnvironment,
        context: AgentContext,
        *,
        resume_session: str | None = None,
        templated: bool = True,
        one_off_flags: list[str] | None = None,
    ) -> None:
        """One `codex exec` through Harbor's own run(), so auth, env, network
        policy and logging stay Harbor's. The arguments mean what they mean
        for `MetisClaudeCode.run_claude_code`.

        Harbor copies Codex's session files to `<agent logs>/sessions` after
        each run, replacing what was there, and copies them back before a
        resume. A run that must leave the conversation to continue in place
        passes `--ephemeral`, which writes no session files at all.

        A platform may put its own Codex wrapper after MetisCodex in the
        bases (as Oddish does, to keep the API key outside the sandbox). Each
        session then runs through that wrapper's run().
        """
        template = self._prompt_template_path
        self._one_off_flags = list(one_off_flags or [])
        if not templated:
            self._prompt_template_path = None
        self._resume = resume_session is not None
        if self._resumes_by_id:
            setattr(self, HARBOR_CODEX_OPTIONAL_RESUME_ID, resume_session)
        try:
            # The next run() after Metis's own classes: Harbor's Codex, or a
            # wrapper a platform puts between them (Oddish's key forwarder).
            await super().run(prompt, environment, context)
        finally:
            self._resume = False
            if self._resumes_by_id:
                setattr(self, HARBOR_CODEX_OPTIONAL_RESUME_ID, None)
            self._prompt_template_path = template
            self._one_off_flags = []
