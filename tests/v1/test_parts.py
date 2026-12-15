"""The small parts: stream parsing, snapshot hashing, journal, settings."""

import json

import pytest
from pydantic import ValidationError

from harbor_metis.v1.journal import (
    Entry,
    Journal,
    SessionRef,
    SnapshotRef,
    TranscriptRef,
    parse_summary,
)
from harbor_metis.v1.sessions import digest, parse_session
from harbor_metis.v1.settings import load_settings
from harbor_metis.v1.snapshots import changed_files, file_hashes, tree_hash


def line(**event):
    return json.dumps(event)


def test_parse_session_counts_tools_models_and_cost():
    lines = [
        "not json",
        line(type="system", subtype="init", session_id="abc"),
        line(
            type="assistant",
            session_id="abc",
            message={
                "id": "m1",
                "model": "claude-fable-5-2",
                "content": [{"type": "text", "text": "hi"}],
            },
        ),
        line(
            type="assistant",
            session_id="abc",
            message={
                "id": "m1",
                "model": "claude-fable-5-2",
                "content": [{"type": "tool_use", "name": "Bash", "input": {}}],
            },
        ),
        line(
            type="assistant",
            session_id="abc",
            message={
                "id": "m2",
                "model": "claude-opus-5",
                "content": [{"type": "tool_use", "name": "Bash", "input": {}}],
            },
        ),
        line(type="system", subtype="compact_boundary", session_id="abc"),
        line(type="result", session_id="abc", subtype="success", total_cost_usd=4.5),
    ]
    info = parse_session(lines)
    assert info.session_id == "abc"
    assert info.tool_calls == 2 and info.assistant_messages == 2
    assert info.models == {"claude-fable-5-2": 1, "claude-opus-5": 1}
    assert info.compactions == 1 and info.cost_usd == 4.5 and not info.errored


def test_error_result_is_flagged():
    info = parse_session(
        [line(type="result", subtype="error_during_execution", is_error=True)]
    )
    assert info.errored


def test_digest_numbers_lines_from_the_whole_stream_and_stays_small():
    lines = [
        line(type="assistant", message={"content": [{"type": "text", "text": "plan"}]}),
        line(
            type="assistant",
            message={
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": "python run.py"},
                    }
                ]
            },
        ),
        line(
            type="user",
            message={
                "content": [
                    {"type": "tool_result", "content": "score 0.61 " + "x" * 50000}
                ]
            },
        ),
    ]
    text = digest(lines, first_line=101, max_chars=4000)
    assert "[L101] AGENT: plan" in text and "[L102] CALL Bash" in text
    assert "[L103] RESULT: score 0.61" in text and len(text) <= 4000


def test_snapshot_hashes_and_changes(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a/x.py").write_text("1")
    (tmp_path / "y.txt").write_text("2")
    first = file_hashes(tmp_path)
    (tmp_path / "a/x.py").write_text("changed")
    (tmp_path / "z.txt").write_text("new")
    (tmp_path / "y.txt").unlink()
    second = file_hashes(tmp_path)
    assert changed_files(first, second) == ["a/x.py", "y.txt", "z.txt"]
    assert tree_hash(first) != tree_hash(second)
    assert tree_hash(second) == tree_hash(file_hashes(tmp_path))


def test_parse_summary_reads_json_inside_other_text():
    text = (
        'Here it is:\n{"tried": [{"what": "ridge", "status": "kept", "result": '
        '{"metric": "auc", "value": 0.7, "held_out": true, "source": {"transcript_line": 40}}}],'
        ' "untried_ideas": ["gp"], "improved": true}\nDone.'
    )
    summary = parse_summary(text)
    assert (
        summary.tried[0].result.value == 0.7
        and summary.tried[0].result.held_out is True
    )
    assert summary.improved is True and summary.untried_ideas == ["gp"]
    with pytest.raises(ValueError):
        parse_summary("no json here")


def test_fill_matches_format_and_leaves_other_braces():
    from harbor_metis.common import fill

    template = 'P:{previous} T:{transcript} {{"a": 1}} {other} {'
    assert fill(template, previous="(none)", transcript="x") == (
        'P:(none) T:x {"a": 1} {other} {'
    )
    real = "x {time_left} y {{z}}"
    assert fill(real, time_left="1 h") == real.format(time_left="1 h")


def entry(i, improved):
    return Entry(
        id=i,
        session=SessionRef(
            kind="resume", end_reason="model_stopped", started="a", ended="b"
        ),
        snapshot=SnapshotRef(path=f"/metis/snapshots/{i:03d}"),
        transcript=TranscriptRef(path="/logs/agent/claude-code.txt", lines=[1, 2]),
        improved=improved,
    )


def test_journal_is_yaml_and_counts_the_stale_streak(tmp_path):
    import yaml

    journal = Journal(tmp_path / "metis/journal.yaml")
    for i, improved in enumerate([True, False, None, False, False], start=1):
        journal.add(entry(i, improved))
    doc = yaml.safe_load(journal.host_path.read_text())
    data = doc["entries"]
    assert [e["id"] for e in data] == [1, 2, 3, 4, 5]
    assert data[0]["snapshot"]["path"] == "/metis/snapshots/001"
    assert journal.stale_streak() == 2


def test_settings_layers_and_strings_from_the_command_line(tmp_path):
    override = {"limits": {"max_declines": 3}, "paths": {"sandbox_dir": "/work/metis"}}
    settings = load_settings(
        override, time_budget_sec="7200", deliverables="/app/method, /app/out"
    )
    assert settings.limits.time_budget_sec == 7200 and settings.limits.max_declines == 3
    assert settings.limits.wrap_up_sec == 600
    assert settings.paths.deliverables == ["/app/method", "/app/out"]
    assert settings.paths.sandbox_dir == "/work/metis"
    assert "{time_left}" in settings.template("continue")
    with pytest.raises(ValidationError):
        load_settings(
            {"limits": {"no_such_setting": 1}}, time_budget_sec=1, deliverables="/x"
        )


def test_usage_is_summed_once_per_message_and_turn_limit_is_not_an_error():
    lines = [
        line(
            type="assistant",
            message={
                "id": "m1",
                "model": "x",
                "content": [],
                "usage": {"input_tokens": 5, "output_tokens": 1},
            },
        ),
        line(
            type="assistant",
            message={
                "id": "m1",
                "model": "x",
                "content": [],
                "usage": {"input_tokens": 5, "output_tokens": 9},
            },
        ),
        line(
            type="assistant",
            message={
                "id": "m2",
                "model": "x",
                "content": [],
                "usage": {"input_tokens": 7, "cache_read_input_tokens": 100},
            },
        ),
        line(type="result", subtype="error_max_turns", is_error=True),
    ]
    info = parse_session(lines)
    assert info.usage["input_tokens"] == 12 and info.usage["output_tokens"] == 9
    assert info.usage["cache_read_input_tokens"] == 100
    assert not info.errored


def test_journal_header_names_the_best_version_and_untried_ideas(tmp_path):
    import yaml

    journal = Journal(tmp_path / "journal.yaml")
    for i, (improved, ideas) in enumerate(
        [(True, ["gp"]), (True, ["gp", "mixture"]), (False, ["stacking"])], start=1
    ):
        e = entry(i, improved)
        e.untried_ideas = ideas
        journal.add(e)
    doc = yaml.safe_load(journal.host_path.read_text())
    assert doc["best_so_far"] == {"entry": 2, "snapshot": "/metis/snapshots/002"}
    assert doc["untried_ideas"] == ["stacking", "gp", "mixture"]
    assert list(doc) == ["best_so_far", "untried_ideas", "entries"]


@pytest.mark.parametrize(
    "override, message",
    [
        ("/etc/metis.yaml", "must be a mapping"),
        ({"templates": {"continue": "/etc/hosts.txt"}}, "outside"),
        ({"templates": {"continue": "../../../../etc/hosts.txt"}}, "outside"),
        ({"templates": {"continue": "templates/nope.md"}}, "not a file"),
        ({"paths": {"host_dir": "/etc"}}, "host_dir"),
        ({"paths": {"host_dir": "../x"}}, "host_dir"),
        ({"paths": {"sandbox_dir": "/metis; rm -rf /"}}, "plain"),
    ],
)
def test_settings_never_reach_host_files(override, message):
    with pytest.raises((ValueError, ValidationError), match=message):
        settings = load_settings(override, time_budget_sec=3600, deliverables="/app/m")
        for name in settings.templates:
            settings.template(name)


def test_a_path_without_a_file_suffix_is_only_text():
    settings = load_settings(
        {"templates": {"continue": "/proc/self/environ"}},
        time_budget_sec=3600,
        deliverables="/app/m",
    )
    assert settings.template("continue") == "/proc/self/environ"  # never read


def test_a_template_may_be_inline_text():
    settings = load_settings(
        {"templates": {"continue": "Keep going, {time_left} left."}},
        time_budget_sec=3600,
        deliverables="/app/m",
    )
    assert settings.template("continue") == "Keep going, {time_left} left."


def test_total_snapshot_size_is_capped(tmp_path):
    import logging

    from harbor_metis.v1.snapshots import Snapshot, Snapshotter

    snap = Snapshotter(
        tmp_path, "/metis", ["/app/m"], 100, logging.getLogger("t"), max_total_mb=1
    )
    folders = []
    for i in range(1, 4):
        d = tmp_path / "snapshots" / f"{i:03d}"
        d.mkdir(parents=True)
        (d / "f.bin").write_bytes(b"x" * 600_000)
        folders.append(d)
    snap._last = Snapshot(index=3, host_path=folders[-1], sandbox_path="", tree_hash="")
    snap._prune()
    assert [p.exists() for p in folders] == [False, False, True]


def test_a_budget_with_no_working_time_is_refused():
    with pytest.raises(ValidationError, match="leaves"):
        load_settings(None, time_budget_sec=900, deliverables="/app/m")
    load_settings(None, time_budget_sec=1200, deliverables="/app/m")


@pytest.mark.parametrize(
    "paths",
    [
        {"sandbox_dir": "/logs/agent/metis"},
        {"sandbox_dir": "/"},
        {"sandbox_dir": "/etc/metis"},
        {"deliverables": "/logs/agent"},
        {"deliverables": "/proc/1"},
    ],
)
def test_paths_on_shared_or_system_folders_are_refused(paths):
    deliverables = paths.pop("deliverables", "/app/m")
    with pytest.raises(ValidationError, match="must not"):
        load_settings({"paths": paths}, time_budget_sec=3600, deliverables=deliverables)
