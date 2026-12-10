"""Looper: Claude Code in a loop, with the clock, the snapshots and the stop
decision owned by a small controller outside the sandbox.

One cycle: run a session, snapshot the deliverable to the host, write a
journal entry, decide, and either stop or start the next session with a
short neutral message. The task prompt itself is never changed.
"""

import asyncio
import json
import shlex
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, override

from harbor.agents.installed.claude_code import ClaudeCode, ClaudeCodeOptions
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from pydantic import Field

from harbor_looper.journal import (
    Entry,
    Journal,
    SessionRef,
    SnapshotRef,
    Summary,
    TranscriptRef,
    summarize,
)
from harbor_looper.sessions import SessionInfo, digest, estimate_cost, parse_session
from harbor_looper.settings import load_settings
from harbor_looper.snapshots import Snapshot, Snapshotter

# Harbor error class names that mean "the model provider had a problem".
PROVIDER_ERRORS = frozenset(
    {
        "ApiError",
        "ApiRateLimitError",
        "ApiInternalServerError",
        "ApiOverloadedError",
        "ApiConnectionClosedError",
        "ApiResponseStalledError",
        "ApiRequestTimeoutError",
        "ApiConnectionError",
        "ApiUsageLimitError",
        "UnknownApiError",
        "NetworkConnectionError",
    }
)


def fmt_duration(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Outcome:
    """How one session ended.

    end_reason is one of: model_stopped, timed_out, provider_error, crashed,
    sandbox_dead.
    """

    end_reason: str
    info: SessionInfo = field(default_factory=SessionInfo)
    started: str = ""
    ended: str = ""
    lines: list[str] = field(default_factory=list)
    first_line: int = 1
    error: str | None = None


class LooperOptions(ClaudeCodeOptions):
    """Claude Code's options plus Looper's own (see defaults.yaml)."""

    looper: str | dict[str, Any] | None = Field(
        default=None, description="Looper settings: a YAML file path or a mapping."
    )
    time_budget_sec: float | None = Field(
        default=None, description="Total wall-clock budget in seconds."
    )
    deliverables: str | list[str] | None = Field(
        default=None, description="Graded sandbox paths, comma-separated."
    )


class Looper(ClaudeCode):
    options_model = LooperOptions
    options: LooperOptions

    @staticmethod
    @override
    def name() -> str:
        return "looper"

    def __init__(self, logs_dir: Path, *args: Any, **kwargs: Any):
        super().__init__(logs_dir, *args, **kwargs)
        self.looper = load_settings(
            self.options.looper,
            time_budget_sec=self.options.time_budget_sec,
            deliverables=self.options.deliverables,
        )
        paths = self.looper.paths
        self._host_dir = Path(logs_dir) / paths.host_dir
        self._sandbox_dir = paths.sandbox_dir.rstrip("/")
        self._journal = Journal(self._host_dir / "journal.yaml")
        self._snapshotter = Snapshotter(
            self._host_dir,
            self._sandbox_dir,
            paths.deliverables,
            self.looper.limits.max_snapshot_mb,
            self.logger,
        )
        self._stream_lines_seen = 0
        self._append_stream = False
        # Claude Code's own running total per session id, and our estimate
        # from token usage summed over every session (always available).
        self._costs: dict[str | None, float] = {}
        self._cost_estimate = 0.0
        self._summary: dict[str, Any] = {}
        self._models: Counter = Counter()
        self._clock = time.monotonic
        self._sleep = asyncio.sleep
        window = self.looper.compaction.window_tokens or self._model_context_tokens()
        if window:
            # Compact only when the context is really about to overflow.
            self._resolved_env_vars.setdefault(
                "CLAUDE_CODE_AUTO_COMPACT_WINDOW", str(window)
            )

    # ------------------------------------------------------------ small parts

    def _model_context_tokens(self) -> int | None:
        try:
            import litellm

            return int(litellm.get_model_info(self.model_name)["max_input_tokens"])
        except Exception:
            return None

    @property
    def _stream_path(self) -> str:
        return (self.environment_logs_dir / "claude-code.txt").as_posix()

    @property
    def _journal_sandbox_path(self) -> str:
        return f"{self._sandbox_dir}/journal.yaml"

    def _fields(self, **extra: Any) -> dict[str, Any]:
        return {
            "journal_path": self._journal_sandbox_path,
            "snapshots_dir": self._snapshotter.sandbox_dir,
            **extra,
        }

    def _cost(self) -> float:
        """The larger of Claude Code's reported totals and our own estimate,
        so the cost cap holds even when a session was cut short."""
        return max(sum(self._costs.values()), self._cost_estimate)

    @override
    def populate_context_post_run(self, context: AgentContext) -> None:
        """Harbor fills tokens, cost and the trajectory only into an empty
        context, so Looper's summary is added after that, not during run()."""
        super().populate_context_post_run(context)
        if self._summary:
            context.metadata = {**(context.metadata or {}), "looper": self._summary}

    def _log(self, row: dict[str, Any]) -> None:
        self._host_dir.mkdir(parents=True, exist_ok=True)
        with (self._host_dir / "log.jsonl").open("a") as f:
            f.write(json.dumps({"at": now_iso(), **row}, default=str) + "\n")

    @override
    def _build_claude_command(self, escaped_instruction: str, extra_flags: str) -> str:
        """Every session after the first appends to the one stream file, so
        line numbers stay valid as pointers and no session's cost is lost."""
        command = super()._build_claude_command(escaped_instruction, extra_flags)
        if self._append_stream and "| tee -a " not in command:
            command = command.replace("| tee ", "| tee -a ", 1)
        return command

    async def _claude(
        self,
        prompt: str,
        environment: BaseEnvironment,
        context: AgentContext,
        *,
        resume: bool,
    ) -> None:
        """One Claude Code session. Only the task prompt of the first session
        goes through Harbor's prompt template."""
        template = self._prompt_template_path
        if self._append_stream:
            self._prompt_template_path = None
        self._resume = resume
        try:
            await ClaudeCode.run(self, prompt, environment, context)
        finally:
            self._resume = False
            self._prompt_template_path = template
            self._append_stream = True

    async def _alive(self, environment: BaseEnvironment) -> bool:
        try:
            result = await asyncio.wait_for(
                environment.exec("true", user="root"), timeout=60
            )
            return result.return_code == 0
        except Exception:
            return False

    async def _kill_claude(self, environment: BaseEnvironment) -> None:
        # The bracket keeps pkill from matching its own command line.
        try:
            await asyncio.wait_for(
                environment.exec(
                    "pkill -TERM -f '[c]laude --verbose'; sleep 3; "
                    "pkill -KILL -f '[c]laude --verbose'; true",
                    user="root",
                ),
                timeout=60,
            )
        except Exception as e:
            self.logger.debug(f"Could not stop Claude Code: {e}")

    async def _read_new_stream(
        self, environment: BaseEnvironment
    ) -> tuple[list[str], int]:
        """The stream lines written since the last read, and the number of
        the first of them in the whole stream file."""
        local = Path(self.logs_dir) / "claude-code.txt"
        if not environment.is_path_mounted(self.environment_logs_dir, self.logs_dir):
            local = self._host_dir / "stream.txt"
            local.parent.mkdir(parents=True, exist_ok=True)
            await environment.download_file(self._stream_path, local)
        lines = local.read_text(errors="replace").splitlines()
        first = self._stream_lines_seen + 1
        new = lines[self._stream_lines_seen :]
        self._stream_lines_seen = len(lines)
        return new, first

    async def _put_text(
        self, environment: BaseEnvironment, name: str, text: str, remote: str
    ) -> None:
        local = self._host_dir / name
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text(text)
        await environment.upload_file(local, remote)

    async def _setup(self, environment: BaseEnvironment) -> None:
        """The Looper folder in the sandbox, and a hook that points the agent
        back to its journal after a compaction."""
        config_dir = (self.environment_logs_dir / "sessions").as_posix()
        pointer_path = f"{self._sandbox_dir}/pointer.md"
        await environment.exec(
            f"mkdir -p {shlex.quote(self._snapshotter.sandbox_dir)} "
            f"{shlex.quote(config_dir)}",
            user="root",
        )
        await self._put_text(
            environment,
            "pointer.md",
            self.looper.template("pointer").format(**self._fields()) + "\n",
            pointer_path,
        )
        await self._put_text(
            environment,
            "journal.yaml",
            self._journal.dump(),
            self._journal_sandbox_path,
        )
        hooks = {
            "hooks": {
                "SessionStart": [
                    {
                        "matcher": "compact",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f"cat {shlex.quote(pointer_path)}",
                            }
                        ],
                    }
                ]
            }
        }
        exists = await environment.exec(
            f"test -e {shlex.quote(config_dir)}/settings.json", user="root"
        )
        if exists.return_code == 0:
            self.logger.warning(
                "Claude settings.json exists; compaction hook not added"
            )
        else:
            await self._put_text(
                environment,
                "claude-settings.json",
                json.dumps(hooks, indent=2),
                f"{config_dir}/settings.json",
            )

    async def _summarize(self, lines: list[str], first_line: int) -> Summary:
        cfg = self.looper.summarizer
        return await summarize(
            model=cfg.model or self.model_name,
            template=self.looper.template("summarizer"),
            transcript=digest(lines, first_line, cfg.max_chars),
            previous=self._journal.dump()[-20000:] if self._journal.entries else "",
            logger=self.logger,
        )

    # --------------------------------------------------------------- sessions

    async def _session(
        self,
        kind: str,
        prompt: str,
        environment: BaseEnvironment,
        context: AgentContext,
        timeout: float,
    ) -> Outcome:
        started, end_reason, error = now_iso(), "model_stopped", None
        try:
            await asyncio.wait_for(
                self._claude(
                    prompt, environment, context, resume=kind in ("resume", "wrap_up")
                ),
                timeout=timeout,
            )
        except TimeoutError:
            end_reason = "timed_out"
            await self._kill_claude(environment)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"[:500]
            end_reason = (
                "provider_error" if type(e).__name__ in PROVIDER_ERRORS else "crashed"
            )
        lines: list[str] = []
        first = self._stream_lines_seen + 1
        try:
            lines, first = await self._read_new_stream(environment)
        except Exception as e:
            if not await self._alive(environment):
                return Outcome(
                    "sandbox_dead", started=started, ended=now_iso(), error=str(e)[:300]
                )
            self.logger.warning(f"Could not read the session stream: {e}")
        info = parse_session(lines)
        if info.hit_turn_limit:
            # Claude Code exits non-zero at its turn limit; that is a normal
            # stop, not a failure.
            end_reason, error = "model_stopped", None
        elif end_reason == "model_stopped" and info.errored:
            end_reason = "crashed"
        if end_reason in ("provider_error", "crashed") and not await self._alive(
            environment
        ):
            end_reason = "sandbox_dead"
        if info.session_id:
            # A session stopped by the clock never reports its id to Harbor.
            self._resume_session_id = info.session_id
        if info.cost_usd is not None:
            self._costs[info.session_id] = info.cost_usd
        self._cost_estimate += estimate_cost(info.usage, self.model_name) or 0.0
        self._models.update(info.models)
        return Outcome(end_reason, info, started, now_iso(), lines, first, error)

    async def _record(
        self, index: int, kind: str, outcome: Outcome, environment: BaseEnvironment
    ) -> Snapshot | None:
        """Snapshot, journal entry and log row for one finished session."""
        snapshot: Snapshot | None = None
        try:
            snapshot = await self._snapshotter.take(environment, index)
        except Exception as e:
            self.logger.warning(
                f"Snapshot {index} failed, keeping the previous one: {e}"
            )
        summary, summary_error = Summary(), None
        if self.looper.summarizer.enabled and outcome.info.tool_calls > 0:
            try:
                summary = await self._summarize(outcome.lines, outcome.first_line)
            except Exception as e:
                summary_error = f"{type(e).__name__}: {e}"[:300]
        entry = Entry(
            id=index,
            session=SessionRef(
                kind=kind,
                end_reason=outcome.end_reason,
                started=outcome.started,
                ended=outcome.ended,
                tool_calls=outcome.info.tool_calls,
            ),
            snapshot=SnapshotRef(
                path=snapshot.sandbox_path if snapshot else None,
                files_changed=snapshot.files_changed if snapshot else [],
                same_as=snapshot.same_as if snapshot else None,
            ),
            transcript=TranscriptRef(
                path=self._stream_path,
                lines=[
                    outcome.first_line,
                    outcome.first_line + max(0, len(outcome.lines) - 1),
                ],
            ),
            models=dict(outcome.info.models),
            tried=summary.tried,
            untried_ideas=summary.untried_ideas,
            improved=summary.improved,
            summary_error=summary_error,
        )
        self._journal.add(entry)
        try:
            await environment.upload_file(
                self._journal.host_path, self._journal_sandbox_path
            )
        except Exception as e:
            self.logger.warning(f"Could not publish the journal: {e}")
        self._log(
            {
                "session": index,
                "kind": kind,
                "end_reason": outcome.end_reason,
                "error": outcome.error,
                "tool_calls": outcome.info.tool_calls,
                "compactions": outcome.info.compactions,
                "models": dict(outcome.info.models),
                "cost_usd_total": self._cost(),
                "snapshot": snapshot.index if snapshot else None,
                "snapshot_same_as": snapshot.same_as if snapshot else None,
            }
        )
        return snapshot

    # ------------------------------------------------------------------- loop

    @override
    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        lim = self.looper.limits
        started = self._clock()
        hard_stop = started + lim.time_budget_sec - lim.finalize_reserve_sec
        task_prompt = self.render_instruction(instruction)
        await self._setup(environment)

        kind, prompt = "first", instruction
        index = declines = failures = 0
        stop: str | None = None
        while stop is None:
            left = hard_stop - self._clock()
            if left <= lim.wrap_up_sec:
                stop = "time_up"
                break
            index += 1
            outcome = await self._session(
                kind, prompt, environment, context, timeout=left - lim.wrap_up_sec
            )
            if outcome.end_reason == "sandbox_dead":
                self._log(
                    {
                        "session": index,
                        "kind": kind,
                        "end_reason": "sandbox_dead",
                        "error": outcome.error,
                    }
                )
                stop = "sandbox_dead"
                break
            await self._record(index, kind, outcome, environment)

            if outcome.end_reason == "timed_out":
                index += 1
                await self._wrap_up(index, environment, context)
                stop = "time_up"
                break

            if outcome.end_reason in ("provider_error", "crashed"):
                failures += 1
                if failures > lim.max_retries:
                    stop = outcome.end_reason
                    break
                await self._sleep(lim.retry_backoff_sec * failures)
                # A second crash in a row, or no session to resume: start over
                # from the files and the journal.
                recover = self._resume_session_id is None or (
                    outcome.end_reason == "crashed" and failures >= 2
                )
                kind = "fresh" if recover else "resume"
            else:
                failures = 0
                declined = kind != "first" and outcome.info.tool_calls == 0
                declines = declines + 1 if declined else 0
                if declines >= lim.max_declines:
                    stop = "declined"
                    break
                if lim.cost_cap_usd is not None and self._cost() >= lim.cost_cap_usd:
                    stop = "cost_cap"
                    break
                streak = self._journal.stale_streak()
                fresh = streak > 0 and streak % lim.stale_sessions_for_fresh == 0
                kind = "fresh" if fresh or self._resume_session_id is None else "resume"

            left = hard_stop - self._clock()
            fields = self._fields(
                time_left=fmt_duration(left - lim.wrap_up_sec),
                time_used=fmt_duration(self._clock() - started),
                instruction=task_prompt,
            )
            prompt = self.looper.template(
                "fresh" if kind == "fresh" else "continue"
            ).format(**fields)

        # If the sandbox is gone, Harbor cannot fetch the deliverable itself:
        # hand it the newest host snapshot instead.
        placed: list[Path] = []
        if stop == "sandbox_dead" or not await self._alive(environment):
            placed = self._snapshotter.place_for_grading(
                Path(self.logs_dir).parent / "artifacts"
            )
        newest = self._snapshotter.newest
        summary = {
            "stop_reason": stop,
            "sessions": index,
            "seconds": round(self._clock() - started),
            "cost_usd": self._cost(),
            "models": dict(self._models),
            "mixed_models": len(self._models) > 1,
            "newest_snapshot": newest.index if newest else None,
            "graded_from_host_copy": [str(p) for p in placed],
        }
        self._log({"final": summary})
        (self._host_dir / "summary.json").write_text(json.dumps(summary, indent=2))
        self._summary = summary

    async def _wrap_up(
        self, index: int, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        """The clock ran out mid-session: one short turn to leave the best
        version in place, then a last snapshot."""
        lim = self.looper.limits
        if self._resume_session_id is None:
            return
        prompt = self.looper.template("wrap_up").format(
            **self._fields(wrap_up=fmt_duration(lim.wrap_up_sec))
        )
        outcome = await self._session(
            "wrap_up", prompt, environment, context, timeout=lim.wrap_up_sec
        )
        if outcome.end_reason == "sandbox_dead":
            self._log(
                {"session": index, "kind": "wrap_up", "end_reason": "sandbox_dead"}
            )
            return
        await self._record(index, "wrap_up", outcome, environment)
