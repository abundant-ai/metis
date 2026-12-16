"""Metis through Harbor's real Claude Code run(), against a fake sandbox that
records commands. This is the path that differs between Harbor versions, so
the flags are checked in the command Harbor actually sends."""

import json
from pathlib import Path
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
    assert make(MetisV2, tmp_path).health() == {"ok": False, "stream": "missing"}


def test_resolved_records_the_harbor_build(tmp_path):
    for cls in (MetisV1, MetisV2):
        make(cls, tmp_path / cls.__name__)
        saved = json.loads(
            (tmp_path / cls.__name__ / "agent/metis/resolved.json").read_text()
        )
        assert saved["harbor"].get("version")


class EnvRecordingEnv(RecordingEnv):
    def __init__(self):
        super().__init__()
        self.envs: list[dict] = []

    async def exec(self, command, **kwargs):
        self.envs.append(dict(kwargs.get("env") or {}))
        return await super().exec(command, **kwargs)


async def test_harbor_private_attributes_still_do_what_metis_needs(tmp_path):
    from harbor_metis.base import HARBOR_PRIVATE_ATTRIBUTES

    agent = make(MetisV1, tmp_path)
    for name in HARBOR_PRIVATE_ATTRIBUTES:
        assert hasattr(agent, name), f"Harbor no longer has {name}"
    # _resolved_env_vars: reaches the Claude Code run.
    agent.set_claude_env("METIS_PROBE", "1")
    env = EnvRecordingEnv()
    await agent.run_claude_code("task", env, SimpleNamespace(metadata=None))
    claude = [
        e
        for c, e in zip(env.commands, env.envs, strict=True)
        if "claude --verbose" in c
    ]
    assert claude and claude[0].get("METIS_PROBE") == "1"


async def test_one_off_flags_apply_to_one_run_only(tmp_path):
    agent = make(MetisV1, tmp_path)
    journal = await claude_command(
        agent, one_off_flags=["--no-session-persistence", "--tools", "Read"]
    )
    assert "--no-session-persistence" in journal and "--tools Read" in journal
    after = await claude_command(agent)
    assert "--no-session-persistence" not in after and "--tools" not in after


def test_kill_script_stops_claude_and_not_itself(tmp_path):
    import shutil
    import subprocess
    import time

    from harbor_metis.v1.agent import KILL_CLAUDE

    if not shutil.which("python3") or not Path("/proc/self/cmdline").exists():
        pytest.skip("needs /proc and python3")
    fake = subprocess.Popen(
        [
            "python3",
            "-c",
            "import time; time.sleep(120)",
            "claude",
            "--verbose",
            "--output-format=stream-json",
        ]
    )
    bystander = subprocess.Popen(["python3", "-c", "import time; time.sleep(120)"])
    try:
        time.sleep(0.5)
        done = subprocess.run(
            ["sh", "-c", KILL_CLAUDE], capture_output=True, timeout=60
        )
        assert done.returncode == 0
        assert fake.wait(timeout=10) is not None
        assert bystander.poll() is None  # other processes are left alone
    finally:
        for p in (fake, bystander):
            if p.poll() is None:
                p.kill()


def test_v2_tool_files_stay_root_owned(tmp_path):
    script = make(MetisV2, tmp_path).install_script()
    assert "a+rwX" not in script
    assert "chmod 644 /metis/config.json /logs/agent/metis/state.json" in script
    assert "chmod 1777 /metis/snapshots /metis/work /logs/agent/metis" in script


# ------------------------------------------------------------------- Codex


def make_codex(tmp_path, **kwargs):
    from harbor_metis import MetisV1Codex

    return MetisV1Codex(
        logs_dir=tmp_path / "agent",
        model_name="openai/gpt-4o",
        deliverables="/app/method",
        time_budget_sec=3600,
        **kwargs,
    )


class CodexEnv(RecordingEnv):
    """Answers Harbor's uid/gid probe for the Codex home."""

    async def exec(self, command, **kwargs):
        self.commands.append(command)
        out = "\nCODEX_RUNTIME_ID 1000 1000\n" if "CODEX_RUNTIME_ID" in command else ""
        return SimpleNamespace(return_code=0, stdout=out, stderr="")


async def codex_command(agent, monkeypatch, **kwargs) -> str:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    env = CodexEnv()
    await agent.run_codex("task", env, SimpleNamespace(metadata=None), **kwargs)
    found = [c for c in env.commands if "codex exec" in c]
    assert len(found) == 1, env.commands
    return found[0]


async def test_codex_resume_continues_and_a_new_run_does_not(tmp_path, monkeypatch):
    agent = make_codex(tmp_path)
    fresh = await codex_command(agent, monkeypatch)
    assert "codex exec resume" not in fresh
    resumed = await codex_command(agent, monkeypatch, resume_session="t-1")
    # The Oddish Harbor resumes the newest conversation, newer ones the id.
    assert "codex exec resume --last " in resumed or "codex exec resume t-1 " in resumed
    again = await codex_command(agent, monkeypatch)
    assert "resume" not in again.split("--json")[0]


async def test_codex_journal_run_is_ephemeral_and_untemplated(tmp_path, monkeypatch):
    template = tmp_path / "t.j2"
    template.write_text("PREFIX {{ instruction }}")
    agent = make_codex(tmp_path, prompt_template_path=str(template))
    journal = await codex_command(
        agent, monkeypatch, templated=False, one_off_flags=["--ephemeral"]
    )
    assert "--ephemeral" in journal and "PREFIX" not in journal
    work = await codex_command(agent, monkeypatch)
    assert "--ephemeral" not in work and "PREFIX task" in work


async def test_codex_v2_flags_reach_the_command(tmp_path, monkeypatch):
    from harbor_metis import MetisV2Codex

    agent = MetisV2Codex(
        logs_dir=tmp_path / "agent",
        model_name="openai/gpt-4o",
        deliverables="/app/method",
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    env = CodexEnv()
    await agent.run("task", env, SimpleNamespace(metadata=None))
    (command,) = [c for c in env.commands if "codex exec" in c]
    flags, _, prompt = command.partition(" -- ")
    assert "developer_instructions=" in flags and prompt.startswith("task ")
    assert 'agents.digger.config_file="/metis/role-digger.toml"' in flags


async def test_codex_private_attributes_still_do_what_metis_needs(tmp_path):
    from harbor_metis.base import HARBOR_CODEX_PRIVATE_ATTRIBUTES

    agent = make_codex(tmp_path)
    for name in HARBOR_CODEX_PRIVATE_ATTRIBUTES:
        assert hasattr(agent, name), f"Harbor no longer has {name}"


def test_codex_kill_script_stops_codex_and_not_itself(tmp_path):
    import shutil
    import subprocess
    import time

    from harbor_metis.v1.codex import KILL_CODEX

    if not shutil.which("python3") or not Path("/proc/self/cmdline").exists():
        pytest.skip("needs /proc and python3")
    sleeper = ["python3", "-c", "import time; time.sleep(120)"]
    launcher = subprocess.Popen(
        [*sleeper, "/usr/lib/node_modules/@openai/codex/bin/codex.js", "exec", "--json"]
    )
    native = subprocess.Popen([*sleeper, "/opt/codex/codex", "exec", "--json"])
    # Mentions codex but is not a codex exec --json run.
    bystanders = [
        subprocess.Popen([*sleeper, "codex", "login"]),
        subprocess.Popen([*sleeper, "codex exec --json"]),
        subprocess.Popen(sleeper),
    ]
    try:
        time.sleep(0.5)
        done = subprocess.run(["sh", "-c", KILL_CODEX], capture_output=True, timeout=60)
        assert done.returncode == 0
        assert launcher.wait(timeout=10) is not None
        assert native.wait(timeout=10) is not None
        assert all(p.poll() is None for p in bystanders)
    finally:
        for p in (launcher, native, *bystanders):
            if p.poll() is None:
                p.kill()


def test_codex_report_and_cost_reach_the_context(tmp_path):
    agent = make_codex(tmp_path)
    agent._summary = {"stop_reason": "declined"}
    agent._cost_estimate = 1.5
    context = SimpleNamespace(metadata=None, cost_usd=None)
    agent.populate_context_post_run(context)
    assert context.cost_usd == 1.5
    assert context.metadata["metis"]["stop_reason"] == "declined"


async def test_codex_sessions_run_through_a_platform_wrapper(tmp_path, monkeypatch):
    """A platform's Codex wrapper placed after Metis in the bases (as Oddish
    does for its key forwarder) wraps every session."""
    from harbor.agents.installed.codex import Codex

    from harbor_metis import MetisV1Codex

    seen = []

    class Wrapper(Codex):
        async def run(self, instruction, environment, context):
            seen.append(instruction)
            await super().run(instruction, environment, context)

    class Platform(MetisV1Codex, Wrapper):
        pass

    agent = Platform(
        logs_dir=tmp_path / "agent",
        model_name="openai/gpt-4o",
        deliverables="/app/method",
        time_budget_sec=3600,
    )
    await codex_command(agent, monkeypatch, resume_session="t")
    assert seen == ["task"]
