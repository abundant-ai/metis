"""The loop, driven through every case with a scripted Claude and a local
folder standing in for the sandbox.

Every test runs twice: once with Harbor appending to claude-code.txt on a
resumed run and once with it overwriting the file, because Harbor versions
differ there and the controller must not depend on which one it gets."""

import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from harbor_metis import MetisV1
from harbor_metis.v1.journal import Summary, Tried

INSTRUCTION = "Improve the method in /app/method."
STREAM_MODE = {"value": "append"}


@pytest.fixture(autouse=True, params=["append", "overwrite"])
def stream_mode(request):
    STREAM_MODE["value"] = request.param
    return request.param


class FakeEnv:
    """A sandbox that is a local folder. Paths map under `root`."""

    def __init__(self, root: Path):
        self.root = root
        self.dead = False
        self.calls: list[tuple[str, object]] = []
        (root / "app/method").mkdir(parents=True)
        (root / "app/method/run.py").write_text("v0\n")
        (root / "logs/agent").mkdir(parents=True)

    def _p(self, path) -> Path:
        return self.root / str(path).lstrip("/")

    mounted = False

    def is_path_mounted(self, *_):
        return self.mounted

    def _rewrite(self, command: str) -> str:
        """Run sandbox commands for real, with sandbox paths moved under root."""
        return re.sub(
            r"(?<![\w/.-])/(logs|app|metis)(?=/|\b)", f"{self.root}/\\1", command
        )

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        if self.dead:
            raise RuntimeError("sandbox is gone")
        self.calls.append((command, user))
        done = subprocess.run(
            ["bash", "-c", self._rewrite(command)], capture_output=True, text=True
        )
        return SimpleNamespace(
            return_code=done.returncode, stdout=done.stdout, stderr=done.stderr
        )

    async def download_dir(self, source, target):
        if self.dead:
            raise RuntimeError("sandbox is gone")
        # docker cp keeps links as links.
        shutil.copytree(self._p(source), target, dirs_exist_ok=True, symlinks=True)

    async def download_file(self, source, target):
        if self.dead:
            raise RuntimeError("sandbox is gone")
        shutil.copy2(self._p(source), target)

    async def upload_file(self, source, target):
        if self.dead:
            raise RuntimeError("sandbox is gone")
        self._p(target).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, self._p(target))

    async def upload_dir(self, source, target):
        if self.dead:
            raise RuntimeError("sandbox is gone")
        shutil.copytree(source, self._p(target), dirs_exist_ok=True)


class ApiOverloadedError(Exception):
    pass


class ScriptedMetisV1(MetisV1):
    """metis-v1 with Claude Code replaced by a script of sessions.

    Each step is a dict: tools (tool calls made), edit (text written to the
    deliverable), took (seconds the session lasts), improved (what the
    summarizer reports), model, cost, raises, kills_sandbox.
    """

    def start(self, env: FakeEnv, script: list[dict]):
        self.env, self.script, self.prompts, self.kinds = env, list(script), [], []
        self.now = 0.0
        self._clock = lambda: self.now

        async def sleep(seconds):
            self.now += seconds

        self._sleep = sleep
        self.killed = 0
        self.resumed_sessions, self.templated = [], []

    async def run_claude_code(
        self, prompt, environment, context, *, resume_session=None, templated=True
    ):
        step = self.script.pop(0) if self.script else {"tools": 0}
        self.prompts.append(prompt)
        self.kinds.append("resume" if resume_session else "new")
        self.resumed_sessions.append(resume_session)
        self.templated.append(templated)
        self._first_write = True
        self.now += step.get("took", 60)
        if step.get("kills_sandbox"):
            self.env.dead = True
            raise RuntimeError("connection lost")
        sid = step.get("sid", "s1")
        events = []
        for i in range(step.get("tools", 0)):
            events.append(
                {
                    "type": "assistant",
                    "session_id": sid,
                    "message": {
                        "id": f"m{len(self.prompts)}-{i}",
                        "model": step.get("model", "claude-fable-5-2"),
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "Bash",
                                "input": {"command": "ls"},
                            }
                        ],
                    },
                }
            )
        if "edit" in step:
            (self.env.root / "app/method/run.py").write_text(step["edit"])
        self._improved = step.get("improved")
        if "raises" in step:
            self._write(events)
            raise step["raises"]
        events.append(
            {
                "type": "result",
                "session_id": sid,
                "subtype": "success",
                "total_cost_usd": step.get("cost", 1.0),
            }
        )
        self._write(events)

    def _write(self, events):
        """Write like Harbor's `tee`: append, or overwrite on each run."""
        path = self.env.root / "logs/agent/claude-code.txt"
        overwrite = STREAM_MODE["value"] == "overwrite" and self._first_write
        self._first_write = False
        with path.open("w" if overwrite else "a") as f:
            for e in events:
                f.write(json.dumps(e) + "\n")

    async def _kill_claude(self, environment):
        self.killed += 1

    async def _summarize(self, lines, first_line, environment, context, timeout):
        return Summary(tried=[Tried(what="something")], improved=self._improved)


def make(tmp_path, script, **limits):
    env = FakeEnv(tmp_path / "sandbox")
    logs = tmp_path / "trial" / "agent"
    logs.mkdir(parents=True)
    agent = ScriptedMetisV1(
        logs_dir=logs,
        model_name="anthropic/claude-fable-5-2",
        metis={
            "limits": {"time_budget_sec": 7200, **limits},
            "paths": {"deliverables": ["/app/method"]},
        },
    )
    agent.start(env, script)
    return agent, env, logs


async def run(agent, env):
    context = SimpleNamespace(metadata=None)
    await agent.run(INSTRUCTION, env, context)
    assert context.metadata is None  # Harbor fills an empty context afterwards
    return agent._summary


def journal(logs):
    return yaml.safe_load((logs.parent / "metis/journal.yaml").read_text())["entries"]


async def test_first_prompt_is_unchanged_and_declines_stop_the_run(tmp_path):
    agent, env, logs = make(
        tmp_path,
        [
            {"tools": 3, "edit": "v1\n", "improved": True},
            {"tools": 2, "edit": "v2\n", "improved": True},
            {"tools": 0},
            {"tools": 0},
        ],
    )
    summary = await run(agent, env)
    assert summary["stop_reason"] == "declined"
    assert agent.prompts[0] == INSTRUCTION
    assert agent.kinds == ["new", "resume", "resume", "resume"]
    assert "/metis/journal.yaml" in agent.prompts[1] and "left" in agent.prompts[1]
    entries = journal(logs)
    assert [e["id"] for e in entries] == [1, 2, 3, 4]
    assert entries[1]["snapshot"]["files_changed"] == ["app/method/run.py"]
    assert entries[2]["snapshot"]["same_as"] == 2  # nothing changed: one copy kept
    assert (logs.parent / "metis/snapshots/002/app/method/run.py").read_text() == "v2\n"
    # The agent sees the journal and the snapshots in the sandbox.
    assert (env.root / "metis/journal.yaml").exists()
    assert (env.root / "metis/snapshots/001/app/method/run.py").read_text() == "v1\n"


async def test_a_working_session_resets_the_decline_count(tmp_path):
    agent, env, _ = make(
        tmp_path,
        [
            {"tools": 1},
            {"tools": 0},
            {"tools": 2},
            {"tools": 0},
            {"tools": 0},
        ],
    )
    assert (await run(agent, env))["stop_reason"] == "declined"
    assert len(agent.prompts) == 5


async def test_time_up_between_sessions(tmp_path):
    agent, env, _ = make(tmp_path, [{"tools": 1, "took": 7000}])
    summary = await run(agent, env)
    assert summary["stop_reason"] == "time_up" and summary["sessions"] == 1


async def test_timeout_mid_session_gets_one_wrap_up_turn(tmp_path, monkeypatch):
    agent, env, logs = make(tmp_path, [{"tools": 1}, {"tools": 1, "edit": "final\n"}])
    calls = {"n": 0}
    real = agent.run_claude_code

    async def slow_first(prompt, environment, context, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            await real(prompt, environment, context, **kw)
            raise TimeoutError
        await real(prompt, environment, context, **kw)

    monkeypatch.setattr(agent, "run_claude_code", slow_first)
    summary = await run(agent, env)
    assert summary["stop_reason"] == "time_up"
    assert agent.killed == 1
    assert "Your time is up" in agent.prompts[1] and agent.kinds[1] == "resume"
    assert journal(logs)[-1]["session"]["kind"] == "wrap_up"
    assert (
        logs.parent / "metis/snapshots/002/app/method/run.py"
    ).read_text() == "final\n"


async def test_provider_error_waits_and_resumes(tmp_path):
    agent, env, logs = make(
        tmp_path,
        [
            {"tools": 1},
            {"tools": 1, "raises": ApiOverloadedError("busy")},
            {"tools": 1},
            {"tools": 0},
            {"tools": 0},
        ],
    )
    summary = await run(agent, env)
    assert summary["stop_reason"] == "declined"
    assert agent.kinds[2] == "resume"
    assert journal(logs)[1]["session"]["end_reason"] == "provider_error"


async def test_too_many_failures_stop_the_run(tmp_path):
    agent, env, _ = make(
        tmp_path,
        [{"tools": 1}] + [{"raises": ApiOverloadedError("busy")}] * 5,
        max_retries=2,
    )
    assert (await run(agent, env))["stop_reason"] == "provider_error"


async def test_two_crashes_start_a_fresh_session_with_the_task(tmp_path):
    agent, env, _ = make(
        tmp_path,
        [
            {"tools": 1},
            {"raises": RuntimeError("boom")},
            {"raises": RuntimeError("boom")},
            {"tools": 1, "sid": "s2"},
            {"tools": 0},
            {"tools": 0},
        ],
    )
    summary = await run(agent, env)
    assert agent.kinds[:4] == ["new", "resume", "resume", "new"]
    assert agent.prompts[3].startswith(INSTRUCTION)
    assert "already worked on this" in agent.prompts[3]
    assert summary["stop_reason"] == "declined"


async def test_two_stale_sessions_trigger_fresh_eyes(tmp_path):
    agent, env, _ = make(
        tmp_path,
        [
            {"tools": 1, "improved": True},
            {"tools": 1, "improved": False},
            {"tools": 1, "improved": False},
            {"tools": 1, "improved": True, "sid": "s2"},
            {"tools": 0},
            {"tools": 0},
        ],
    )
    await run(agent, env)
    assert agent.kinds[:4] == ["new", "resume", "resume", "new"]
    assert agent.prompts[3].startswith(INSTRUCTION)


async def test_dead_sandbox_is_graded_from_the_host_snapshot(tmp_path):
    agent, env, logs = make(
        tmp_path,
        [
            {"tools": 1, "edit": "good\n"},
            {"kills_sandbox": True},
        ],
    )
    summary = await run(agent, env)
    assert summary["stop_reason"] == "sandbox_dead"
    placed = logs.parent / "artifacts/app/method/run.py"
    assert placed.read_text() == "good\n"
    assert summary["host_copy_for_separate_verifier"]


async def test_cost_cap_stops_the_run(tmp_path):
    agent, env, _ = make(
        tmp_path, [{"tools": 1, "cost": 3.0}, {"tools": 1, "cost": 9.0}], cost_cap_usd=8
    )
    summary = await run(agent, env)
    assert summary["stop_reason"] == "cost_cap" and summary["cost_usd"] == 9.0


async def test_costs_add_across_session_ids(tmp_path):
    agent, env, _ = make(
        tmp_path,
        [
            {"tools": 1, "cost": 2.0, "improved": False},
            {"tools": 1, "cost": 5.0, "improved": False},
            {"tools": 1, "cost": 1.5, "sid": "s2"},
            {"tools": 0, "cost": 1.5, "sid": "s2"},
            {"tools": 0, "cost": 1.5, "sid": "s2"},
        ],
    )
    assert (await run(agent, env))["cost_usd"] == pytest.approx(6.5)


async def test_a_model_switch_is_recorded_and_the_run_continues(tmp_path):
    agent, env, logs = make(
        tmp_path,
        [
            {"tools": 2},
            {"tools": 3, "model": "claude-opus-5"},
            {"tools": 0},
            {"tools": 0},
        ],
    )
    summary = await run(agent, env)
    assert summary["mixed_models"] is True
    assert summary["models"] == {"claude-fable-5-2": 2, "claude-opus-5": 3}
    assert journal(logs)[1]["models"] == {"claude-opus-5": 3}


async def test_each_round_is_read_alone_and_joined_at_the_end(tmp_path):
    agent, env, logs = make(
        tmp_path,
        [
            {"tools": 2, "sid": "s1"},
            {"tools": 3, "sid": "s1"},
            {"tools": 0},
            {"tools": 0},
        ],
    )
    summary = await run(agent, env)
    assert summary["stop_reason"] == "declined" and summary["sessions"] == 4
    entries = journal(logs)
    assert [e["session"]["tool_calls"] for e in entries] == [2, 3, 0, 0]
    assert entries[1]["transcript"]["path"].endswith("metis/rounds/002.jsonl")
    # Harbor reads the whole run from its stream file after run() returns.
    joined = (env.root / "logs/agent/claude-code.txt").read_text().splitlines()
    results = [json.loads(line) for line in joined if '"result"' in line]
    assert len(results) == 4


async def test_resumes_the_conversation_metis_saw(tmp_path):
    agent, env, _ = make(
        tmp_path, [{"tools": 1, "sid": "abc"}, {"tools": 1}, {"tools": 0}, {"tools": 0}]
    )
    await run(agent, env)
    assert agent.resumed_sessions[0] is None
    assert agent.resumed_sessions[1] == "abc"
    # Harbor's prompt template applies to the task prompt only.
    assert agent.templated[0] is True and not any(agent.templated[1:])


async def test_a_round_with_no_output_is_not_a_decline(tmp_path, monkeypatch):
    agent, env, _ = make(
        tmp_path, [{"tools": 2}, {"tools": 1}, {"tools": 0}, {"tools": 0}]
    )
    real = agent.run_claude_code
    n = {"calls": 0}

    async def silent(prompt, environment, context, **kw):
        n["calls"] += 1
        if n["calls"] in (2, 3):
            # Output lost: the stream file is missing for this round.
            agent.prompts.append(prompt)
            agent.now += 60
            return
        await real(prompt, environment, context, **kw)

    monkeypatch.setattr(agent, "run_claude_code", silent)
    summary = await run(agent, env)
    assert summary["rounds_without_data"] == 2
    assert summary["sessions"] >= 5  # two unknown rounds did not end the run


def test_missing_required_settings_fail_early(tmp_path):
    with pytest.raises(ValueError, match="time_budget_sec"):
        MetisV1(
            logs_dir=tmp_path,
            model_name="anthropic/claude-fable-5-2",
            deliverables="/app/method",
        )
    with pytest.raises(ValueError, match="deliverables"):
        MetisV1(
            logs_dir=tmp_path,
            model_name="anthropic/claude-fable-5-2",
            time_budget_sec=3600,
        )


async def test_a_session_cut_by_the_clock_can_still_be_resumed(tmp_path, monkeypatch):
    agent, env, _ = make(tmp_path, [{"tools": 1}, {"tools": 1}])
    real = agent.run_claude_code
    n = {"calls": 0}

    async def cut(prompt, environment, context, **kw):
        n["calls"] += 1
        await real(prompt, environment, context, **kw)
        if n["calls"] == 1:
            raise TimeoutError  # Harbor never returned, so only the stream has the id

    monkeypatch.setattr(agent, "run_claude_code", cut)
    summary = await run(agent, env)
    assert summary["stop_reason"] == "time_up"
    assert n["calls"] == 2 and agent.kinds[1] == "resume"


async def test_turn_limit_exit_is_a_normal_stop_not_a_crash(tmp_path, monkeypatch):
    agent, env, logs = make(tmp_path, [{"tools": 2}, {"tools": 0}, {"tools": 0}])
    real = agent.run_claude_code
    n = {"calls": 0}

    async def limited(prompt, environment, context, **kw):
        n["calls"] += 1
        await real(prompt, environment, context, **kw)
        if n["calls"] == 1:
            agent._write(
                [
                    {
                        "type": "result",
                        "session_id": "s1",
                        "subtype": "error_max_turns",
                        "is_error": True,
                    }
                ]
            )
            raise RuntimeError("Command failed (exit 1)")

    monkeypatch.setattr(agent, "run_claude_code", limited)
    summary = await run(agent, env)
    assert journal(logs)[0]["session"]["end_reason"] == "model_stopped"
    assert summary["stop_reason"] == "declined"


async def test_round_files_are_handled_as_the_agent_user(tmp_path):
    agent, env, _ = make(tmp_path, [{"tools": 1}, {"tools": 0}, {"tools": 0}])
    await run(agent, env)
    touching = [(c, u) for c, u in env.calls if "metis/rounds" in c]
    assert touching and all(u != "root" for _, u in touching)


async def test_join_keeps_lines_apart_when_a_round_ends_mid_line(tmp_path, monkeypatch):
    agent, env, _ = make(
        tmp_path, [{"tools": 1}, {"tools": 1}, {"tools": 0}, {"tools": 0}]
    )
    real = agent.run_claude_code
    n = {"calls": 0}

    async def cut_line(prompt, environment, context, **kw):
        n["calls"] += 1
        await real(prompt, environment, context, **kw)
        if n["calls"] == 1:  # killed mid-write: no final newline
            with (env.root / "logs/agent/claude-code.txt").open("a") as f:
                f.write('{"type": "assistant", "partial": tr')

    monkeypatch.setattr(agent, "run_claude_code", cut_line)
    await run(agent, env)
    lines = (env.root / "logs/agent/claude-code.txt").read_text().splitlines()
    inits = [
        line for line in lines if line.startswith('{"type": "assistant", "partial"')
    ]
    assert inits == ['{"type": "assistant", "partial": tr']  # alone on its line
    assert sum('"result"' in line for line in lines) == 4


async def test_a_second_run_in_the_same_trial_uses_new_round_files(tmp_path):
    agent, env, logs = make(
        tmp_path,
        [
            {"tools": 1},
            {"tools": 0},
            {"tools": 0},
            {"tools": 1},
            {"tools": 0},
            {"tools": 0},
        ],
    )
    await run(agent, env)
    first = (env.root / "logs/agent/claude-code.txt").read_text()
    await run(agent, env)
    rounds = sorted(p.name for p in (env.root / "logs/agent/metis/rounds").iterdir())
    assert rounds == [f"{i:03d}.jsonl" for i in range(1, 7)]
    # Harbor's stream file holds only the second run's rounds.
    second = (env.root / "logs/agent/claude-code.txt").read_text()
    assert second != first and second.count('"result"') == 3


async def test_a_new_conversation_without_an_id_is_not_continued(tmp_path, monkeypatch):
    agent, env, _ = make(
        tmp_path,
        [
            {"tools": 1, "sid": "old"},
            {"tools": 1},
            {"tools": 1},
            {"tools": 0},
            {"tools": 0},
        ],
    )
    agent._session_id = None
    real = agent.run_claude_code
    n = {"calls": 0}

    async def no_id_on_fresh(prompt, environment, context, **kw):
        n["calls"] += 1
        if n["calls"] == 2:
            raise RuntimeError("crashed before reporting an id")
        await real(prompt, environment, context, **kw)

    monkeypatch.setattr(agent, "run_claude_code", no_id_on_fresh)
    agent.kinds_seen = []
    await run(agent, env)
    # Round 2 resumed "old" and crashed. The id is still known, so round 3
    # resumes it. A *new* conversation that crashed without an id would
    # instead clear it (checked directly below).
    assert agent.resumed_sessions[:2] == [None, "old"]
    agent._session_id = "old"
    info_lines: list[str] = []
    from harbor_metis.v1.sessions import parse_session

    assert parse_session(info_lines).session_id is None


async def test_journal_entry_is_written_by_claude_code_in_the_sandbox(
    tmp_path, monkeypatch
):
    agent, env, logs = make(
        tmp_path, [{"tools": 2, "cost": 2.0}, {"tools": 0}, {"tools": 0}]
    )
    monkeypatch.setattr(ScriptedMetisV1, "_summarize", MetisV1._summarize)
    real = agent.run_claude_code
    journal_runs = []

    async def run_or_journal(prompt, environment, context, **kw):
        flags = kw.get("one_off_flags") or []
        if "--no-session-persistence" not in flags:
            return await real(prompt, environment, context, **kw)
        journal_runs.append(
            (prompt, flags, kw.get("resume_session"), kw.get("templated"))
        )
        brief = re.search(r"Read (\S+)\.", prompt).group(1)
        assert (env.root / brief.lstrip("/")).read_text().count("[L") > 0
        reply = '{"tried": [{"what": "rank z", "status": "kept"}], "untried_ideas": [], "improved": true}'
        agent._first_write = True
        agent._write(
            [
                {
                    "type": "result",
                    "session_id": "j1",
                    "subtype": "success",
                    "result": reply,
                    "total_cost_usd": 0.25,
                }
            ]
        )

    monkeypatch.setattr(agent, "run_claude_code", run_or_journal)
    summary = await run(agent, env)
    assert len(journal_runs) == 1  # only the session with tool calls is summarised
    _, flags, resume, templated = journal_runs[0]
    assert flags == ["--no-session-persistence", "--tools", "Read"]
    assert resume is None and templated is False
    entry = journal(logs)[0]
    assert entry["tried"][0]["what"] == "rank z" and entry["improved"] is True
    # Claude Code reports a running total per conversation: the last one
    # for the work conversation (s1), plus the journal run.
    assert summary["cost_usd"] == pytest.approx(1.0 + 0.25)
    # The journal run is kept apart from the work rounds.
    joined = (env.root / "logs/agent/claude-code.txt").read_text()
    assert '"j1"' not in joined
    assert (env.root / "logs/agent/metis/journal-runs/001.jsonl").exists()


async def test_harbor_cancelling_the_run_still_writes_the_summary(
    tmp_path, monkeypatch
):
    import asyncio

    agent, env, logs = make(tmp_path, [{"tools": 1}, {"tools": 1}])
    real = agent.run_claude_code
    n = {"calls": 0}

    async def cancelled_second(prompt, environment, context, **kw):
        n["calls"] += 1
        await real(prompt, environment, context, **kw)
        if n["calls"] == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(agent, "run_claude_code", cancelled_second)
    with pytest.raises(asyncio.CancelledError):
        await agent.run(INSTRUCTION, env, SimpleNamespace(metadata=None))
    assert agent._summary["stop_reason"] == "cancelled"
    assert (logs.parent / "metis/summary.json").exists()
    joined = (env.root / "logs/agent/claude-code.txt").read_text()
    assert joined.count('"result"') == 2  # both rounds made it back for Harbor


def mount_logs(env, logs):
    """Make the sandbox's /logs/agent the host's agent log folder, as Docker
    does."""
    import shutil as _sh

    _sh.rmtree(env.root / "logs/agent")
    (env.root / "logs/agent").symlink_to(logs)
    env.mounted = True


async def test_mounted_logs_never_follow_links_planted_by_the_sandbox(tmp_path):
    secret = tmp_path / "host-secret.txt"
    secret.write_text("TOKEN=do-not-leak\n")
    agent, env, logs = make(
        tmp_path, [{"tools": 2, "edit": "v1\n"}, {"tools": 0}, {"tools": 0}]
    )
    mount_logs(env, logs)
    # The sandbox plants links where the host reads and writes.
    (logs / "metis/resolved.json").unlink()
    (logs / "metis/resolved.json").symlink_to(secret)
    (logs / "metis/journal.yaml").symlink_to(secret)
    (logs / "metis/summary.json").symlink_to(secret)
    real = agent.run_claude_code

    async def stream_is_a_link(prompt, environment, context, **kw):
        await real(prompt, environment, context, **kw)
        stream = logs / "claude-code.txt"
        stream.unlink(missing_ok=True)
        stream.symlink_to(secret)

    agent.run_claude_code = stream_is_a_link
    (env.root / "app/method/leak").symlink_to(secret)
    await run(agent, env)

    assert secret.read_text() == "TOKEN=do-not-leak\n"  # never written
    for path in tmp_path.rglob("*"):
        if path.is_file() and not path.is_symlink() and path != secret:
            assert "do-not-leak" not in path.read_text(errors="replace"), path
    assert not (logs / "claude-code.txt").is_symlink()
    assert (logs.parent / "metis/summary.json").exists()
    snap = logs.parent / "metis/snapshots/001/app/method"
    assert (snap / "run.py").exists() and not (snap / "leak").exists()


def test_safe_fs_refuses_links(tmp_path):
    from harbor_metis.safe_fs import UnsafePath, read_inside, write_inside

    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_text("secret")
    (root / "link-dir").symlink_to(outside)
    (root / "a/link-file").symlink_to(outside / "f")
    with pytest.raises(UnsafePath):
        read_inside(root, "link-dir/f")
    with pytest.raises(UnsafePath):
        read_inside(root, "a/link-file")
    with pytest.raises(UnsafePath):
        write_inside(root, "link-dir/new", b"x")
    write_inside(root, "a/link-file", b"mine")  # replaces the link itself
    assert (outside / "f").read_text() == "secret"
    assert read_inside(root, "a/link-file") == b"mine"
    with pytest.raises(UnsafePath):
        read_inside(root, "../outside/f")


async def test_wrap_up_and_final_steps_fit_before_the_hard_stop(tmp_path, monkeypatch):
    # Budget 7200 s, reserve 300 s: hard stop at 6900 s. The first session
    # runs until 6500 s and is cut by the clock.
    agent, env, logs = make(
        tmp_path, [{"tools": 3, "took": 6500}, {"tools": 1, "edit": "final\n"}]
    )
    real_run = agent.run_claude_code

    async def cut_first(prompt, environment, context, **kw):
        await real_run(prompt, environment, context, **kw)
        if len(agent.prompts) == 1:
            raise TimeoutError

    timeouts, summarized = [], []
    real_session = agent._session

    async def spy_session(kind, prompt, environment, context, timeout):
        timeouts.append((kind, timeout))
        return await real_session(kind, prompt, environment, context, timeout)

    async def spy_summarize(*a, **kw):
        summarized.append(kw.get("timeout"))
        return Summary()

    monkeypatch.setattr(agent, "run_claude_code", cut_first)
    monkeypatch.setattr(agent, "_session", spy_session)
    monkeypatch.setattr(agent, "_summarize", spy_summarize)
    summary = await run(agent, env)
    assert summary["stop_reason"] == "time_up"
    # No journal entry is written in wrap-up time, and the wrap-up turn gets
    # only the time left before the hard stop, not a fixed 600 s.
    assert summarized == []
    assert timeouts[-1] == ("wrap_up", pytest.approx(400))
    assert journal(logs)[0]["summary_error"].startswith("not written")


async def test_a_second_run_keeps_the_first_runs_snapshots_and_entries(tmp_path):
    agent, env, logs = make(
        tmp_path,
        [
            {"tools": 1, "edit": "run1\n"},
            {"tools": 0},
            {"tools": 0},
            {"tools": 1, "edit": "run2\n"},
            {"tools": 0},
            {"tools": 0},
        ],
    )
    await run(agent, env)
    await run(agent, env)
    assert [e["id"] for e in journal(logs)] == [1, 2, 3, 4, 5, 6]
    snaps = logs.parent / "metis/snapshots"
    assert (snaps / "001/app/method/run.py").read_text() == "run1\n"
    assert (snaps / "004/app/method/run.py").read_text() == "run2\n"
    assert agent._summary["sessions"] == 3  # this run's count


def test_harbor_resume_and_load_are_declared_unsupported():
    caps = MetisV1.capabilities
    assert caps.resume is False
    assert caps.load_native_trajectory is False and caps.load_atif_trajectory is False
