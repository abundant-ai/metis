"""metis-v1 settings. defaults.yaml is the single source of defaults."""

from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from harbor_metis.common import check_paths, load_layers, prompt_text, split_paths

# Least working time a run must have, before the wrap-up and final reserve.
MIN_WORK_SEC = 300.0

# Trial folders Harbor mounts into the sandbox (or may), by name.
MOUNTED_TRIAL_FOLDERS = frozenset(
    {"agent", "verifier", "artifacts", "user-agent", "steps"}
)

PACKAGE_DIR = Path(__file__).resolve().parent


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Paths(_Strict):
    deliverables: list[str]
    sandbox_dir: str
    # Folder in the trial folder, beside agent/, for snapshots, journal and
    # log. Never one Harbor mounts into the sandbox.
    host_dir: str

    @model_validator(mode="after")
    def _check(self) -> "Paths":
        check_paths(self.deliverables, self.sandbox_dir)
        host = PurePosixPath(self.host_dir)
        if (
            len(host.parts) != 1
            or host.is_absolute()
            or self.host_dir in (".", "..")
            or self.host_dir in MOUNTED_TRIAL_FOLDERS
        ):
            raise ValueError(
                "paths.host_dir must be one plain folder name in the trial "
                f"folder, not one of {sorted(MOUNTED_TRIAL_FOLDERS)}"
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

    @model_validator(mode="after")
    def _leaves_working_time(self) -> "Limits":
        work = self.time_budget_sec - self.wrap_up_sec - self.finalize_reserve_sec
        if work < MIN_WORK_SEC:
            raise ValueError(
                f"time_budget_sec {self.time_budget_sec:g} leaves {work:g}s of work "
                f"after wrap_up_sec ({self.wrap_up_sec:g}) and finalize_reserve_sec "
                f"({self.finalize_reserve_sec:g}). It needs at least {MIN_WORK_SEC:g}s."
            )
        return self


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
