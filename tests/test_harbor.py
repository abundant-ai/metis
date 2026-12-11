"""Metis through Harbor's real Claude Code run(), against a fake sandbox that
records commands. This is the path that differs between Harbor versions, so
the flags are checked in the command Harbor actually sends."""

import json
from types import SimpleNamespace

import pytest

from harbor_metis import MetisV1, MetisV2
from harbor_metis.base import init_event


class RecordingEnv:
    """Accepts every sandbox call and records the shell commands."""

    def __init__(self):
        self.commands: list[str] = []

    def __getattr__(self, name):
        async def accept(*args, **kwargs):
            return SimpleNamespace(return_code=0, stdout="", stderr="")

        return accept

    async def exec(self, command, **kwargs):
        self.commands.append(command)
        return SimpleNamespace(return_code=0, stdout="", stderr="")


def make(cls, tmp_path, **kwargs):
    return cls(
        logs_dir=tmp_path / "agent",
        model_name="anthropic/claude-opus-5-5",
        deliverables="/app/method",
        time_budget_sec=3600,
        **kwargs,
    )


async def claude_command(agent, **kwargs) -> str:
    env = RecordingEnv()
    await agent.run_claude_code("task", env, SimpleNamespace(metadata=None), **kwargs)
    found = [c for c in env.commands if "claude --verbose" in c]
    assert len(found) == 1, env.commands
    return found[0]


async def test_v2_subagents_and_note_reach_claude_code(tmp_path):
    command = await claude_command(make(MetisV2, tmp_path))
    assert "--agents " in command and '"explorer"' in command and '"digger"' in command
    assert "--append-system-prompt " in command


async def test_no_subagents_means_no_flag(tmp_path):
    command = await claude_command(make(MetisV2, tmp_path, metis={"subagents": None}))
    assert "--agents" not in command


@pytest.mark.parametrize("cls", [MetisV1, MetisV2])
async def test_resume_continues_and_a_new_run_does_not(tmp_path, cls):
    agent = make(cls, tmp_path)
    fresh = await claude_command(agent)
    assert "--continue" not in fresh and "--resume" not in fresh
    resumed = await claude_command(agent, resume_session="abc")
    assert "--continue" in resumed or "--resume abc" in resumed
    # Nothing carries over to the next run.
    again = await claude_command(agent)
    assert "--continue" not in again and "--resume" not in again


def test_v2_health_reads_the_main_start_event(tmp_path):
    agent = make(MetisV2, tmp_path)
    stream = tmp_path / "agent/claude-code.txt"
    sub = {
        "type": "system",
        "subtype": "init",
        "parent_tool_use_id": "t1",
        "agents": [],
    }
    main = {"type": "system", "subtype": "init", "model": "m", "agents": ["explorer"]}
    stream.write_text("\n".join(json.dumps(e) for e in (sub, main)) + "\n")
    assert init_event(stream.read_text().splitlines())["agents"] == ["explorer"]
    health = agent.health()
    assert health["ok"] is False and health["subagents_missing"] == ["digger"]


def test_v2_health_without_a_stream_is_not_ok(tmp_path):
    assert make(MetisV2, tmp_path).health() == {"stream": "missing"}


def test_resolved_records_the_harbor_build(tmp_path):
    for cls in (MetisV1, MetisV2):
        make(cls, tmp_path / cls.__name__)
        saved = json.loads(
            (tmp_path / cls.__name__ / "agent/metis/resolved.json").read_text()
        )
        assert saved["harbor"].get("version")
