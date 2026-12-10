"""Looper settings: defaults.yaml, then the `looper` kwarg, then direct kwargs."""

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

PACKAGE_DIR = Path(__file__).resolve().parent


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Paths(_Strict):
    deliverables: list[str] = Field(default_factory=list)
    sandbox_dir: str = "/looper"
    host_dir: str = "looper"


class Limits(_Strict):
    time_budget_sec: float | None = None
    wrap_up_sec: float = 600
    finalize_reserve_sec: float = 300
    max_declines: int = Field(default=2, ge=1)
    cost_cap_usd: float | None = None
    max_retries: int = Field(default=5, ge=0)
    retry_backoff_sec: float = 30
    max_snapshot_mb: int = 2048
    stale_sessions_for_fresh: int = Field(default=2, ge=1)


class Compaction(_Strict):
    window_tokens: int | None = None


class Summarizer(_Strict):
    enabled: bool = True
    model: str | None = None
    max_chars: int = 400_000


class Settings(_Strict):
    paths: Paths = Field(default_factory=Paths)
    limits: Limits = Field(default_factory=Limits)
    compaction: Compaction = Field(default_factory=Compaction)
    summarizer: Summarizer = Field(default_factory=Summarizer)
    templates: dict[str, str] = Field(default_factory=dict)

    def template(self, name: str) -> str:
        """The text of a message template."""
        path = Path(self.templates[name])
        if not path.is_absolute():
            path = PACKAGE_DIR / path
        return path.read_text().strip()


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_settings(
    looper: str | Path | dict[str, Any] | None = None,
    *,
    time_budget_sec: float | str | None = None,
    deliverables: list[str] | str | None = None,
) -> Settings:
    """Defaults, then the `looper` file or mapping, then the direct kwargs.

    Direct kwargs arrive as strings from a command line, so `deliverables`
    may be a comma-separated list. Fails early when the two required values
    (time budget, deliverables) are missing.
    """
    data = yaml.safe_load((PACKAGE_DIR / "defaults.yaml").read_text())
    if isinstance(looper, (str, Path)):
        data = _merge(data, yaml.safe_load(Path(looper).read_text()) or {})
    elif isinstance(looper, dict):
        data = _merge(data, looper)
    if time_budget_sec is not None:
        data["limits"]["time_budget_sec"] = float(time_budget_sec)
    if deliverables is not None:
        if isinstance(deliverables, str):
            deliverables = [p.strip() for p in deliverables.split(",") if p.strip()]
        data["paths"]["deliverables"] = list(deliverables)
    settings = Settings.model_validate(data)
    if not settings.limits.time_budget_sec or settings.limits.time_budget_sec <= 0:
        raise ValueError("Looper needs limits.time_budget_sec (the task's time limit)")
    if not settings.paths.deliverables:
        raise ValueError("Looper needs paths.deliverables (the task's graded paths)")
    return settings
