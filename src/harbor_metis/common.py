"""What metis-v1 and metis-v2 share.

- MetisOptions: the agent options both accept (`metis`, `time_budget_sec`,
  `deliverables`) on top of Claude Code's own.
- load_layers: defaults.yaml, then the `metis` file or mapping, then the
  direct kwargs, with one merge rule for both versions.
- check_paths: the sandbox path checks both versions need.
- save_resolved: the record of what a trial actually ran with.
"""

import json
from importlib import metadata
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from harbor.agents.installed.claude_code import ClaudeCodeOptions
from pydantic import Field


class MetisOptions(ClaudeCodeOptions):
    """Claude Code's options plus Metis's own (see each version's defaults.yaml)."""

    metis: str | dict[str, Any] | None = Field(
        default=None, description="Metis settings: a YAML file path or a mapping."
    )
    time_budget_sec: float | None = Field(
        default=None, description="Total time the agent has, in seconds."
    )
    deliverables: str | list[str] | None = Field(
        default=None, description="Graded sandbox folders, comma-separated."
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


def _resolve_relative_files(data: Any, base: Path) -> Any:
    """A relative path in a settings file that names a file next to it is
    taken from there (prompt and template files), not from the package."""
    if isinstance(data, dict):
        return {k: _resolve_relative_files(v, base) for k, v in data.items()}
    if isinstance(data, list):
        return [_resolve_relative_files(v, base) for v in data]
    if (
        isinstance(data, str)
        and not Path(data).is_absolute()
        and (base / data).is_file()
    ):
        return str((base / data).resolve())
    return data


def split_paths(paths: list[str] | str) -> list[str]:
    """A list of paths, or one comma-separated string of them."""
    if isinstance(paths, str):
        return [p.strip() for p in paths.split(",") if p.strip()]
    return list(paths)


def load_layers(
    defaults: Path,
    override: str | Path | dict[str, Any] | None,
) -> dict[str, Any]:
    """The defaults file, then a settings file or mapping on top."""
    data = yaml.safe_load(defaults.read_text())
    if isinstance(override, (str, Path)):
        layer = yaml.safe_load(Path(override).read_text()) or {}
        if not isinstance(layer, dict):
            raise ValueError(f"{override} must hold a YAML mapping")
        data = deep_merge(
            data, _resolve_relative_files(layer, Path(override).resolve().parent)
        )
    elif isinstance(override, dict):
        data = deep_merge(data, override)
    return data


def read_file(path: str, package_dir: Path) -> str:
    """A prompt or template file, relative to the package unless absolute."""
    p = Path(path)
    return (p if p.is_absolute() else package_dir / p).read_text().strip()


def inside(inner: str, outer: str) -> bool:
    a, b = PurePosixPath(inner), PurePosixPath(outer)
    return a == b or b in a.parents


def check_paths(deliverables: list[str], sandbox_dir: str, *others: str) -> None:
    """Deliverables named, every path absolute, and the Metis folder neither
    inside a deliverable nor containing one."""
    if not deliverables:
        raise ValueError("paths.deliverables is empty: name the task's graded folders")
    for path in [*deliverables, sandbox_dir, *others]:
        if not PurePosixPath(path).is_absolute():
            raise ValueError(f"'{path}' must be an absolute sandbox path")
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
    folder = Path(logs_dir) / "metis"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "resolved.json"
    path.write_text(
        json.dumps(
            {"agent": agent, "metis_version": version, "settings": settings, **extra},
            indent=2,
            default=str,
        )
    )
    return path
