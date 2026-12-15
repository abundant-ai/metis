"""metis-v2: plain Claude Code plus two commands and two subagents.

- `snapshot` saves the current work and adds a structured entry to a record.
- `snapshots` lists the record.
- `explorer` proposes different directions after reading the work so far.
- `digger` works one direction through in its own copy.

The agent learns about them from a short note added to Claude Code's system
prompt. The task prompt is not changed, and there is no controller: the run
starts and ends exactly as plain Claude Code does.

How it plugs into Harbor (through MetisClaudeCode, see base.py):
- the system note goes in as the `append_system_prompt` option, so Harbor
  keeps it when it rebuilds options (for example on a network policy change),
- `configure()` installs the tool once per trial, so a retry or a resumed
  run does not reset the clock,
- `extra_cli_flags()` adds the `--agents` flag,
- after the run, the main session's start event is checked for the
  subagents, and the result is reported as `metis.health`.
"""

import json
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import Any, override

from harbor.environments.base import BaseEnvironment
from harbor.models.trial.paths import EnvironmentPaths

from harbor_metis.base import STREAM_FILE, MetisClaudeCode, harbor_build, init_event
from harbor_metis.common import save_resolved
from harbor_metis.safe_fs import read_inside, write_inside
from harbor_metis.v2.settings import PACKAGE_DIR, Settings, load_settings

TOOL_NAMES = ("snapshot", "snapshots")
# The system note and the subagents travel on the command line. Sandbox
# providers cap one exec at about 64 KiB, so fail early well below that.
MAX_PROMPT_BYTES = 32_000


@dataclass(frozen=True)
class Layout:
    """Every sandbox path metis-v2 uses, in one place."""

    deliverables: tuple[str, ...]
    home: str
    bin_dir: str
    record_dir: str
    transcript: str

    @property
    def tool(self) -> str:
        return f"{self.home}/metis_tool.py"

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
        record_dir=f"{logs}/metis",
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


class MetisV2(MetisClaudeCode):
    @staticmethod
    @override
    def name() -> str:
        return "metis-v2"

    def __init__(self, logs_dir: Path, *args: Any, **kwargs: Any):
        settings = load_settings(
            kwargs.get("metis"),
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
                f"The system note and subagent prompts are {size} bytes, over "
                f"the {MAX_PROMPT_BYTES} that fit on a command line"
            )
        # Passed as an option, not set afterwards: Harbor rebuilds options
        # from these kwargs and would drop anything changed later.
        own = kwargs.get("append_system_prompt")
        kwargs["append_system_prompt"] = f"{own}\n\n{note}" if own else note
        super().__init__(logs_dir, *args, **kwargs)
        self.metis, self.layout, self._agents = settings, layout, agents
        save_resolved(
            logs_dir,
            self.name(),
            settings.model_dump(),
            system_note=note,
            subagents=agents,
            harbor=harbor_build(),
        )

    @override
    def extra_cli_flags(self) -> list[str]:
        if not self._agents:
            return []
        return ["--agents", shlex.quote(json.dumps(self._agents))]

    def health(self) -> dict[str, Any]:
        """Did the subagents reach Claude Code? Read from the main session's
        start event in the collected log, after the run."""
        try:
            # The log folder may be shared with the sandbox: no links.
            lines = (
                read_inside(Path(self.logs_dir), STREAM_FILE)
                .decode(errors="replace")
                .splitlines()
            )
        except OSError:
            return {"ok": False, "stream": "missing"}
        event = init_event(lines)
        if event is None:
            return {"ok": False, "stream": "no start event"}
        listed = set(event.get("agents") or [])
        missing = sorted(set(self._agents) - listed)
        if missing:
            self.logger.error(f"Metis subagents missing from Claude Code: {missing}")
        return {
            "model": event.get("model"),
            "subagents_expected": sorted(self._agents),
            "subagents_missing": missing,
            "ok": not missing,
        }

    @override
    def metis_report(self) -> dict[str, Any]:
        health = self.health()
        try:
            write_inside(
                Path(self.logs_dir),
                "metis/health.json",
                json.dumps(health, indent=2).encode(),
            )
        except OSError as e:  # the report below still carries it
            self.logger.warning(f"Could not write metis/health.json: {e}")
        return {"agent": self.name(), "health": health}

    def install_script(self) -> str:
        """The root shell script that puts the commands on the PATH and stamps
        the start time. It refuses to replace a command the image already has."""
        lay = self.layout
        tool, bin_dir = shlex.quote(lay.tool), shlex.quote(lay.bin_dir)
        lines = [
            "set -e",
            "command -v python3 >/dev/null 2>&1 || "
            "{ echo 'metis-v2 needs python3 in the task image' >&2; exit 41; }",
            f"chmod 755 {tool}",
            f"mkdir -p {bin_dir}",
        ]
        for name in TOOL_NAMES:
            link = shlex.quote(f"{lay.bin_dir}/{name}")
            lines += [
                f'if [ -e {link} ] && [ "$(readlink -f {link})" != "$(readlink -f {tool})" ]; '
                f"then echo '{name} already exists in the image at {link}' >&2; exit 42; fi",
                f"ln -sf {tool} {link}",
            ]
        writable = " ".join(
            shlex.quote(d) for d in (lay.snapshots_dir, lay.work_dir, lay.record_dir)
        )
        lines += [
            f"python3 {tool} init",
            # The tool, its config and the start stamp stay root's, so the
            # agent cannot change its own clock or commands. It may not be
            # root, so the folders it writes are open to all, with the sticky
            # bit keeping it from replacing root's files in them.
            f"chown -R 0:0 {shlex.quote(lay.home)}",
            f"chmod 755 {shlex.quote(lay.home)} {tool}",
            f"chmod 644 {shlex.quote(lay.config)} "
            f"{shlex.quote(lay.record_dir + '/state.json')}",
            f"chmod 1777 {writable}",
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
                f"Harbor moved the agent log folder to {logs} after metis-v2 wrote "
                f"its prompts for {lay.record_dir}"
            )
        config = json.dumps(lay.tool_config(self.metis.time_budget_sec), indent=2)
        write_inside(Path(self.logs_dir), "metis/tool-config.json", config.encode())
        await environment.exec(
            f"mkdir -p {shlex.quote(lay.home)} {shlex.quote(lay.record_dir)}",
            user="root",
        )
        await environment.upload_file(PACKAGE_DIR / "tools/metis_tool.py", lay.tool)
        # Upload from a private temp file, not from the shared log folder.
        with tempfile.TemporaryDirectory(prefix="metis-") as tmp:
            local = Path(tmp) / "config.json"
            local.write_text(config)
            await environment.upload_file(local, lay.config)
        result = await environment.exec(self.install_script(), user="root")
        if result.return_code != 0:
            detail = str(result.stderr or result.stdout or "").strip()[-300:]
            raise RuntimeError(f"Metis tools did not install: {detail}")
        # Check as the agent itself, since that is who will call them.
        try:
            await self.exec_as_agent(environment, "snapshots >/dev/null")
        except Exception as e:
            raise RuntimeError(
                f"The agent user cannot run `snapshots` ({lay.bin_dir} not on its "
                f"PATH, or no access to {lay.home}): {e}"
            ) from e
