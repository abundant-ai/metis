"""The loop, driven through every case with a scripted Claude and a local
folder standing in for the sandbox."""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from harbor_metis import MetisV1
from harbor_metis.v1.journal import Summary, Tried

INSTRUCTION = "Improve the method in /app/method."


class FakeEnv:
    """A sandbox that is a local folder. Paths map under `root`."""

    def __init__(self, root: Path):
        self.root = root
        self.dead = False
        (root / "app/method").mkdir(parents=True)
        (root / "app/method/run.py").write_text("v0\n")
        (root / "logs/agent").mkdir(parents=True)

    def _p(self, path) -> Path:
        return self.root / str(path).lstrip("/")

    def is_path_mounted(self, *_):
        return False

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        if self.dead:
            raise RuntimeError("sandbox is gone")
        rc, out = 0, ""
        if command.startswith("du -sm "):
            path = self._p(command.split()[2].strip("'"))
            out = "1\n" if path.exists() else ""
        elif command.startswith("test -d "):
            rc = 0 if self._p(command.split()[2].strip("'")).is_dir() else 1
        elif command.startswith("test -e "):
            rc = 0 if self._p(command.split()[2].strip("'")).exists() else 1
        elif command.startswith("mkdir -p "):
            for part in command.split()[2:]:
                self._p(part.strip("'")).mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(return_code=rc, stdout=out, stderr="")

    async def download_dir(self, source, target):
        if self.dead:
            raise RuntimeError("sandbox is gone")
        shutil.copytree(self._p(source), target, dirs_exist_ok=True)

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

    async def _claude(self, prompt, environment, context, *, resume):
        step = self.script.pop(0) if self.script else {"tools": 0}
        self.prompts.append(prompt)
        self.kinds.append("resume" if resume else "new")
        self._append_stream = True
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
        self._resume_session_id = sid

    def _write(self, events):
        path = self.env.root / "logs/agent/claude-code.txt"
        with path.open("a") as f:
            for e in events:
                f.write(json.dumps(e) + "\n")

    async def _kill_claude(self, environment):
        self.killed += 1

    async def _summarize(self, lines, first_line):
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
    return yaml.safe_load((logs / "metis/journal.yaml").read_text())["entries"]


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
    assert (logs / "metis/snapshots/002/app/method/run.py").read_text() == "v2\n"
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
    real = agent._claude

    async def slow_first(prompt, environment, context, *, resume):
        calls["n"] += 1
        if calls["n"] == 1:
            await real(prompt, environment, context, resume=resume)
            raise TimeoutError
        await real(prompt, environment, context, resume=resume)

    monkeypatch.setattr(agent, "_claude", slow_first)
    summary = await run(agent, env)
    assert summary["stop_reason"] == "time_up"
    assert agent.killed == 1
    assert "Your time is up" in agent.prompts[1] and agent.kinds[1] == "resume"
    assert journal(logs)[-1]["session"]["kind"] == "wrap_up"
    assert (logs / "metis/snapshots/002/app/method/run.py").read_text() == "final\n"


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
    assert summary["graded_from_host_copy"]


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


async def test_stream_is_appended_after_the_first_session(tmp_path):
    agent, _, _ = make(tmp_path, [])
    first = agent._build_claude_command("'x'", "")
    agent._append_stream = True
    later = agent._build_claude_command("'x'", "")
    assert "| tee -a " not in first and "| tee -a " in later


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
    real = agent._claude
    n = {"calls": 0}

    async def cut(prompt, environment, context, *, resume):
        n["calls"] += 1
        await real(prompt, environment, context, resume=resume)
        if n["calls"] == 1:
            agent._resume_session_id = None  # Harbor never saw the session id
            raise TimeoutError

    monkeypatch.setattr(agent, "_claude", cut)
    summary = await run(agent, env)
    assert summary["stop_reason"] == "time_up"
    assert n["calls"] == 2 and agent.kinds[1] == "resume"


async def test_turn_limit_exit_is_a_normal_stop_not_a_crash(tmp_path, monkeypatch):
    agent, env, logs = make(tmp_path, [{"tools": 2}, {"tools": 0}, {"tools": 0}])
    real = agent._claude
    n = {"calls": 0}

    async def limited(prompt, environment, context, *, resume):
        n["calls"] += 1
        await real(prompt, environment, context, resume=resume)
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

    monkeypatch.setattr(agent, "_claude", limited)
    summary = await run(agent, env)
    assert journal(logs)[0]["session"]["end_reason"] == "model_stopped"
    assert summary["stop_reason"] == "declined"
