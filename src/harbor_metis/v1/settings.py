"""metis-v1 settings. defaults.yaml is the single source of defaults."""

from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from harbor_metis.common import check_paths, load_layers, prompt_text, split_paths

PACKAGE_DIR = Path(__file__).resolve().parent


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Paths(_Strict):
    deliverables: list[str]
    sandbox_dir: str
    # Folder under the agent's host logs dir for snapshots, journal and log.
    host_dir: str

    @model_validator(mode="after")
    def _check(self) -> "Paths":
        check_paths(self.deliverables, self.sandbox_dir)
        host = PurePosixPath(self.host_dir)
        if host.is_absolute() or ".." in host.parts or not host.parts:
            raise ValueError(
                "paths.host_dir must be a plain folder name under the agent logs"
            )
        return self


class Limits(_Strict):
    time_budget_sec: float = Field(gt=0)
    wrap_up_sec: float = Field(ge=0)
    finalize_reserve_sec: float = Field(ge=0)
    max_declines: int = Field(ge=1)
    cost_cap_usd: float | None = Field(gt=0)
    max_retries: int = Field(ge=0)
    retry_backoff_sec: float = Field(ge=0)
    max_snapshot_mb: int = Field(gt=0)
    # All snapshots together. The oldest are removed to stay under it.
    max_total_snapshot_mb: int = Field(gt=0)
    stale_sessions_for_fresh: int = Field(ge=1)


class Compaction(_Strict):
    window_tokens: int | None = Field(gt=0)


class Summarizer(_Strict):
    enabled: bool
    # Longest a journal entry may take to write, in seconds.
    timeout_sec: float = Field(gt=0)
    max_chars: int = Field(gt=0)


class Settings(_Strict):
    paths: Paths
    limits: Limits
    compaction: Compaction
    summarizer: Summarizer
    templates: dict[str, str]

    def template(self, name: str) -> str:
        """The text of a message template: inline, or a file in the package."""
        return prompt_text(self.templates[name], PACKAGE_DIR)


def load_settings(
    metis: dict[str, Any] | None = None,
    *,
    time_budget_sec: float | str | None = None,
    deliverables: list[str] | str | None = None,
) -> Settings:
    """Defaults, then the `metis` mapping, then the direct kwargs.
    Raises ValueError with a readable message when the result does not make
    sense (for example no time budget or no deliverables)."""
    data = load_layers(PACKAGE_DIR / "defaults.yaml", metis)
    if time_budget_sec is not None:
        data.setdefault("limits", {})["time_budget_sec"] = float(time_budget_sec)
    if deliverables is not None:
        data.setdefault("paths", {})["deliverables"] = split_paths(deliverables)
    if not (data.get("limits") or {}).get("time_budget_sec"):
        raise ValueError(
            "metis-v1 needs limits.time_budget_sec (the task's time limit)"
        )
    return Settings.model_validate(data)
