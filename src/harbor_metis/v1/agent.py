"""metis-v1: Claude Code in a loop, with the clock, the snapshots and the stop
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

from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from harbor_metis.base import MetisClaudeCode, harbor_build
from harbor_metis.common import save_resolved
from harbor_metis.v1.journal import (
    Entry,
    Journal,
    SessionRef,
    SnapshotRef,
    Summary,
    TranscriptRef,
    summarize,
)
from harbor_metis.v1.sessions import SessionInfo, digest, estimate_cost, parse_session
from harbor_metis.v1.settings import load_settings
from harbor_metis.v1.snapshots import Snapshot, Snapshotter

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
    no_data (the session left no readable output, so nothing is known about
    what the model did), sandbox_dead.
    """

    end_reason: str
    info: SessionInfo = field(default_factory=SessionInfo)
    started: str = ""
    ended: str = ""
    lines: list[str] = field(default_factory=list)
    first_line: int = 1
    error: str | None = None
    # The sandbox file that holds this round's stream.
    round_path: str | None = None


class MetisV1(MetisClaudeCode):
    @staticmethod
    @override
    def name() -> str:
        return "metis-v1"

    def __init__(self, logs_dir: Path, *args: Any, **kwargs: Any):
        super().__init__(logs_dir, *args, **kwargs)
        self.metis = load_settings(
            self.options.metis,
            time_budget_sec=self.options.time_budget_sec,
            deliverables=self.options.deliverables,
        )
        save_resolved(
            logs_dir,
            self.name(),
            self.metis.model_dump(),
            templates={
                name: self.metis.template(name) for name in self.metis.templates
            },
            harbor=harbor_build(),
        )
        paths = self.metis.paths
        self._host_dir = Path(logs_dir) / paths.host_dir
        self._sandbox_dir = paths.sandbox_dir.rstrip("/")
        self._journal = Journal(self._host_dir / "journal.yaml")
        self._snapshotter = Snapshotter(
            self._host_dir,
            self._sandbox_dir,
            paths.deliverables,
            self.metis.limits.max_snapshot_mb,
            self.logger,
        )
        # The conversation to continue. Metis tracks it itself rather than
        # relying on Harbor, whose versions handle it differently.
        self._session_id: str | None = None
        self._rounds_without_data = 0
        # Rounds are numbered across the whole trial, so a second run() in the
        # same trial (a multi-step task) never reuses a file name.
        self._round_counter = 0
        self._run_rounds: list[str] = []
        # Claude Code's own running total per session id, and our estimate
        # from token usage summed over every session (always available).
        self._costs: dict[str | None, float] = {}
        self._cost_estimate = 0.0
        self._summary: dict[str, Any] = {}
        self._models: Counter = Counter()
        # Wall clock: a monotonic clock stops while the host sleeps, which once
        # let a run overshoot its budget by half an hour.
        self._clock = time.time
        self._sleep = asyncio.sleep
        window = self.metis.compaction.window_tokens or self._model_context_tokens()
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
    def metis_report(self) -> dict[str, Any]:
        return self._summary

    @override
    def reported_cost_usd(self) -> float | None:
        """The controller's own total over every session. Harbor reads cost
        from the stream file, and some versions take only its first result."""
        cost = self._cost()
        return cost if cost > 0 else None

    def _log(self, row: dict[str, Any]) -> None:
        self._host_dir.mkdir(parents=True, exist_ok=True)
        with (self._host_dir / "log.jsonl").open("a") as f:
            f.write(json.dumps({"at": now_iso(), **row}, default=str) + "\n")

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

    def _next_round(self) -> tuple[str, Path]:
        """A new round file: its sandbox path (collected with the agent logs)
        and the matching host path."""
        self._round_counter += 1
        name = f"{self._round_counter:03d}.jsonl"
        remote = (self.environment_logs_dir / "metis" / "rounds" / name).as_posix()
        self._run_rounds.append(remote)
        return remote, Path(self.logs_dir) / "metis" / "rounds" / name

    def _mounted(self, environment: BaseEnvironment) -> bool:
        return environment.is_path_mounted(
            self.environment_logs_dir, Path(self.logs_dir)
        )

    async def _collect_round(
        self, environment: BaseEnvironment
    ) -> tuple[str, list[str]]:
        """Move the stream Claude Code just wrote into a file of its own and
        read it. Each round therefore starts from no stream file, whether
        Harbor appends to it or overwrites it. Runs as the agent user, so the
        files keep the owner Claude Code writes them as."""
        remote, local = self._next_round()
        stream = shlex.quote(self.sandbox_stream)
        await self.exec_as_agent(
            environment,
            f"mkdir -p {shlex.quote(str(Path(remote).parent))} && "
            f"if [ -f {stream} ]; then mv {stream} {shlex.quote(remote)}; "
            f"else : > {shlex.quote(remote)}; fi",
        )
        if not self._mounted(environment):
            local.parent.mkdir(parents=True, exist_ok=True)
            await environment.download_file(remote, local)
        return remote, local.read_text(errors="replace").splitlines()

    async def _join_rounds(self, environment: BaseEnvironment) -> None:
        """Put this run's rounds back into Harbor's stream file, in order and
        each ending in a newline, so Harbor's own reading of it after the run
        sees the whole run. On a mounted log dir this is done on the host, so
        it works even when the sandbox has died."""
        if not self._run_rounds:
            return
        if self._mounted(environment):
            names = [Path(r).name for r in self._run_rounds]
            folder = Path(self.logs_dir) / "metis" / "rounds"
            parts = []
            for name in names:
                text = (
                    (folder / name).read_text(errors="replace")
                    if (folder / name).exists()
                    else ""
                )
                parts.append(text if not text or text.endswith("\n") else text + "\n")
            (Path(self.logs_dir) / "claude-code.txt").write_text("".join(parts))
            return
        files = " ".join(shlex.quote(r) for r in self._run_rounds)
        try:
            await self.exec_as_agent(
                environment,
                f'for f in {files}; do [ -f "$f" ] || continue; cat "$f"; '
                f'if [ -n "$(tail -c1 "$f")" ]; then echo; fi; done '
                f"> {shlex.quote(self.sandbox_stream)}",
            )
        except Exception as e:
            self.logger.warning(f"Could not join the round streams: {e}")

    async def _put_text(
        self, environment: BaseEnvironment, name: str, text: str, remote: str
    ) -> None:
        local = self._host_dir / name
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text(text)
        await environment.upload_file(local, remote)

    async def _setup(self, environment: BaseEnvironment) -> None:
        """The Metis folder in the sandbox, and a hook that points the agent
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
            self.metis.template("pointer").format(**self._fields()) + "\n",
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
        cfg = self.metis.summarizer
        return await summarize(
            model=cfg.model or self.model_name,
            template=self.metis.template("summarizer"),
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
        resume = kind in ("resume", "wrap_up")
        try:
            await asyncio.wait_for(
                self.run_claude_code(
                    prompt,
                    environment,
                    context,
                    resume_session=self._session_id if resume else None,
                    templated=kind == "first",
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
        round_path: str | None = None
        try:
            round_path, lines = await self._collect_round(environment)
        except Exception as e:
            if not await self._alive(environment):
                return Outcome(
                    "sandbox_dead", started=started, ended=now_iso(), error=str(e)[:300]
                )
            self.logger.warning(f"Could not read the session stream: {e}")
        info = parse_session(lines)
        if (
            end_reason == "model_stopped"
            and info.result is None
            and info.assistant_messages == 0
        ):
            # No readable output is not the same as a model that did nothing.
            end_reason = "no_data"
            self._rounds_without_data += 1
        if info.hit_turn_limit:
            # Claude Code exits non-zero at its turn limit; that is a normal
            # stop, not a failure.
            end_reason, error = "model_stopped", None
        elif end_reason == "model_stopped" and info.errored:
            end_reason = "crashed"
        if end_reason in (
            "provider_error",
            "crashed",
            "no_data",
        ) and not await self._alive(environment):
            end_reason = "sandbox_dead"
        if info.session_id:
            self._session_id = info.session_id
        elif not resume:
            # A new conversation that never reported its id: there is nothing
            # known to continue, so the next round starts fresh rather than
            # continuing whichever conversation happens to be newest.
            self._session_id = None
        if info.cost_usd is not None:
            self._costs[info.session_id] = info.cost_usd
        self._cost_estimate += estimate_cost(info.usage, self.model_name) or 0.0
        self._models.update(info.models)
        return Outcome(
            end_reason, info, started, now_iso(), lines, 1, error, round_path
        )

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
        if self.metis.summarizer.enabled and outcome.info.tool_calls > 0:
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
                path=outcome.round_path or self.sandbox_stream,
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
        lim = self.metis.limits
        started = self._clock()
        hard_stop = started + lim.time_budget_sec - lim.finalize_reserve_sec
        task_prompt = self.render_instruction(instruction)
        self._run_rounds = []
        if self._round_counter:
            # A later run in the same trial: the stream file holds the join of
            # the earlier run's rounds, which are kept in their own files.
            # Clear it so it cannot leak into this run's first round.
            await self.exec_as_agent(
                environment, f"rm -f {shlex.quote(self.sandbox_stream)}"
            )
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
                kind,
                prompt,
                environment,
                context,
                timeout=left - lim.wrap_up_sec,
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

            if outcome.end_reason in ("provider_error", "crashed", "no_data"):
                failures += 1
                if failures > lim.max_retries:
                    stop = outcome.end_reason
                    break
                await self._sleep(lim.retry_backoff_sec * failures)
                # A second crash in a row, or no session to resume: start over
                # from the files and the journal.
                recover = self._session_id is None or (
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
                kind = "fresh" if fresh or self._session_id is None else "resume"

            left = hard_stop - self._clock()
            fields = self._fields(
                time_left=fmt_duration(left - lim.wrap_up_sec),
                time_used=fmt_duration(self._clock() - started),
                instruction=task_prompt,
            )
            prompt = self.metis.template(
                "fresh" if kind == "fresh" else "continue"
            ).format(**fields)

        await self._join_rounds(environment)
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
            "rounds_without_data": self._rounds_without_data,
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
        lim = self.metis.limits
        if self._session_id is None:
            return
        prompt = self.metis.template("wrap_up").format(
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
