"""What both agents share."""

import json

import pytest

from harbor_metis import MetisV1, MetisV2
from harbor_metis.common import MetisOptions, check_paths, deep_merge


@pytest.mark.parametrize("cls, name", [(MetisV1, "metis-v1"), (MetisV2, "metis-v2")])
def test_both_agents_share_options_names_and_records(tmp_path, cls, name):
    agent = cls(
        logs_dir=tmp_path / "agent",
        model_name="anthropic/claude-opus-5-5",
        deliverables="/app/method",
        time_budget_sec=3600,
    )
    assert agent.name() == name and cls.options_model is MetisOptions
    resolved = json.loads((tmp_path / "agent/metis/resolved.json").read_text())
    assert resolved["agent"] == name
    assert resolved["settings"]["paths"]["deliverables"] == ["/app/method"]


def test_merge_rule():
    base = {"a": {"x": 1, "y": 2}, "b": {"z": 3}, "c": 1}
    out = deep_merge(base, {"a": {"x": 9}, "b": None, "c": 2})
    assert out == {"a": {"x": 9, "y": 2}, "c": 2}
    with pytest.raises(ValueError, match="mapping"):
        deep_merge(base, {"a": 3})


@pytest.mark.parametrize(
    "deliverables, sandbox, message",
    [
        ([], "/metis", "empty"),
        (["app"], "/metis", "absolute"),
        (["/metis/x"], "/metis", "contain"),
    ],
)
def test_path_checks(deliverables, sandbox, message):
    with pytest.raises(ValueError, match=message):
        check_paths(deliverables, sandbox)
