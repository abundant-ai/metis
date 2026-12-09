"""The agent wiring: the system note, the subagents, settings and install."""

import json
from types import SimpleNamespace

import pytest

from harbor_looper import Looper
from harbor_looper.settings import load_settings


def make(tmp_path, **kwargs):
    kwargs.setdefault("deliverables", "/app/method")
    return Looper(
        logs_dir=tmp_path / "agent", model_name="anthropic/claude-opus-5-5", **kwargs
    )


def test_system_note_describes_the_tools_and_keeps_the_users_note(tmp_path):
    note = make(tmp_path).options.append_system_prompt
    for word in (
        "snapshot --what",
        "snapshots",
        "explorer",
        "digger",
        "/logs/agent/looper/snapshots.yaml",
        "held-out",
        "/app/method",
    ):
        assert word in note
    both = make(tmp_path, append_system_prompt="Be brief.").options.append_system_prompt
    assert both.startswith("Be brief.") and "snapshot --what" in both


async def test_the_note_survives_harbor_rebuilding_the_options(tmp_path):
    """Harbor rebuilds options from the original kwargs when a restricted
    network policy turns web tools off."""
    agent = make(tmp_path)

    class Quiet:
        async def exec(self, *a, **k):
            return SimpleNamespace(return_code=0, stdout="", stderr="")

        async def upload_file(self, *a, **k):
            pass

    await agent.set_web_tools_disabled(True, Quiet())
    assert "snapshot --what" in agent.options.append_system_prompt
    assert "--append-system-prompt" in agent.build_cli_flags()


def test_subagents_are_passed_to_claude_code(tmp_path):
    agent = make(tmp_path)
    assert set(agent._agents) == {"explorer", "digger"}
    # Both subagents get every tool, like the main agent.
    assert "tools" not in agent._agents["explorer"]
    assert "tools" not in agent._agents["digger"]
    explorer = agent._agents["explorer"]["prompt"]
    assert "why their results are where they are" in explorer
    assert "/looper/work/explorer-" in explorer and "$" not in explorer
    assert "/logs/agent/claude-code.txt" in agent._agents["explorer"]["prompt"]
    digger = agent._agents["digger"]["prompt"]
    assert (
        "mkdir -p /looper/work/<name> && cp -a /app/method /looper/work/<name>/"
        in digger
    )
    assert "Do not run `snapshot`" in digger and "quick check" in digger
    assert "$" not in digger
    command = agent._build_claude_command("'task'", "")
    assert "--agents '" in command and "--print" in command


def test_what_the_trial_ran_with_is_saved(tmp_path):
    make(tmp_path, time_budget_sec=3600)
    saved = json.loads((tmp_path / "agent/looper/resolved.json").read_text())
    assert saved["settings"]["time_budget_sec"] == 3600
    assert (
        "explorer" in saved["subagents"] and "snapshot --what" in saved["system_note"]
    )


def test_settings_layers_and_removal(tmp_path):
    agent = make(
        tmp_path,
        looper={"paths": {"sandbox_dir": "/work/lp"}, "subagents": {"digger": None}},
    )
    assert set(agent._agents) == {"explorer"}
    assert agent.layout.snapshots_dir == "/work/lp/snapshots"
    none = make(tmp_path, looper={"subagents": None})
    assert "--agents" not in none._build_claude_command("'task'", "")


def test_a_prompt_next_to_the_settings_file_is_used(tmp_path):
    (tmp_path / "note.md").write_text(
        "Custom note for $deliverables with {braces} and $unknown."
    )
    (tmp_path / "looper.yaml").write_text("system_note: note.md\n")
    agent = make(tmp_path, looper=str(tmp_path / "looper.yaml"))
    assert agent.options.append_system_prompt == (
        "Custom note for /app/method with {braces} and $unknown."
    )


@pytest.mark.parametrize(
    "bad, message",
    [
        ({"paths": {"deliverables": []}}, "empty"),
        ({"paths": {"deliverables": ["app/method"]}}, "absolute"),
        (
            {"paths": {"deliverables": ["/app"], "sandbox_dir": "/app/looper"}},
            "contain",
        ),
        ({"paths": {"deliverables": ["/looper/x"]}}, "contain"),
        (
            {"paths": {"deliverables": ["/app/method"]}, "time_budget_sec": -5},
            "greater",
        ),
        (
            {"paths": {"deliverables": ["/app/method"]}, "no_such_setting": 1},
            "no_such_setting",
        ),
        ({"paths": 3}, "mapping"),
    ],
)
def test_bad_settings_fail_early_with_a_reason(bad, message):
    with pytest.raises(ValueError, match=message):
        load_settings(bad)


def test_oversized_prompts_are_refused(tmp_path):
    (tmp_path / "big.md").write_text("x" * 40_000)
    with pytest.raises(ValueError, match="command line"):
        make(tmp_path, looper={"system_note": str(tmp_path / "big.md")})


class Env:
    """Records what configure() does."""

    def __init__(self, install_rc=0):
        self.calls, self.uploads, self.install_rc = [], [], install_rc
        self.default_user = None

    async def exec(self, command, user=None, **_):
        self.calls.append((user, command))
        rc = self.install_rc if command.startswith("set -e") else 0
        return SimpleNamespace(return_code=rc, stdout="", stderr="Looper needs python3")

    async def upload_file(self, source, target):
        self.uploads.append(target)


async def test_configure_installs_the_tool_and_checks_as_the_agent(
    tmp_path, monkeypatch
):
    agent = make(tmp_path, time_budget_sec=3600)
    seen = []

    async def as_agent(environment, command, **_):
        seen.append(command)

    monkeypatch.setattr(agent, "exec_as_agent", as_agent)
    env = Env()
    await agent.configure(env)
    assert env.uploads == ["/looper/looper_tool.py", "/looper/config.json"]
    config = json.loads((tmp_path / "agent/looper/tool-config.json").read_text())
    assert config == {
        "paths": ["/app/method"],
        "snapshots_dir": "/looper/snapshots",
        "work_dir": "/looper/work",
        "record_dir": "/logs/agent/looper",
        "time_budget_sec": 3600,
    }
    script = env.calls[-1][1]
    assert (
        "command -v python3" in script
        and "python3 /looper/looper_tool.py init" in script
    )
    assert "already exists in the image" in script
    assert seen == ["snapshots >/dev/null"]


async def test_a_failed_install_stops_the_trial_with_the_reason(tmp_path):
    agent = make(tmp_path)
    with pytest.raises(RuntimeError, match="python3"):
        await agent.configure(Env(install_rc=41))
