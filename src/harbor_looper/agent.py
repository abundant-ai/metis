"""Looper: plain Claude Code plus two commands and two subagents.

- `snapshot` saves the current work and adds a structured entry to a record.
- `snapshots` lists the record.
- `explorer` proposes different directions after reading the work so far.
- `digger` works one direction through in its own copy.

The agent learns about them from a short note added to Claude Code's system
prompt. The task prompt is not changed, and there is no controller: the run
starts and ends exactly as plain Claude Code does.

How it plugs into Harbor (all through documented hooks, no state is changed
after construction):
- the system note goes in as the `append_system_prompt` option, so Harbor
  keeps it when it rebuilds options (for example on a network policy change),
- `configure()` installs the tool once per trial, so a retry or a resumed
  run does not reset the clock,
- `_build_claude_command()` adds the `--agents` flag.
"""

import json
import shlex
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from string import Template
from typing import Any, override

from harbor.agents.installed.claude_code import ClaudeCode, ClaudeCodeOptions
from harbor.environments.base import BaseEnvironment
from harbor.models.trial.paths import EnvironmentPaths
from pydantic import Field

from harbor_looper.settings import PACKAGE_DIR, Settings, load_settings

TOOL_NAMES = ("snapshot", "snapshots")
# The system note and the subagents travel on the command line. Sandbox
# providers cap one exec at about 64 KiB, so fail early well below that.
MAX_PROMPT_BYTES = 32_000


@dataclass(frozen=True)
class Layout:
    """Every sandbox path Looper uses, in one place."""

    deliverables: tuple[str, ...]
    home: str
    bin_dir: str
    record_dir: str
    transcript: str

    @property
    def tool(self) -> str:
        return f"{self.home}/looper_tool.py"

    @property
    def config(self) -> str:
        return f"{self.home}/config.json"

    @property
    def snapshots_dir(self) -> str:
        return f"{self.home}/snapshots"

    @property
    def work_dir(self) -> str:
        return f"{self.home}/work"

    @property
    def record(self) -> str:
        return f"{self.record_dir}/snapshots.yaml"

    def prompt_fields(self) -> dict[str, str]:
        """The `$name` placeholders prompt files may use."""
        copies = " && ".join(
            f"cp -a {shlex.quote(p)} {self.work_dir}/<name>/" for p in self.deliverables
        )
        return {
            "deliverables": ", ".join(self.deliverables),
            "snapshots_dir": self.snapshots_dir,
            "record_path": self.record,
            "transcript_path": self.transcript,
            "work_dir": self.work_dir,
            "copy_commands": f"mkdir -p {self.work_dir}/<name> && {copies}",
        }

    def tool_config(self, time_budget_sec: float | None) -> dict[str, Any]:
        return {
            "paths": list(self.deliverables),
            "snapshots_dir": self.snapshots_dir,
            "work_dir": self.work_dir,
            "record_dir": self.record_dir,
            "time_budget_sec": time_budget_sec,
        }


def make_layout(settings: Settings, environment_logs_dir: Any) -> Layout:
    logs = str(environment_logs_dir).rstrip("/")
    return Layout(
        deliverables=tuple(settings.paths.deliverables),
        home=settings.paths.sandbox_dir.rstrip("/"),
        bin_dir=settings.paths.bin_dir.rstrip("/"),
        # Under the agent's log folder, so Harbor collects the record itself.
        record_dir=f"{logs}/looper",
        transcript=f"{logs}/claude-code.txt",
    )


def render(settings: Settings, prompt_file: str, layout: Layout) -> str:
    """A prompt file with its `$name` placeholders filled in. Unknown
    placeholders and other `$` or `{` text are left as they are."""
    return Template(settings.read(prompt_file)).safe_substitute(layout.prompt_fields())


def build_agents(settings: Settings, layout: Layout) -> dict[str, dict[str, Any]]:
    """The subagents in the shape Claude Code's --agents flag takes."""
    agents: dict[str, dict[str, Any]] = {}
    for name, spec in settings.subagents.items():
        agent: dict[str, Any] = {
            "description": spec.description,
            "prompt": render(settings, spec.prompt, layout),
        }
        if spec.tools is not None:
            agent["tools"] = spec.tools
        if spec.model is not None:
            agent["model"] = spec.model
        agents[name] = agent
    return agents


class LooperOptions(ClaudeCodeOptions):
    """Claude Code's options plus Looper's own (see defaults.yaml)."""

    looper: str | dict[str, Any] | None = Field(
        default=None, description="Looper settings: a YAML file path or a mapping."
    )
    time_budget_sec: float | None = Field(
        default=None, description="Total time the agent has, in seconds."
    )
    deliverables: str | list[str] | None = Field(
        default=None, description="Sandbox folders to snapshot, comma-separated."
    )


class Looper(ClaudeCode):
    options_model = LooperOptions
    options: LooperOptions

    @staticmethod
    @override
    def name() -> str:
        return "looper"

    def __init__(self, logs_dir: Path, *args: Any, **kwargs: Any):
        settings = load_settings(
            kwargs.get("looper"),
            time_budget_sec=kwargs.get("time_budget_sec"),
            deliverables=kwargs.get("deliverables"),
        )
        layout = make_layout(
            settings, kwargs.get("environment_logs_dir") or EnvironmentPaths.agent_dir
        )
        note = render(settings, settings.system_note, layout)
        agents = build_agents(settings, layout)
        size = len(note.encode()) + len(json.dumps(agents).encode())
        if size > MAX_PROMPT_BYTES:
            raise ValueError(
                f"Looper's system note and subagent prompts are {size} bytes, over "
                f"the {MAX_PROMPT_BYTES} that fit on a command line"
            )
        # Passed as an option, not set afterwards: Harbor rebuilds options
        # from these kwargs and would drop anything changed later.
        own = kwargs.get("append_system_prompt")
        kwargs["append_system_prompt"] = f"{own}\n\n{note}" if own else note
        super().__init__(logs_dir, *args, **kwargs)
        self.looper, self.layout, self._agents = settings, layout, agents
        self._save_resolved(note)

    def _save_resolved(self, note: str) -> None:
        """Keep what this trial actually ran with next to its logs."""
        try:
            version = metadata.version("harbor-looper")
        except metadata.PackageNotFoundError:
            version = "unknown"
        folder = Path(self.logs_dir) / "looper"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "resolved.json").write_text(
            json.dumps(
                {
                    "looper_version": version,
                    "settings": self.looper.model_dump(),
                    "system_note": note,
                    "subagents": self._agents,
                },
                indent=2,
            )
        )

    @override
    def _build_claude_command(self, escaped_instruction: str, extra_flags: str) -> str:
        if self._agents:
            extra_flags = (
                f"--agents {shlex.quote(json.dumps(self._agents))} {extra_flags}"
            )
        return super()._build_claude_command(escaped_instruction, extra_flags)

    def install_script(self) -> str:
        """The root shell script that puts the commands on the PATH and stamps
        the start time. It refuses to replace a command the image already has."""
        lay = self.layout
        tool, bin_dir = shlex.quote(lay.tool), shlex.quote(lay.bin_dir)
        lines = [
            "set -e",
            "command -v python3 >/dev/null 2>&1 || "
            "{ echo 'Looper needs python3 in the task image' >&2; exit 41; }",
            f"chmod 755 {tool}",
            f"mkdir -p {bin_dir}",
        ]
        for name in TOOL_NAMES:
            link = f"{bin_dir}/{name}"
            lines += [
                f'if [ -e {link} ] && [ "$(readlink -f {link})" != "$(readlink -f {tool})" ]; '
                f"then echo '{name} already exists in the image at {link}' >&2; exit 42; fi",
                f"ln -sf {tool} {link}",
            ]
        lines += [
            f"python3 {tool} init",
            # The agent may not be root: let it write snapshots and the record.
            f"chmod -R a+rwX {shlex.quote(lay.home)} {shlex.quote(lay.record_dir)}",
        ]
        return "\n".join(lines)

    @override
    async def configure(self, environment: BaseEnvironment) -> None:
        """Install the two commands. Runs once per trial."""
        await super().configure(environment)
        lay = self.layout
        logs = str(self.environment_logs_dir).rstrip("/")
        if not lay.record_dir.startswith(logs + "/"):
            raise RuntimeError(
                f"Harbor moved the agent log folder to {logs} after Looper wrote "
                f"its prompts for {lay.record_dir}"
            )
        local = Path(self.logs_dir) / "looper" / "tool-config.json"
        local.write_text(
            json.dumps(lay.tool_config(self.looper.time_budget_sec), indent=2)
        )
        await environment.exec(
            f"mkdir -p {shlex.quote(lay.home)} {shlex.quote(lay.record_dir)}",
            user="root",
        )
        await environment.upload_file(PACKAGE_DIR / "tools/looper_tool.py", lay.tool)
        await environment.upload_file(local, lay.config)
        result = await environment.exec(self.install_script(), user="root")
        if result.return_code != 0:
            detail = str(result.stderr or result.stdout or "").strip()[-300:]
            raise RuntimeError(f"Looper tools did not install: {detail}")
        # Check as the agent itself, since that is who will call them.
        try:
            await self.exec_as_agent(environment, "snapshots >/dev/null")
        except Exception as e:
            raise RuntimeError(
                f"The agent user cannot run `snapshots` ({lay.bin_dir} not on its "
                f"PATH, or no access to {lay.home}): {e}"
            ) from e
