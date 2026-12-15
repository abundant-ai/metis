"""The commands, run for real against a temp folder."""

import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

TOOL = Path(__file__).resolve().parents[2] / "src/harbor_metis/v2/tools/metis_tool.py"


def setup(tmp_path, budget=None, paths=None):
    work = tmp_path / "app/method"
    work.mkdir(parents=True)
    (work / "run.py").write_text("v1\n")
    home = tmp_path / "metis"
    home.mkdir()
    shutil.copy(TOOL, home / "metis_tool.py")
    config = {
        "paths": paths or [str(work)],
        "snapshots_dir": str(home / "snapshots"),
        "work_dir": str(home / "work"),
        "record_dir": str(tmp_path / "logs/metis"),
        "time_budget_sec": budget,
    }
    (home / "config.json").write_text(json.dumps(config))
    assert run(home, "init").returncode == 0
    return work, home, tmp_path / "logs/metis"


def run(home, *args, python=sys.executable):
    return subprocess.run(
        [python, str(home / "metis_tool.py"), *args], capture_output=True, text=True
    )


def record(rec):
    return yaml.safe_load((rec / "snapshots.yaml").read_text())


def test_snapshot_saves_a_copy_and_a_structured_entry(tmp_path):
    work, home, rec = setup(tmp_path, budget=3 * 3600 + 300)
    out = run(
        home,
        "snapshot",
        "--what",
        "first: salt rule",
        "--metric",
        "macro_f1",
        "--value",
        "0.61",
        "--held-out",
        "yes",
        "--next",
        "try per-batch thresholds",
    )
    assert out.returncode == 0, out.stderr
    assert "Saved snapshot 1" in out.stdout and "Time left: 3 h" in out.stdout
    (work / "run.py").write_text("v2\n")
    (work / "extra.py").write_text("x\n")
    run(home, "snapshot", "--what", 'tuned: "quoted" idea', "--status", "dropped")
    first, second = record(rec)
    assert first["result"] == {"metric": "macro_f1", "value": 0.61, "held_out": True}
    assert first["next_ideas"] == ["try per-batch thresholds"]
    assert first["status"] == "kept" and first["time_left"].startswith("3 h")
    assert second["what"] == 'tuned: "quoted" idea' and "result" not in second
    assert {Path(f).name for f in second["files_changed"]} == {"run.py", "extra.py"}
    saved = Path(first["path"]) / str(work).lstrip("/") / "run.py"
    assert saved.read_text() == "v1\n"  # the earlier version can be copied back


def test_snapshots_lists_the_record_and_works_through_symlinks(tmp_path):
    _, home, _ = setup(tmp_path)
    assert "No snapshots yet" in run(home, "snapshots").stdout
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("snapshot", "snapshots"):
        (bin_dir / name).symlink_to(home / "metis_tool.py")
    out = subprocess.run(
        [
            sys.executable,
            str(bin_dir / "snapshot"),
            "--what",
            "via link",
            "--metric",
            "auc",
            "--value",
            "0.7",
            "--held-out",
            "no",
        ],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr
    listing = subprocess.run(
        [sys.executable, str(bin_dir / "snapshots")], capture_output=True, text=True
    ).stdout
    assert "via link" in listing and "auc=0.7" in listing and "Time left" not in listing


def test_bad_arguments_are_refused(tmp_path):
    _, home, _ = setup(tmp_path)
    assert "together" in run(home, "snapshot", "--what", "x", "--metric", "auc").stderr
    out = run(home, "snapshot", "--what", "x", "--metric", "auc", "--value", "nan")
    assert out.returncode != 0 and "finite" in out.stderr


def test_the_start_time_is_stamped_once(tmp_path):
    _, home, rec = setup(tmp_path, budget=7200)
    first = json.loads((rec / "state.json").read_text())["start"]
    time.sleep(0.05)
    assert run(home, "init").returncode == 0  # a retry or a resumed run
    assert json.loads((rec / "state.json").read_text())["start"] == first


def test_a_failed_snapshot_leaves_nothing_behind_and_the_next_one_works(tmp_path):
    work, home, rec = setup(tmp_path)
    secret = work / "locked.bin"
    secret.write_text("x")
    secret.chmod(0)
    if os.access(secret, os.R_OK):
        pytest.skip("running as root: cannot make a file unreadable")
    out = run(home, "snapshot", "--what", "will fail")
    assert out.returncode != 0 and "Traceback" not in out.stderr
    assert not list((home / "snapshots").glob("*"))
    secret.chmod(0o644)
    assert run(home, "snapshot", "--what", "works now").returncode == 0
    assert [e["id"] for e in record(rec)] == [1]


def test_special_files_are_skipped_and_missing_work_is_an_error(tmp_path):
    work, home, rec = setup(tmp_path)
    os.mkfifo(work / "pipe")
    (work / "link").symlink_to("run.py")
    assert run(home, "snapshot", "--what", "with a fifo").returncode == 0
    saved = Path(record(rec)[0]["path"]) / str(work).lstrip("/")
    assert not (saved / "pipe").exists() and (saved / "link").is_symlink()
    shutil.rmtree(work)
    out = run(home, "snapshot", "--what", "nothing there")
    assert out.returncode != 0 and "nothing to save" in out.stderr


def test_parallel_snapshots_all_succeed_with_distinct_ids(tmp_path):
    _, home, rec = setup(tmp_path)
    with ThreadPoolExecutor(8) as pool:
        outs = list(
            pool.map(lambda i: run(home, "snapshot", "--what", f"p{i}"), range(8))
        )
    assert all(o.returncode == 0 for o in outs), [o.stderr for o in outs]
    assert sorted(e["id"] for e in record(rec)) == list(range(1, 9))


def test_odd_text_keeps_the_record_readable(tmp_path):
    _, home, rec = setup(tmp_path)
    odd = "tab\there \x7f del\nnewline: {brace} 'quote' #hash ünïcode"
    assert (
        run(home, "snapshot", "--what", odd, "--next", "- dash: idea").returncode == 0
    )
    entry = record(rec)[0]
    assert "\n" not in entry["what"] and "ünïcode" in entry["what"]
    assert entry["next_ideas"] == ["- dash: idea"]


def test_a_damaged_index_line_is_skipped(tmp_path):
    _, home, rec = setup(tmp_path)
    run(home, "snapshot", "--what", "one")
    with (rec / "index.jsonl").open("a") as f:
        f.write("{not json\n")
    assert run(home, "snapshot", "--what", "two").returncode == 0
    assert [e["what"] for e in record(rec)] == ["one", "two"]


def test_unchanged_files_are_stored_once(tmp_path):
    work, home, rec = setup(tmp_path)
    (work / "big.bin").write_bytes(os.urandom(1 << 20))
    run(home, "snapshot", "--what", "a")
    (work / "run.py").write_text("v2\n")
    run(home, "snapshot", "--what", "b")
    a, b = (Path(e["path"]) / str(work).lstrip("/") / "big.bin" for e in record(rec))
    assert a.stat().st_ino == b.stat().st_ino  # hardlinked, not copied
    assert record(rec)[1]["files_changed"] == [str(work).lstrip("/") + "/run.py"]


def test_a_saved_copy_edited_later_is_not_linked_into_new_snapshots(tmp_path):
    work, home, rec = setup(tmp_path)
    (work / "big.bin").write_bytes(b"original")
    run(home, "snapshot", "--what", "a")
    first = Path(record(rec)[0]["path"]) / str(work).lstrip("/") / "big.bin"
    assert not os.access(first, os.W_OK) or os.geteuid() == 0  # saved read-only
    os.chmod(first, 0o644)
    first.write_bytes(b"tampered")  # an in-place edit of the saved copy
    run(home, "snapshot", "--what", "b")
    second = Path(record(rec)[1]["path"]) / str(work).lstrip("/") / "big.bin"
    assert second.read_bytes() == b"original"
    assert second.stat().st_ino != first.stat().st_ino


@pytest.mark.parametrize("version", ["3.8"])
def test_the_tool_runs_on_an_old_python(tmp_path, version):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("needs uv to fetch an old python")
    found = subprocess.run(
        [uv, "python", "find", version], capture_output=True, text=True
    )
    if found.returncode != 0:
        pytest.skip(f"python {version} is not installed")
    _, home, rec = setup(tmp_path, budget=3600)
    old = found.stdout.strip()
    out = run(home, "snapshot", "--what", "old python", python=old)
    assert out.returncode == 0, out.stderr
    assert "old python" in run(home, "snapshots", python=old).stdout
