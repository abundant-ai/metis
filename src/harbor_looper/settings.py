"""Looper settings: defaults.yaml, then the `looper` kwarg, then direct kwargs.

defaults.yaml is the single source of defaults. The models here only say
what shape the settings have and check that they make sense.
"""

from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

PACKAGE_DIR = Path(__file__).resolve().parent


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _inside(inner: str, outer: str) -> bool:
    a, b = PurePosixPath(inner), PurePosixPath(outer)
    return a == b or b in a.parents


class Paths(_Strict):
    deliverables: list[str]
    sandbox_dir: str
    bin_dir: str

    @model_validator(mode="after")
    def _check(self) -> "Paths":
        if not self.deliverables:
            raise ValueError(
                "paths.deliverables is empty: name the folders to snapshot"
            )
        for path in [*self.deliverables, self.sandbox_dir, self.bin_dir]:
            if not PurePosixPath(path).is_absolute():
                raise ValueError(f"'{path}' must be an absolute sandbox path")
        for path in self.deliverables:
            if _inside(self.sandbox_dir, path) or _inside(path, self.sandbox_dir):
                raise ValueError(
                    f"paths.sandbox_dir '{self.sandbox_dir}' and the deliverable "
                    f"'{path}' must not contain each other"
                )
        return self


class Subagent(_Strict):
    description: str
    prompt: str
    tools: list[str] | None
    model: str | None


class Settings(_Strict):
    paths: Paths
    time_budget_sec: float | None = Field(gt=0)
    system_note: str
    subagents: dict[str, Subagent]

    @staticmethod
    def read(path: str) -> str:
        """The text of a prompt file."""
        p = Path(path)
        return (p if p.is_absolute() else PACKAGE_DIR / p).read_text().strip()


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Mappings merge key by key. `null` over a mapping removes it. Anything
    else replaces the default."""
    out = dict(base)
    for key, value in override.items():
        if isinstance(out.get(key), dict):
            if value is None:
                del out[key]
            elif isinstance(value, dict):
                out[key] = _merge(out[key], value)
            else:
                raise ValueError(f"'{key}' must be a mapping or null")
        else:
            out[key] = value
    return out


def _resolve_prompts(data: dict[str, Any], base: Path) -> None:
    """A relative prompt path that exists next to the settings file that
    names it is taken from there, not from the package."""

    def fix(path: Any) -> Any:
        if (
            isinstance(path, str)
            and not Path(path).is_absolute()
            and (base / path).is_file()
        ):
            return str((base / path).resolve())
        return path

    if "system_note" in data:
        data["system_note"] = fix(data["system_note"])
    for spec in (data.get("subagents") or {}).values():
        if isinstance(spec, dict) and "prompt" in spec:
            spec["prompt"] = fix(spec["prompt"])


def load_settings(
    looper: str | Path | dict[str, Any] | None = None,
    *,
    time_budget_sec: float | str | None = None,
    deliverables: list[str] | str | None = None,
) -> Settings:
    """Defaults, then the `looper` file or mapping, then the direct kwargs.

    Direct kwargs arrive as strings from a command line, so `deliverables`
    may be a comma-separated list. Raises ValueError with a readable message
    when the result does not make sense.
    """
    data = yaml.safe_load((PACKAGE_DIR / "defaults.yaml").read_text())
    if isinstance(looper, (str, Path)):
        override = yaml.safe_load(Path(looper).read_text()) or {}
        if not isinstance(override, dict):
            raise ValueError(f"{looper} must hold a YAML mapping")
        _resolve_prompts(override, Path(looper).resolve().parent)
        data = _merge(data, override)
    elif isinstance(looper, dict):
        data = _merge(data, looper)
    if time_budget_sec is not None:
        data["time_budget_sec"] = float(time_budget_sec)
    if deliverables is not None:
        if isinstance(deliverables, str):
            deliverables = [p.strip() for p in deliverables.split(",") if p.strip()]
        data.setdefault("paths", {})["deliverables"] = list(deliverables)
    data.setdefault("subagents", {})  # `subagents: null` means none
    return Settings.model_validate(data)
