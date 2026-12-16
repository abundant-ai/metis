"""metis-v2 on Codex: the note, the role files, and what Codex reports."""

import json
import shlex
import tomllib
from types import SimpleNamespace

import pytest

from harbor_metis import MetisV2, MetisV2Codex
from harbor_metis.v2.codex import role_toml, toml_string


def make(tmp_path, **kwargs):
    kwargs.setdefault("deliverables", "/app/method")
    return MetisV2Codex(
        logs_dir=tmp_path / "agent", model_name="openai/gpt-4o", **kwargs
    )


def overrides(agent) -> dict[str, str]:
    """The `-c key=value` flags as Codex reads them: values are TOML."""
    words = shlex.split(" ".join(agent.extra_cli_flags()))
    assert words[::2] == ["-c"] * (len(words) // 2)
    pairs = (word.split("=", 1) for word in words[1::2])
    return {key: tomllib.loads(f"v = {value}")["v"] for key, value in pairs}


def test_the_note_is_metis_v2s_plus_the_codex_part(tmp_path):
    note = overrides(make(tmp_path))["developer_instructions"]
    claude = MetisV2(
        logs_dir=tmp_path / "claude",
        model_name="anthropic/claude-opus-5-5",
        deliverables="/app/method",
    ).options.append_system_prompt
    assert note.startswith(claude + "\n\n")
    # Codex forbids subagents unless asked, and loses those still running.
    assert "You are asked to use these subagents" in note
    assert "wait_agent" in note and "is lost" in note
    assert "close_agent" in note


def test_the_request_also_replaces_codexs_later_message(tmp_path):
    key = "features.multi_agent_v2.multi_agent_mode_hint_text"
    assert "`explorer` and `digger`" in overrides(make(tmp_path))[key]
    assert key not in overrides(make(tmp_path, metis={"subagents": None}))


def test_the_trials_own_instructions_are_kept(tmp_path):
    agent = make(tmp_path, config={"developer_instructions": "Be brief."})
    note = overrides(agent)["developer_instructions"]
    assert note.startswith("Be brief.\n\n") and "snapshot --what" in note


def test_each_subagent_is_a_role_file(tmp_path):
    agent = make(tmp_path, metis={"subagents": {"digger": {"model": "gpt-x"}}})
    flags, files = overrides(agent), agent.extra_files()
    assert set(files) == {"/metis/role-explorer.toml", "/metis/role-digger.toml"}
    for name in ("explorer", "digger"):
        path = flags[f"agents.{name}.config_file"]
        role = tomllib.loads(files[path])
        assert role["name"] == name
        assert role["developer_instructions"] == agent._agents[name]["prompt"]
        assert role["description"] == agent._agents[name]["description"]
    assert tomllib.loads(files["/metis/role-digger.toml"])["model"] == "gpt-x"
    assert "model" not in tomllib.loads(files["/metis/role-explorer.toml"])
    # The explorer is pointed at Codex's transcript, not Claude Code's.
    assert "/logs/agent/codex.txt" in files["/metis/role-explorer.toml"]
    assert "claude-code.txt" not in files["/metis/role-explorer.toml"]


def test_toml_text_survives(tmp_path):
    text = "quote \" back \\ tab\t nl\n del\x7f nul\x01 é 🙂 'single' $HOME"
    assert tomllib.loads(f"v = {toml_string(text)}")["v"] == text
    role = role_toml("a", {"description": text, "prompt": text})
    assert tomllib.loads(role)["developer_instructions"] == text


@pytest.mark.parametrize(
    "subagents, message",
    [
        ({"digger": {"tools": ["Read"]}}, "cannot limit"),
        (
            {"a.b": {"description": "d", "prompt": "p", "tools": None, "model": None}},
            "role name",
        ),
    ],
)
def test_what_codex_cannot_do_is_refused(tmp_path, subagents, message):
    with pytest.raises(ValueError, match=message):
        make(tmp_path, metis={"subagents": subagents})


def test_resume_is_declared_unsupported():
    assert not MetisV2Codex.capabilities.resume
    assert MetisV2.capabilities.resume


async def test_configure_installs_the_role_files_for_root(tmp_path, monkeypatch):
    agent = make(tmp_path)
    uploads, commands = {}, []

    class Env:
        default_user = None

        async def exec(self, command, user=None, **_):
            commands.append((user, command))
            return SimpleNamespace(return_code=0, stdout="", stderr="")

        async def upload_file(self, source, target):
            uploads[target] = source.read_text()

    async def as_agent(*a, **k):
        pass

    monkeypatch.setattr(agent, "exec_as_agent", as_agent)
    await agent.configure(Env())
    assert agent.extra_files().items() <= uploads.items()
    user, script = commands[-1]
    assert user == "root" and "chown -R 0:0 /metis" in script
    for path in agent.extra_files():
        assert f"chmod 644 {path}" in script


def warning(where):
    message = f"Ignoring malformed agent role definition: bad file{where}"
    return {"type": "item.completed", "item": {"type": "error", "message": message}}


START = {"type": "thread.started", "thread_id": "t-1"}


def stream(tmp_path, *events):
    text = "\n".join(e if isinstance(e, str) else json.dumps(e) for e in events)
    (tmp_path / "agent/codex.txt").write_text(text)


def session(tmp_path, name, role=None, totals=()):
    """A Codex session file: its start, then one running total per reply."""
    spawn = {"parent_thread_id": "t-1", "agent_role": role}
    source = {"subagent": {"thread_spawn": spawn}} if role else "exec"
    events = [{"type": "session_meta", "payload": {"id": name, "source": source}}]
    for n in totals:
        usage = {"input_tokens": n, "cached_input_tokens": n // 2, "output_tokens": 1}
        info = {"total_token_usage": usage}
        events.append(
            {"type": "event_msg", "payload": {"type": "token_count", "info": info}}
        )
    folder = tmp_path / "agent/sessions/2026/12/16"
    folder.mkdir(parents=True, exist_ok=True)
    lines = "\n".join(json.dumps(e) for e in events)
    (folder / f"rollout-{name}.jsonl").write_text(lines)


def test_health_counts_the_subagents_by_role(tmp_path):
    agent = make(tmp_path)
    stream(tmp_path, "not json", '"text"', START)
    session(tmp_path, "main", totals=[10])
    for name, role in (("a", "digger"), ("b", "digger"), ("c", "explorer")):
        session(tmp_path, name, role)
    health = agent.metis_report()["health"]
    assert health["ok"] and health["subagents_started"] == {"digger": 2, "explorer": 1}
    assert json.loads((tmp_path / "agent/metis/health.json").read_text()) == health


@pytest.mark.parametrize(
    "where, ok",
    [
        (" at /metis/role-digger.toml", False),
        (": Permission denied (os error 13)", False),
        (" at /app/.codex/agents/digger.toml", True),  # the task's own
    ],
)
def test_health_reports_a_skipped_role_file_once(tmp_path, where, ok):
    agent = make(tmp_path)
    stream(tmp_path, START, warning(where), warning(where))
    health = agent.health()
    assert health["ok"] is ok and len(health["role_warnings"]) == (0 if ok else 1)


def test_health_without_a_run(tmp_path):
    agent = make(tmp_path)
    assert agent.health() == {"ok": False, "stream": "missing"}
    stream(tmp_path, "codex: not found")
    assert agent.health() == {"ok": False, "stream": "no start event"}


def test_odd_lines_do_not_break_the_report(tmp_path):
    agent = make(tmp_path)
    odd = ["[" * 100_000, "9" * 5000, '{"item": 3}', '{"payload": [1], "type": null}']
    stream(tmp_path, START, *odd)
    session(tmp_path, "main", totals=[10])
    with open(tmp_path / "agent/sessions/2026/12/16/rollout-main.jsonl", "a") as f:
        f.write("\n" + "\n".join(odd))
    assert agent.health()["ok"]
    assert agent.reported_tokens()["input"] == 10


def test_tokens_and_cost_survive_a_subagent_stopped_early(tmp_path):
    agent = make(tmp_path, pricing_model="openai/gpt-4o-mini")
    assert agent.reported_tokens() is None and agent.reported_cost_usd() is None
    session(tmp_path, "main", totals=[1000, 4000])
    session(tmp_path, "done", "digger", totals=[2000])
    session(tmp_path, "stopped", "digger")  # no reply yet
    context = SimpleNamespace(metadata=None)
    agent.populate_context_post_run(context)
    tokens = (context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens)
    assert tokens == (6000, 3000, 2)
    dearer = make(tmp_path)  # priced as the trial's own model
    assert 0 < context.cost_usd < dearer.reported_cost_usd()
