"""metis-v2 settings. defaults.yaml is the single source of defaults."""

from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from harbor_metis.common import check_paths, load_layers, prompt_text, split_paths

PACKAGE_DIR = Path(__file__).resolve().parent


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Paths(_Strict):
    deliverables: list[str]
    sandbox_dir: str
    bin_dir: str

    @model_validator(mode="after")
    def _check(self) -> "Paths":
        check_paths(self.deliverables, self.sandbox_dir, self.bin_dir)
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
    codex_note: str
    subagents: dict[str, Subagent]

    @staticmethod
    def read(path: str) -> str:
        """The text of a prompt: inline, or a file shipped in the package."""
        return prompt_text(path, PACKAGE_DIR)


def load_settings(
    metis: dict[str, Any] | None = None,
    *,
    time_budget_sec: float | str | None = None,
    deliverables: list[str] | str | None = None,
) -> Settings:
    """Defaults, then the `metis` mapping, then the direct kwargs.
    Raises ValueError with a readable message when the result does not make
    sense."""
    data = load_layers(PACKAGE_DIR / "defaults.yaml", metis)
    if time_budget_sec is not None:
        data["time_budget_sec"] = float(time_budget_sec)
    if deliverables is not None:
        data.setdefault("paths", {})["deliverables"] = split_paths(deliverables)
    data.setdefault("subagents", {})  # `subagents: null` means none
    return Settings.model_validate(data)
