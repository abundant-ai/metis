"""What metis-v1 and metis-v2 share.

- MetisOptions, MetisCodexOptions: the agent options Metis accepts
  (`metis`, `time_budget_sec`, `deliverables`) on top of Claude Code's or
  Codex's own.
- load_layers: defaults.yaml, then the `metis` mapping, then the direct
  kwargs, with one merge rule for both versions.
- prompt_text: a prompt or template given inline or as a file shipped in the
  package. Settings never name other files: they arrive from whoever submits
  the trial, and the agent object is built on the worker host.
- fill: put values into a template without failing on other braces.
- without_resume: Harbor capabilities with resume and load declared off.
- check_paths: the sandbox path checks both versions need.
- save_resolved: the record of what a trial actually ran with.
"""

import json
import re
from importlib import metadata
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from harbor.agents.installed.claude_code import ClaudeCodeOptions
from harbor.agents.installed.codex import CodexOptions
from pydantic import Field

from harbor_metis.safe_fs import write_inside


class _MetisFields:
    """Metis's own options, the same on every base."""

    metis: dict[str, Any] | None = Field(
        default=None, description="Metis settings: a mapping over defaults.yaml."
    )
    time_budget_sec: float | None = Field(
        default=None, description="Total time the agent has, in seconds."
    )
    deliverables: str | list[str] | None = Field(
        default=None, description="Graded sandbox folders, comma-separated."
    )


class MetisOptions(ClaudeCodeOptions):
    """Claude Code's options plus Metis's own (see each version's defaults.yaml)."""

    metis: dict[str, Any] | None = _MetisFields.metis
    time_budget_sec: float | None = _MetisFields.time_budget_sec
    deliverables: str | list[str] | None = _MetisFields.deliverables


class MetisCodexOptions(CodexOptions):
    """Codex's options plus Metis's own."""

    pricing_model: str | None = Field(
        default=None,
        description=(
            "LiteLLM model id to price tokens with, when the model name is "
            "a private deployment LiteLLM does not know."
        ),
    )

    metis: dict[str, Any] | None = _MetisFields.metis
    time_budget_sec: float | None = _MetisFields.time_budget_sec
    deliverables: str | list[str] | None = _MetisFields.deliverables


def without_resume(capabilities: Any) -> Any:
    """Harbor's resume and load continue one given conversation. Declaring
    them off makes Harbor refuse them up front, for agents that run several
    conversations themselves."""
    return capabilities.model_copy(
        update={
            name: False
            for name in ("resume", "load_native_trajectory", "load_atif_trajectory")
            if name in type(capabilities).model_fields
        }
    )


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Mappings merge key by key. `null` over a mapping removes it. Anything
    else replaces the default."""
    out = dict(base)
    for key, value in override.items():
        if isinstance(out.get(key), dict):
            if value is None:
                del out[key]
            elif isinstance(value, dict):
                out[key] = deep_merge(out[key], value)
            else:
                raise ValueError(f"'{key}' must be a mapping or null")
        else:
            out[key] = value
    return out


def split_paths(paths: list[str] | str) -> list[str]:
    """A list of paths, or one comma-separated string of them."""
    if isinstance(paths, str):
        return [p.strip() for p in paths.split(",") if p.strip()]
    return list(paths)


def load_layers(defaults: Path, override: dict[str, Any] | None) -> dict[str, Any]:
    """The defaults file, then a settings mapping on top."""
    data = yaml.safe_load(defaults.read_text())
    if override is None:
        return data
    if not isinstance(override, dict):
        raise ValueError(
            "the `metis` option must be a mapping; settings files are not read"
        )
    return deep_merge(data, override)


# A value that looks like a file name is looked up in the package.
_PACKAGE_FILE = re.compile(r"^[A-Za-z0-9_./-]+\.(md|txt|yaml)$")


def prompt_text(value: str, package_dir: Path) -> str:
    """The text of a prompt or template setting.

    A value shaped like a file name (`prompts/digger.md`) must name a file
    shipped inside the package. Anything else is the text itself. No other
    file is ever read, so a submitted setting cannot reach host files.
    """
    if not _PACKAGE_FILE.match(value):
        return value.strip()
    root = package_dir.resolve()
    path = (root / value).resolve()
    if path != root and root not in path.parents:
        raise ValueError(f"'{value}' is outside the Metis package")
    if not path.is_file():
        raise ValueError(f"'{value}' is not a file in the Metis package")
    return path.read_text().strip()


_FIELD = re.compile(r"\{\{|\}\}|\{(\w+)\}")


def fill(template: str, **fields: Any) -> str:
    """str.format for known `{name}` fields and `{{ }}` escapes, leaving any
    other brace as it is instead of raising."""

    def one(m: re.Match) -> str:
        if m.group(0) == "{{":
            return "{"
        if m.group(0) == "}}":
            return "}"
        name = m.group(1)
        return str(fields[name]) if name in fields else m.group(0)

    return _FIELD.sub(one, template)


# Sandbox paths go into root shell commands, quoted. They must also be plain.
_SANDBOX_PATH = re.compile(r"^/[A-Za-z0-9_.@+/-]*$")


def inside(inner: str, outer: str) -> bool:
    a, b = PurePosixPath(inner), PurePosixPath(outer)
    return a == b or b in a.parents


_OFF_LIMITS = ("/logs", "/proc", "/sys", "/dev")
_SYSTEM_DIRS = ("/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/var")


def check_paths(deliverables: list[str], sandbox_dir: str, *others: str) -> None:
    """Deliverables named, every path absolute, and the Metis folder neither
    inside a deliverable nor containing one."""
    if not deliverables:
        raise ValueError("paths.deliverables is empty: name the task's graded folders")
    for path in [*deliverables, sandbox_dir, *others]:
        if not PurePosixPath(path).is_absolute() or not _SANDBOX_PATH.match(path):
            raise ValueError(f"'{path}' must be a plain absolute sandbox path")
        if ".." in PurePosixPath(path).parts:
            raise ValueError(f"'{path}' must not contain '..'")
        # /logs is shared with the host on some environments, and the others
        # are the system itself: Metis copies, chowns and chmods its paths.
        if path.rstrip("/") == "" or any(inside(path, d) for d in _OFF_LIMITS):
            raise ValueError(
                f"'{path}' must not be / or inside {', '.join(_OFF_LIMITS)}"
            )
    if any(inside(sandbox_dir, d) for d in _SYSTEM_DIRS):
        raise ValueError(
            f"paths.sandbox_dir '{sandbox_dir}' must not be inside a system folder"
        )
    for path in deliverables:
        if inside(sandbox_dir, path) or inside(path, sandbox_dir):
            raise ValueError(
                f"paths.sandbox_dir '{sandbox_dir}' and the deliverable '{path}' "
                "must not contain each other"
            )


def save_resolved(
    logs_dir: Path, agent: str, settings: dict[str, Any], **extra: Any
) -> Path:
    """Write what this trial ran with to <logs>/metis/resolved.json."""
    try:
        version = metadata.version("harbor-metis")
    except metadata.PackageNotFoundError:
        version = "unknown"
    # The agent logs may be shared with the sandbox: never follow a link.
    write_inside(
        Path(logs_dir),
        "metis/resolved.json",
        json.dumps(
            {"agent": agent, "metis_version": version, "settings": settings, **extra},
            indent=2,
            default=str,
        ).encode(),
    )
    return Path(logs_dir) / "metis" / "resolved.json"
