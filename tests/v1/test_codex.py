"""metis-v1-codex: the Codex stream reader, and the loop driven by a scripted
Codex that writes `codex exec --json` events like the real one."""

import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from test_loop import FakeEnv

from harbor_metis.v1.codex import MetisV1Codex
from harbor_metis.v1.codex_stream import (
    digest_codex,
    estimate_codex_cost,
    parse_codex,
    usage_delta,
)

INSTRUCTION = "Improve the method in /app/method."


def ev(**event) -> str:
    return json.dumps(event)


def item(kind, item_type, item_id, **fields) -> str:
    return ev(type=kind, item={"id": item_id, "type": item_type, **fields})


def session_lines(
    thread="t1", tools=2, text="done", usage=None, ended=True, failed=False
):
    lines = [
        ev(type="thread.started", thread_id=thread),
        item("item.completed", "error", "w0", message="Model metadata not found"),
        ev(type="turn.started"),
        ev(type="error", message="Reconnecting... 1/5"),
    ]
    for i in range(tools):
        lines.append(item("item.started", "command_execution", f"c{i}", command="ls"))
        lines.append(
            item(
                "item.completed",
                "command_execution",
                f"c{i}",
                command="ls",
                aggregated_output="a\nb",
                exit_code=0,
            )
        )
    lines.append(item("item.completed", "reasoning", "r1", text="thinking"))
    lines.append(item("item.completed", "agent_message", "m1", text=text))
    if failed:
        lines.append(ev(type="turn.failed", error={"message": "401"}))
    elif ended:
        lines.append(
            ev(
                type="turn.completed",
                usage=usage
                or {
                    "input_tokens": 1000,
                    "cached_input_tokens": 600,
                    "output_tokens": 100,
                },
            )
        )
    return lines


# --------------------------------------------------------------- the reader


def test_reader_counts_tool_items_and_ignores_warnings_and_reconnects():
    info = parse_codex(["not json", *session_lines(tools=3)], "openai/gpt-x")
    assert info.session_id == "t1"
    assert info.tool_calls == 3  # started and completed count once
    assert info.assistant_messages == 1 and info.models == {"openai/gpt-x": 1}
    assert info.result["result"] == "done" and not info.errored
    assert info.usage["input_tokens"] == 1000 and info.usage["output_tokens"] == 100
    # The usage is the conversation's running total: the last turn's, not a sum.
    again = parse_codex(session_lines() + session_lines(usage={"input_tokens": 3}))
    assert again.usage["input_tokens"] == 3


def test_a_failed_turn_is_an_error_and_a_cut_turn_has_no_result():
    assert parse_codex(session_lines(failed=True)).errored
    cut = parse_codex(session_lines(ended=False))
    assert cut.result is None and cut.tool_calls == 2 and not cut.errored


def test_a_started_tool_that_never_finished_still_counts():
    lines = [
        ev(type="thread.started", thread_id="t"),
        item("item.started", "command_execution", "c9", command="sleep 9"),
    ]
    assert parse_codex(lines).tool_calls == 1


def test_real_codex_output_reads():
    """A real `codex exec --json` stream from an Oddish trial, shortened."""
    lines = (Path(__file__).parent / "data/codex_exec.jsonl").read_text().splitlines()
    info = parse_codex(lines, "openai/gpt-6.2-sol")
    assert info.session_id == "01a27757-4af3-7761-bbbe-7b9ae45fd856"
    assert info.tool_calls == 9 and info.assistant_messages == 2
    assert info.result is not None and not info.errored
    assert info.usage["cached_input_tokens"] == 734433


def test_digest_keeps_line_numbers_and_cuts_long_output():
    lines = session_lines(tools=1)
    text = digest_codex(lines, first_line=10, max_chars=10_000)
    assert "[L15] CALL shell: ls" in text and "RESULT (exit 0): a\nb" in text
    assert "AGENT: done" in text and "thinking" not in text
    big = [
        item(
            "item.completed",
            "command_execution",
            f"c{i}",
            command="cat",
            aggregated_output="x" * 5000,
            exit_code=0,
        )
        for i in range(50)
    ]
    assert len(digest_codex(big, 1, 20_000)) <= 20_100


def test_cost_uses_litellm_prices_and_is_none_for_unknown_models():
    usage = parse_codex(session_lines()).usage
    assert estimate_codex_cost(usage, "openai/gpt-4o") > 0
    assert estimate_codex_cost(usage, "openai/not-a-model-xyz") is None


# ------------------------------------------------------------------ the loop


class ScriptedCodex(MetisV1Codex):
    """metis-v1-codex with `codex exec` replaced by a script of sessions.

    Each step: tools, edit, took, text, failed, ended, raises, thread.
    Journal runs (`--ephemeral`) answer with `summary` (a dict).
    """

    def start(self, env, script, summary=None):
        self.env, self.script = env, list(script)
        self.calls: list[dict] = []
        self.summary_reply = summary or {"tried": [{"what": "x"}], "improved": True}
        self.now = 0.0
        self._clock = lambda: self.now

        async def sleep(seconds):
            self.now += seconds

        self._sleep = sleep
        self.killed = 0
        self.thread_counter = 0
        # Codex's running total per conversation: 1000 input tokens a session.
        self.totals: dict[str, int] = {}

    async def run_codex(
        self,
        prompt,
        environment,
        context,
        *,
        resume_session=None,
        templated=True,
        one_off_flags=None,
    ):
        flags = list(one_off_flags or [])
        self.calls.append({"prompt": prompt, "resume": resume_session, "flags": flags})
        out = self.env.root / "logs/agent/codex.txt"
        if "--ephemeral" in flags:
            self.now += 20
            lines = [
                ev(type="thread.started", thread_id=f"journal-{len(self.calls)}"),
                item(
                    "item.completed",
                    "agent_message",
                    "j1",
                    text=json.dumps(self.summary_reply),
                ),
                ev(type="turn.completed", usage={"input_tokens": 10}),
            ]
            out.write_text("\n".join(lines) + "\n")  # tee overwrites
            return
        step = self.script.pop(0) if self.script else {"tools": 0}
        self.now += step.get("took", 60)
        if "edit" in step:
            (self.env.root / "app/method/run.py").write_text(step["edit"])
        if resume_session and not step.get("lose_conversation"):
            thread = resume_session
        else:
            self.thread_counter += 1
            thread = step.get("thread", f"t{self.thread_counter}")
        self.totals[thread] = self.totals.get(thread, 0) + 1000
        lines = session_lines(
            thread=thread,
            tools=step.get("tools", 0),
            text=step.get("text", "ok"),
            ended=step.get("ended", True),
            failed=step.get("failed", False),
            usage={
                "input_tokens": self.totals[thread],
                "cached_input_tokens": 0,
                "output_tokens": self.totals[thread] // 10,
            },
        )
        out.write_text("\n".join(lines) + "\n")
        if "raises" in step:
            raise step["raises"]

    async def _kill_agent(self, environment):
        self.killed += 1


def make(tmp_path, script, summary=None, **limits):
    env = FakeEnv(tmp_path / "sandbox")
    logs = tmp_path / "trial" / "agent"
    logs.mkdir(parents=True)
    agent = ScriptedCodex(
        logs_dir=logs,
        model_name="openai/gpt-4o",
        metis={
            "limits": {"time_budget_sec": 7200, **limits},
            "paths": {"deliverables": ["/app/method"]},
        },
    )
    agent.start(env, script, summary)
    return agent, env, logs


async def run(agent, env):
    await agent.run(INSTRUCTION, env, SimpleNamespace(metadata=None))
    return agent._summary


def journal(logs):
    return yaml.safe_load((logs.parent / "metis/journal.yaml").read_text())["entries"]


def work_calls(agent):
    return [c for c in agent.calls if "--ephemeral" not in c["flags"]]


async def test_sessions_resume_the_thread_and_journal_runs_leave_none(tmp_path):
    agent, env, logs = make(
        tmp_path,
        [
            {"tools": 3, "edit": "v1\n"},
            {"tools": 2, "edit": "v2\n"},
            {"tools": 0},
            {"tools": 0},
        ],
    )
    summary = await run(agent, env)
    assert summary["stop_reason"] == "declined" and summary["sessions"] == 4
    work = work_calls(agent)
    assert work[0]["prompt"] == INSTRUCTION and work[0]["resume"] is None
    # Every later session continues the first thread, never a journal run.
    assert [c["resume"] for c in work[1:]] == ["t1", "t1", "t1"]
    journal_runs = [c for c in agent.calls if "--ephemeral" in c["flags"]]
    assert len(journal_runs) == 2  # sessions with tool calls only
    assert "Do not change any file" in journal_runs[0]["prompt"]
    entries = journal(logs)
    assert [e["id"] for e in entries] == [1, 2, 3, 4]
    assert entries[0]["improved"] is True and entries[0]["tried"][0]["what"] == "x"
    assert entries[0]["session"]["tool_calls"] == 3
    snaps = logs.parent / "metis/snapshots"
    assert (snaps / "002/app/method/run.py").read_text() == "v2\n"
    # Codex's usage is a running total per conversation: four sessions of
    # 1000 new input tokens each, plus two journal runs of 10, count once.
    assert agent.reported_tokens() == {"input": 4020, "cache": 0, "output": 400}
    assert summary["cost_usd"] == pytest.approx(
        estimate_codex_cost(
            Counter(input_tokens=4020, output_tokens=400), "openai/gpt-4o"
        )
    )
    # Harbor's codex.txt holds the rounds of the work sessions, joined.
    joined = (env.root / "logs/agent/codex.txt").read_text()
    assert joined.count('"turn.completed"') == 4


async def test_a_timeout_past_the_hard_stop_kills_codex_without_a_wrap_up(tmp_path):
    agent, env, logs = make(
        tmp_path,
        [{"tools": 2, "took": 7000, "raises": TimeoutError(), "ended": False}],
    )
    summary = await run(agent, env)
    assert summary["stop_reason"] == "time_up" and agent.killed == 1
    work = work_calls(agent)
    # The clock passed the hard stop, so no wrap-up turn fits.
    assert len(work) == 1


async def test_wrap_up_continues_the_thread(tmp_path):
    agent, env, logs = make(
        tmp_path,
        [
            {"tools": 2, "took": 6000, "raises": TimeoutError(), "ended": False},
            {"tools": 1, "edit": "final\n"},
        ],
    )
    summary = await run(agent, env)
    assert summary["stop_reason"] == "time_up" and agent.killed == 1
    work = work_calls(agent)
    assert work[1]["resume"] == "t1" and "time is up" in work[1]["prompt"]
    assert journal(logs)[-1]["session"]["kind"] == "wrap_up"
    newest = logs.parent / f"metis/snapshots/{summary['newest_snapshot']:03d}"
    assert (newest / "app/method/run.py").read_text() == "final\n"


async def test_a_failed_turn_is_retried_in_the_same_thread(tmp_path):
    agent, env, logs = make(
        tmp_path,
        [{"tools": 1}, {"failed": True, "tools": 0}, {"tools": 1}, {"tools": 0}, {}],
    )
    await run(agent, env)
    entries = journal(logs)
    assert entries[1]["session"]["end_reason"] == "crashed"
    assert work_calls(agent)[2]["resume"] == "t1"


async def test_a_cut_session_without_a_thread_starts_fresh(tmp_path):
    agent, env, logs = make(tmp_path, [{"tools": 0, "thread": ""}, {"tools": 0}])
    agent.script[0]["raises"] = RuntimeError("boom")
    await run(agent, env)
    assert work_calls(agent)[1]["resume"] is None


async def test_a_resume_that_comes_back_as_a_new_conversation_starts_fresh(
    tmp_path,
):
    agent, env, logs = make(
        tmp_path,
        [{"tools": 1}, {"tools": 1, "lose_conversation": True}, {"tools": 0}, {}],
    )
    summary = await run(agent, env)
    work = work_calls(agent)
    assert work[1]["resume"] == "t1"  # asked to continue, got t2 instead
    # The next session starts over with the task rather than continuing t2.
    assert work[2]["resume"] is None and INSTRUCTION in work[2]["prompt"]
    assert summary["lost_conversations"] == 1


def test_usage_counts_only_the_growth_of_a_conversation():
    first = Counter(input_tokens=1000, cached_input_tokens=0, output_tokens=10)
    later = Counter(input_tokens=2500, cached_input_tokens=800, output_tokens=30)
    assert usage_delta(first, None) == first
    assert usage_delta(later, first) == Counter(
        input_tokens=1500, cached_input_tokens=800, output_tokens=20
    )
    # A smaller total is a new conversation under a reused id: count it all.
    assert usage_delta(first, later) == first


def test_cost_uses_base_rates_not_the_long_context_tier():
    import litellm

    tiered = [
        m
        for m, p in litellm.model_cost.items()
        if m.startswith("gpt-") and any("above" in k for k in p)
    ]
    if not tiered:
        pytest.skip("no tiered OpenAI price in this LiteLLM")
    name = tiered[0]
    price = litellm.model_cost[name]
    usage = Counter(input_tokens=900_000, cached_input_tokens=0, output_tokens=0)
    assert estimate_codex_cost(usage, name) == pytest.approx(
        900_000 * price["input_cost_per_token"]
    )


def test_a_pricing_model_prices_a_private_deployment(tmp_path):
    agent = MetisV1Codex(
        logs_dir=tmp_path / "agent",
        model_name="openai/my-azure-deployment",
        deliverables="/app/m",
        time_budget_sec=3600,
        pricing_model="openai/gpt-4o",
    )
    info = parse_codex(session_lines())
    assert agent._estimate_cost(info) > 0


def test_codex_agent_is_registered_and_refuses_resume():
    from harbor_metis import MetisV1Codex as exported

    assert exported is MetisV1Codex and MetisV1Codex.name() == "metis-v1-codex"
    caps = MetisV1Codex.capabilities
    assert caps.resume is False and caps.load_native_trajectory is False


@pytest.mark.parametrize("window", [None, 200000])
def test_compaction_window_reaches_codex_only_when_set(tmp_path, window):
    agent = MetisV1Codex(
        logs_dir=tmp_path / "agent",
        model_name="openai/gpt-4o",
        deliverables="/app/m",
        time_budget_sec=3600,
        metis={"compaction": {"window_tokens": window}},
    )
    flags = agent.extra_cli_flags()
    if window:
        assert flags == ["-c", "model_auto_compact_token_limit=200000"]
    else:
        assert flags == []


def _objects(schema):
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            yield schema
        for value in schema.values():
            yield from _objects(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from _objects(value)


def test_summary_schema_is_strict_and_matches_the_journal():
    from harbor_metis.v1.codex import SUMMARY_SCHEMA
    from harbor_metis.v1.journal import Summary

    # OpenAI's strict mode: every property required, nothing else allowed.
    for obj in _objects(SUMMARY_SCHEMA):
        assert obj["additionalProperties"] is False
        assert sorted(obj["required"]) == sorted(obj["properties"])
    # The schema's fields are the journal's.
    assert set(SUMMARY_SCHEMA["properties"]) == set(Summary.model_fields)
    reply = {
        "tried": [
            {
                "what": "x",
                "status": "kept",
                "result": {
                    "metric": "f1",
                    "value": 0.6,
                    "held_out": True,
                    "source": {"transcript_line": 3},
                },
                "evidence": ["a.csv"],
            },
            {"what": "y", "status": "failed", "result": None, "evidence": []},
        ],
        "untried_ideas": ["z"],
        "improved": None,
    }
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(reply, SUMMARY_SCHEMA)
    assert Summary.model_validate(reply).tried[0].result.value == 0.6


async def test_journal_runs_are_held_to_the_schema(tmp_path):
    agent, env, logs = make(tmp_path, [{"tools": 1}, {"tools": 0}, {"tools": 0}])
    await run(agent, env)
    journal_runs = [c for c in agent.calls if "--ephemeral" in c["flags"]]
    path = "/metis/summary.schema.json"
    assert journal_runs and journal_runs[0]["flags"][-2:] == ["--output-schema", path]
    saved = json.loads((env.root / path.lstrip("/")).read_text())
    assert saved["required"] == ["tried", "untried_ideas", "improved"]
