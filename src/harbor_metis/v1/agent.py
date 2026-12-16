"""metis-v1: a coding agent (Claude Code, or Codex in metis-v1-codex) in a
loop, with the clock, the snapshots and the stop decision owned by a small
controller outside the sandbox.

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
from harbor_metis.common import fill, save_resolved
from harbor_metis.safe_fs import UnsafePath, read_inside, write_inside
from harbor_metis.v1.journal import (
    Entry,
    Journal,
    SessionRef,
    SnapshotRef,
    Summary,
    TranscriptRef,
    parse_summary,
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


# Shortest turn worth starting, in seconds.
MIN_TURN_SEC = 60.0

# Stops every Claude Code process in the sandbox without pkill, which slim
# images lack. A process matches only when one of its own arguments is the
# claude executable (or its npm cli.js) and another is exactly the stream
# output flag, so shells that merely mention them are left alone, and this
# script never matches itself. Exits 1 if a process survived SIGKILL.
KILL_CLAUDE = r"""
a='--output-format'; b='=stream-json'
sig=TERM
for attempt in 1 2 3; do
  found=
  for d in /proc/[0-9]*; do
    pid=${d#/proc/}
    [ "$pid" = "$$" ] && continue
    args=$(tr '\000' '\n' < "$d/cmdline" 2>/dev/null) || continue
    is_claude=; has_flag=
    while IFS= read -r arg; do
      [ "$arg" = "$a$b" ] && has_flag=1
      case "$arg" in
        claude|*/claude|*/claude-code/cli.js) is_claude=1 ;;
      esac
    done <<EOF
$args
EOF
    if [ -n "$is_claude" ] && [ -n "$has_flag" ]; then
      kill -$sig "$pid" 2>/dev/null && found=1
    fi
  done
  [ -z "$found" ] && exit 0
  sleep 3
  sig=KILL
done
exit 1
"""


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
    # A resume that came back as a new conversation (see V1Loop._session).
    conversation_lost: bool = False


def without_resume(capabilities: Any) -> Any:
    """The controller runs its own sequence of conversations, so Harbor's
    resume and load (which continue one given conversation) do not apply.
    Declaring them off makes Harbor refuse them up front."""
    return capabilities.model_copy(
        update={
            name: False
            for name in ("resume", "load_native_trajectory", "load_atif_trajectory")
            if name in type(capabilities).model_fields
        }
    )


class V1Loop:
    """The metis-v1 controller. It is put in front of a Metis base (see
    base.py), which supplies `run_agent()` and the agent's stream file; the
    agent class supplies the engine hooks at the end of this class."""

    # Flags for the journal writer's run: it reads files only and must not
    # leave a conversation behind.
    SUMMARIZER_FLAGS: list[str] = []
    # Added to the journal writer's prompt, for engines whose flags cannot
    # make it read-only.
    SUMMARIZER_NOTE = ""
    # Whether a resumed session reports the conversation id it continued. On
    # such engines a different id means the resume silently started over.
    RESUME_KEEPS_ID = False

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
        # Metis's own host files live beside the agent logs, in a folder
        # Harbor never mounts into the sandbox.
        self._host_dir = Path(logs_dir).parent / paths.host_dir
        self._sandbox_dir = paths.sandbox_dir.rstrip("/")
        self._journal = Journal(self._host_dir / "journal.yaml")
        self._snapshotter = Snapshotter(
            self._host_dir,
            self._sandbox_dir,
            paths.deliverables,
            self.metis.limits.max_snapshot_mb,
            self.logger,
            max_total_mb=self.metis.limits.max_total_snapshot_mb,
        )
        # The conversation to continue. Metis tracks it itself rather than
        # relying on Harbor, whose versions handle it differently.
        self._session_id: str | None = None
        self._rounds_without_data = 0
        self._lost_conversations = 0
        # Rounds are numbered across the whole trial, so a second run() in the
        # same trial (a multi-step task) never reuses a file name.
        self._round_counter = 0
        # Sessions (and so snapshots and journal entries) are also numbered
        # across the trial, so a second run() never replaces the first run's.
        self._session_index = 0
        self._run_rounds: list[str] = []
        self._journal_runs = 0
        self._hard_stop = float("inf")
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
        self._configure_compaction(self.metis.compaction.window_tokens)

    # ------------------------------------------------------------ engine hooks

    def _configure_compaction(self, window_tokens: int | None) -> None:
        """Apply `compaction.window_tokens` (None: the engine's default)."""
        raise NotImplementedError

    def _parse(self, lines: list[str]) -> SessionInfo:
        """What one session did, from its slice of the stream file."""
        raise NotImplementedError

    def _digest(self, lines: list[str], first_line: int, max_chars: int) -> str:
        """The session as text for the journal writer."""
        raise NotImplementedError

    def _estimate_cost(self, info: SessionInfo) -> float | None:
        """A cost estimate from the session's token usage."""
        raise NotImplementedError

    async def _kill_agent(self, environment: BaseEnvironment) -> None:
        """Stop the coding agent after a timeout, so the next session never
        runs alongside it."""
        raise NotImplementedError

    async def _setup_engine(self, environment: BaseEnvironment) -> None:
        """Engine files in the sandbox before the first session."""

    def _summarizer_flags(self) -> list[str]:
        """Flags for one journal-writer run (already shell-quoted)."""
        return list(self.SUMMARIZER_FLAGS)

    # ------------------------------------------------------------ small parts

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
        """The larger of the agent's reported totals and our own estimate,
        so the cost cap holds even when a session was cut short."""
        return max(sum(self._costs.values()), self._cost_estimate)

    def metis_report(self) -> dict[str, Any]:
        return self._summary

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

    async def _run_kill_script(
        self, environment: BaseEnvironment, script: str, what: str
    ) -> None:
        try:
            result = await asyncio.wait_for(
                environment.exec(script, user="root"), timeout=60
            )
            if result.return_code != 0:
                self.logger.error(f"{what} is still running after SIGKILL")
        except Exception as e:
            self.logger.error(f"Could not stop {what}: {e}")

    def _next_round(self) -> str:
        """A new round file's sandbox path. It is collected with the agent
        logs."""
        self._round_counter += 1
        name = f"{self._round_counter:03d}.jsonl"
        remote = (self.environment_logs_dir / "metis" / "rounds" / name).as_posix()
        self._run_rounds.append(remote)
        return remote

    def _mounted(self, environment: BaseEnvironment) -> bool:
        return environment.is_path_mounted(
            self.environment_logs_dir, Path(self.logs_dir)
        )

    async def _read_log(self, environment: BaseEnvironment, remote: str) -> str:
        """A file the sandbox wrote under the agent logs, read on the host.

        A mounted log folder is shared with the sandbox, so it is read
        without following links. Otherwise the file is downloaded into
        Metis's own host folder first.
        """
        rel = Path(remote).relative_to(self.environment_logs_dir).as_posix()
        if self._mounted(environment):
            try:
                data = read_inside(Path(self.logs_dir), rel)
            except FileNotFoundError:
                return ""
            except UnsafePath as e:
                self.logger.error(f"Refused to read {rel}: {e}")
                return ""
            return data.decode(errors="replace")
        local = self._host_dir / "downloaded" / rel
        local.parent.mkdir(parents=True, exist_ok=True)
        await environment.download_file(remote, local)
        return read_inside(self._host_dir, f"downloaded/{rel}").decode(errors="replace")

    async def _collect_round(
        self, environment: BaseEnvironment, remote: str | None = None
    ) -> tuple[str, list[str]]:
        """Move the stream the agent just wrote into a file of its own and
        read it. Each round therefore starts from no stream file, whether
        Harbor appends to it or overwrites it. Runs as the agent user, so the
        files keep the owner the agent writes them as."""
        if remote is None:
            remote = self._next_round()
        stream = shlex.quote(self.sandbox_stream)
        await self.exec_as_agent(
            environment,
            f"mkdir -p {shlex.quote(str(Path(remote).parent))} && "
            f"if [ -f {stream} ]; then mv {stream} {shlex.quote(remote)}; "
            f"else : > {shlex.quote(remote)}; fi",
        )
        return remote, (await self._read_log(environment, remote)).splitlines()

    async def _join_rounds(self, environment: BaseEnvironment) -> None:
        """Put this run's rounds back into Harbor's stream file, in order and
        each ending in a newline, so Harbor's own reading of it after the run
        sees the whole run. On a mounted log dir this is done on the host, so
        it works even when the sandbox has died."""
        if not self._run_rounds:
            return
        if self._mounted(environment):
            logs = Path(self.logs_dir)
            parts = []
            for remote in self._run_rounds:
                rel = Path(remote).relative_to(self.environment_logs_dir).as_posix()
                try:
                    text = read_inside(logs, rel).decode(errors="replace")
                except FileNotFoundError:
                    text = ""
                except OSError as e:
                    self.logger.warning(f"Skipped round {rel}: {e}")
                    text = ""
                parts.append(text if not text or text.endswith("\n") else text + "\n")
            write_inside(logs, self.STREAM_FILE, "".join(parts).encode())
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
        """The Metis folder in the sandbox, with the journal and the pointer
        to it, then the engine's own files."""
        await environment.exec(
            f"mkdir -p {shlex.quote(self._snapshotter.sandbox_dir)}", user="root"
        )
        await self._put_text(
            environment,
            "pointer.md",
            fill(self.metis.template("pointer"), **self._fields()) + "\n",
            self._pointer_path,
        )
        await self._put_text(
            environment,
            "journal.yaml",
            self._journal.dump(),
            self._journal_sandbox_path,
        )
        await self._setup_engine(environment)

    @property
    def _pointer_path(self) -> str:
        return f"{self._sandbox_dir}/pointer.md"

    async def _summarize(
        self,
        lines: list[str],
        first_line: int,
        environment: BaseEnvironment,
        context: AgentContext,
        timeout: float,
    ) -> Summary:
        """One journal entry, written by the coding agent in the sandbox.

        It runs on the trial's own model, key, gateway and network policy,
        so its cost is metered like the rest of the run. It keeps no session
        (SUMMARIZER_FLAGS), so the work conversation is still the one to
        continue, and its stream is kept apart from the rounds.
        """
        cfg = self.metis.summarizer
        self._journal_runs += 1
        name = f"{self._journal_runs:03d}"
        prompt = fill(
            self.metis.template("summarizer"),
            previous=(self._journal.dump()[-20000:] if self._journal.entries else "")
            or "(none)",
            transcript=self._digest(lines, first_line, cfg.max_chars),
        )
        brief = f"{self._sandbox_dir}/journal-input/{name}.md"
        await self._put_text(environment, f"journal-input/{name}.md", prompt, brief)
        remote = (
            self.environment_logs_dir / "metis" / "journal-runs" / f"{name}.jsonl"
        ).as_posix()
        try:
            await asyncio.wait_for(
                self.run_agent(
                    f"Read {brief}. It holds your instructions and one work "
                    "session. Follow the instructions and reply with the JSON "
                    f"object only.{self.SUMMARIZER_NOTE}",
                    environment,
                    context,
                    templated=False,
                    one_off_flags=self._summarizer_flags(),
                ),
                timeout=timeout,
            )
        except TimeoutError:
            await self._kill_agent(environment)
            raise
        finally:
            _, out = await self._collect_round(environment, remote)
            info = self._parse(out)
            if info.cost_usd is not None:
                self._costs[info.session_id or f"journal-{name}"] = info.cost_usd
            self._cost_estimate += self._estimate_cost(info) or 0.0
        text = str((info.result or {}).get("result") or "")
        return parse_summary(text)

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
                self.run_agent(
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
            await self._kill_agent(environment)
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
        info = self._parse(lines)
        if (
            end_reason == "model_stopped"
            and info.result is None
            and info.assistant_messages == 0
        ):
            # No readable output is not the same as a model that did nothing.
            end_reason = "no_data"
            self._rounds_without_data += 1
        if info.hit_turn_limit:
            # Claude Code exits non-zero at its turn limit, which is a normal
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
        lost = bool(
            self.RESUME_KEEPS_ID
            and resume
            and self._session_id
            and info.session_id
            and info.session_id != self._session_id
        )
        if lost:
            # The conversation to continue was not found, so the engine began
            # a new one that never saw the earlier work.
            self._lost_conversations += 1
            self.logger.warning(
                f"Resume of {self._session_id} started a new conversation "
                f"{info.session_id}; the next session starts fresh"
            )
        if info.session_id:
            self._session_id = info.session_id
        elif not resume:
            # A new conversation that never reported its id: there is nothing
            # known to continue, so the next round starts fresh rather than
            # continuing whichever conversation happens to be newest.
            self._session_id = None
        if info.cost_usd is not None:
            self._costs[info.session_id] = info.cost_usd
        self._cost_estimate += self._estimate_cost(info) or 0.0
        self._models.update(info.models)
        return Outcome(
            end_reason, info, started, now_iso(), lines, 1, error, round_path, lost
        )

    async def _record(
        self,
        index: int,
        kind: str,
        outcome: Outcome,
        environment: BaseEnvironment,
        context: AgentContext,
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
        # A journal entry is written only in working time: the wrap-up turn
        # and the final snapshot must never wait for one.
        time_for_entry = self._hard_stop - self.metis.limits.wrap_up_sec - self._clock()
        if not (self.metis.summarizer.enabled and outcome.info.tool_calls > 0):
            pass
        elif time_for_entry < MIN_TURN_SEC:
            summary_error = "not written: no working time left"
        else:
            try:
                summary = await self._summarize(
                    outcome.lines,
                    outcome.first_line,
                    environment,
                    context,
                    timeout=min(self.metis.summarizer.timeout_sec, time_for_entry),
                )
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
                "conversation_lost": outcome.conversation_lost,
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

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        lim = self.metis.limits
        started = self._clock()
        self._hard_stop = started + lim.time_budget_sec - lim.finalize_reserve_sec
        self._run_rounds = []
        state = {"sessions": 0}
        try:
            stop = await self._loop(instruction, environment, context, started, state)
        except asyncio.CancelledError:
            # Harbor cancelled the run (its own timeout). Keep the round that
            # was cut short, put the rounds back together and write the
            # summary, then let the cancellation through.
            try:
                await asyncio.wait_for(self._collect_round(environment), timeout=120)
            except Exception as e:
                self.logger.warning(f"Could not keep the last round: {e}")
            await self._finish(environment, "cancelled", started, state["sessions"])
            raise
        await self._finish(environment, stop, started, state["sessions"])

    def _new_session(self, state: dict[str, int]) -> int:
        """The next trial-wide session number, counted for this run too."""
        self._session_index += 1
        state["sessions"] += 1
        return self._session_index

    async def _loop(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
        started: float,
        state: dict[str, int],
    ) -> str:
        """Sessions until a stop condition. Returns the stop reason."""
        lim = self.metis.limits
        hard_stop = self._hard_stop
        task_prompt = self.render_instruction(instruction)
        if self._round_counter:
            # A later run in the same trial: the stream file holds the join of
            # the earlier run's rounds, which are kept in their own files.
            # Clear it so it cannot leak into this run's first round.
            await self.exec_as_agent(
                environment, f"rm -f {shlex.quote(self.sandbox_stream)}"
            )
        await self._setup(environment)

        kind, prompt = "first", instruction
        declines = failures = 0
        while True:
            left = hard_stop - self._clock()
            if left <= lim.wrap_up_sec:
                return "time_up"
            index = self._new_session(state)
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
                return "sandbox_dead"
            await self._record(index, kind, outcome, environment, context)

            if outcome.end_reason == "timed_out":
                await self._wrap_up(self._new_session(state), environment, context)
                return "time_up"

            if outcome.end_reason in ("provider_error", "crashed", "no_data"):
                failures += 1
                if failures > lim.max_retries:
                    return outcome.end_reason
                # Never wait into the wrap-up time.
                await self._sleep(
                    max(
                        0.0,
                        min(
                            lim.retry_backoff_sec * failures,
                            hard_stop - lim.wrap_up_sec - self._clock(),
                        ),
                    )
                )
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
                    return "declined"
                if lim.cost_cap_usd is not None and self._cost() >= lim.cost_cap_usd:
                    return "cost_cap"
                streak = self._journal.stale_streak()
                fresh = streak > 0 and streak % lim.stale_sessions_for_fresh == 0
                kind = "fresh" if fresh or self._session_id is None else "resume"
            if outcome.conversation_lost:
                # Start over from the files and the journal, with the task.
                kind = "fresh"

            left = hard_stop - self._clock()
            prompt = fill(
                self.metis.template("fresh" if kind == "fresh" else "continue"),
                **self._fields(
                    time_left=fmt_duration(left - lim.wrap_up_sec),
                    time_used=fmt_duration(self._clock() - started),
                    instruction=task_prompt,
                ),
            )

    async def _finish(
        self, environment: BaseEnvironment, stop: str, started: float, sessions: int
    ) -> None:
        """Rounds joined back for Harbor, the deliverable placed if the
        sandbox died, and the run summary written."""
        try:
            # Bounded, so a hung sandbox cannot hold up Harbor's teardown.
            await asyncio.wait_for(self._join_rounds(environment), timeout=180)
        except Exception as e:
            self.logger.warning(f"Could not join the rounds: {e}")
        # If the sandbox is gone, Harbor cannot fetch the deliverable itself.
        # Put the newest host snapshot where a separate verifier reads it.
        placed: list[Path] = []
        if stop == "sandbox_dead" or not await self._alive(environment):
            placed = self._snapshotter.place_for_grading(
                Path(self.logs_dir).parent / "artifacts"
            )
        newest = self._snapshotter.newest
        summary = {
            "stop_reason": stop,
            "sessions": sessions,
            "seconds": round(self._clock() - started),
            "cost_usd": self._cost(),
            "models": dict(self._models),
            "mixed_models": len(self._models) > 1,
            "newest_snapshot": newest.index if newest else None,
            "rounds_without_data": self._rounds_without_data,
            "lost_conversations": self._lost_conversations,
            # Only read when the verifier runs in its own environment.
            "host_copy_for_separate_verifier": [str(p) for p in placed],
        }
        self._log({"final": summary})
        (self._host_dir / "summary.json").write_text(json.dumps(summary, indent=2))
        self._summary = summary

    async def _wrap_up(
        self, index: int, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        """The clock ran out mid-session: one short turn to leave the best
        version in place, then a last snapshot."""
        if self._session_id is None:
            return
        # Only the time up to the hard stop: the final snapshot and summary
        # run in the finalize reserve after it.
        window = self._hard_stop - self._clock()
        if window < MIN_TURN_SEC:
            self._log({"session": index, "kind": "wrap_up", "skipped": "no time left"})
            return
        prompt = fill(
            self.metis.template("wrap_up"),
            **self._fields(wrap_up=fmt_duration(window)),
        )
        outcome = await self._session(
            "wrap_up", prompt, environment, context, timeout=window
        )
        if outcome.end_reason == "sandbox_dead":
            self._log(
                {"session": index, "kind": "wrap_up", "end_reason": "sandbox_dead"}
            )
            return
        await self._record(index, "wrap_up", outcome, environment, context)


class MetisV1(V1Loop, MetisClaudeCode):
    """metis-v1 on Claude Code."""

    capabilities = without_resume(MetisClaudeCode.capabilities)
    SUMMARIZER_FLAGS = ["--no-session-persistence", "--tools", "Read"]

    @staticmethod
    @override
    def name() -> str:
        return "metis-v1"

    @override
    def _configure_compaction(self, window_tokens: int | None) -> None:
        window = window_tokens or self._model_context_tokens()
        if window:
            # Compact only when the context is really about to overflow.
            self.set_claude_env("CLAUDE_CODE_AUTO_COMPACT_WINDOW", str(window))

    def _model_context_tokens(self) -> int | None:
        try:
            import litellm

            return int(litellm.get_model_info(self.model_name)["max_input_tokens"])
        except Exception:
            return None

    @override
    def _parse(self, lines: list[str]) -> SessionInfo:
        return parse_session(lines)

    @override
    def _digest(self, lines: list[str], first_line: int, max_chars: int) -> str:
        return digest(lines, first_line, max_chars)

    @override
    def _estimate_cost(self, info: SessionInfo) -> float | None:
        return estimate_cost(info.usage, self.model_name)

    @override
    async def _kill_agent(self, environment: BaseEnvironment) -> None:
        await self._kill_claude(environment)

    async def _kill_claude(self, environment: BaseEnvironment) -> None:
        await self._run_kill_script(environment, KILL_CLAUDE, "Claude Code")

    @override
    async def _setup_engine(self, environment: BaseEnvironment) -> None:
        """A hook that points the agent back to its journal after a
        compaction, in Claude Code's config folder."""
        config_dir = (self.environment_logs_dir / "sessions").as_posix()
        await environment.exec(f"mkdir -p {shlex.quote(config_dir)}", user="root")
        hooks = {
            "hooks": {
                "SessionStart": [
                    {
                        "matcher": "compact",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f"cat {shlex.quote(self._pointer_path)}",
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
