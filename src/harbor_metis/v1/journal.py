"""The journal: one structured entry per session, written by a summarizer.

Entries point to things (snapshot folder, transcript lines, result files)
instead of copying them. The file is YAML, checked against the models here.
"""

import json
import logging
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Source(_Model):
    transcript_line: int | None = None


class Result(_Model):
    metric: str
    value: float
    held_out: bool | None = None
    source: Source | None = None


class Tried(_Model):
    what: str
    status: Literal["kept", "dropped", "failed", "unknown"] = "unknown"
    result: Result | None = None
    evidence: list[str] = Field(default_factory=list)


class Summary(_Model):
    """What the summarizer returns for one session."""

    tried: list[Tried] = Field(default_factory=list)
    untried_ideas: list[str] = Field(default_factory=list)
    improved: bool | None = None


class SessionRef(_Model):
    kind: str
    end_reason: str
    started: str
    ended: str
    tool_calls: int = 0


class SnapshotRef(_Model):
    path: str | None = None
    files_changed: list[str] = Field(default_factory=list)
    same_as: int | None = None


class TranscriptRef(_Model):
    path: str
    lines: list[int]


class Entry(_Model):
    id: int
    session: SessionRef
    snapshot: SnapshotRef
    transcript: TranscriptRef
    models: dict[str, int] = Field(default_factory=dict)
    tried: list[Tried] = Field(default_factory=list)
    untried_ideas: list[str] = Field(default_factory=list)
    improved: bool | None = None
    # Set when the summarizer failed; the entry then holds pointers only.
    summary_error: str | None = None
    note: str = "Results are as reported by the agent in the transcript."


class Journal:
    def __init__(self, host_path: Path):
        self.host_path = host_path
        self.entries: list[Entry] = []

    def add(self, entry: Entry) -> None:
        self.entries.append(entry)
        self.host_path.parent.mkdir(parents=True, exist_ok=True)
        self.host_path.write_text(self.dump())

    def best_so_far(self) -> dict[str, Any] | None:
        """The snapshot of the newest session that reported a better held-out
        result than everything before it."""
        for entry in reversed(self.entries):
            if entry.improved and entry.snapshot.path:
                return {"entry": entry.id, "snapshot": entry.snapshot.path}
        return None

    def untried_ideas(self, limit: int = 20) -> list[str]:
        """Ideas the agent mentioned but did not try, newest first."""
        seen: list[str] = []
        for entry in reversed(self.entries):
            for idea in entry.untried_ideas:
                if idea not in seen:
                    seen.append(idea)
        return seen[:limit]

    def dump(self) -> str:
        """A short header (best version so far, ideas not tried yet), then
        one entry per session."""
        return yaml.safe_dump(
            {
                "best_so_far": self.best_so_far(),
                "untried_ideas": self.untried_ideas(),
                "entries": [e.model_dump(exclude_none=True) for e in self.entries],
            },
            sort_keys=False,
            allow_unicode=True,
            width=100,
        )

    def stale_streak(self) -> int:
        """Sessions in a row, newest first, that reported no better result."""
        streak = 0
        for entry in reversed(self.entries):
            if entry.improved is False:
                streak += 1
            else:
                break
        return streak


def parse_summary(text: str) -> Summary:
    """The first JSON object in the summarizer's reply, validated."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError("summarizer returned no JSON object")
    return Summary.model_validate(json.loads(match.group(0)))


async def summarize(
    *,
    model: str,
    template: str,
    transcript: str,
    previous: str,
    logger: logging.Logger,
    completion: Any = None,
) -> Summary:
    """Ask the summarizer model for one entry. Raises on any failure; the
    caller records the error and keeps the pointers."""
    if completion is None:
        import litellm

        completion = litellm.acompletion
    prompt = template.format(previous=previous or "(none)", transcript=transcript)
    response = await completion(
        model=model, messages=[{"role": "user", "content": prompt}]
    )
    text = response.choices[0].message.content or ""
    summary = parse_summary(text)
    logger.debug(f"Journal summary: {len(summary.tried)} tried")
    return summary
