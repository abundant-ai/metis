#!/usr/bin/env python3
"""The metis-v2 commands, run by the agent inside the sandbox.

    snapshot --what "..." [--status kept] [--metric m --value 0.61 --held-out yes]
             [--next "an idea"]...
    snapshots [--yaml]

`snapshot` copies the work folders to a numbered folder and adds one entry to
the record. `snapshots` lists the record. Everything they need is in
config.json next to this file: which folders to save, where the snapshots and
the record go, and the time budget.

Design notes:
- index.jsonl is the source of truth. snapshots.yaml is a view rebuilt from it.
- A snapshot is built in a temp folder and renamed when complete, under a
  lock, so parallel calls and failed copies cannot leave a broken state.
- Files unchanged since the previous snapshot are hardlinked, not copied.
- Standard library only, Python 3.6 or newer.
"""

import argparse
import fcntl
import hashlib
import json
import math
import os
import shutil
import stat
import sys
import time
from datetime import datetime, timezone

# realpath: the commands are symlinks to this file from a bin folder.
HOME = os.path.dirname(os.path.realpath(__file__))
MAX_FILES_LISTED = 50
FREE_SPACE_MARGIN = 64 * 1024 * 1024


class ToolError(Exception):
    """A problem to report to the agent in one line, without a traceback."""


def load_config():
    with open(os.path.join(HOME, "config.json"), encoding="utf-8") as f:
        return json.load(f)


def fmt_duration(seconds):
    minutes = max(0, int(seconds // 60))
    hours, minutes = divmod(minutes, 60)
    return "%d h %d min" % (hours, minutes) if hours else "%d min" % minutes


def start_time(config):
    """When the run began, by the sandbox's own clock. Written once."""
    path = os.path.join(config["record_dir"], "state.json")
    try:
        with open(path, encoding="utf-8") as f:
            return float(json.load(f)["start"])
    except (OSError, ValueError, KeyError):
        return None


def time_left(config):
    budget, start = config.get("time_budget_sec"), start_time(config)
    if budget is None or start is None:
        return None
    return fmt_duration(start + budget - time.time())


def clean(text):
    """One printable line: control characters would break the YAML view."""
    return "".join(c if c.isprintable() else " " for c in str(text)).strip()


def q(value):
    """A YAML scalar. JSON strings, numbers, booleans and null are valid YAML
    once control characters are gone (see clean)."""
    return json.dumps(value, ensure_ascii=False)


def to_yaml(entries):
    if not entries:
        return "[]\n"
    lines = []
    for e in entries:
        lines.append("- id: %d" % e["id"])
        lines.append("  time: %s" % q(e["time"]))
        if e.get("time_left") is not None:
            lines.append("  time_left: %s" % q(e["time_left"]))
        lines.append("  path: %s" % q(e["path"]))
        lines.append(
            "  files_changed: [%s]" % ", ".join(q(f) for f in e["files_changed"])
        )
        if e.get("files_changed_total", 0) > len(e["files_changed"]):
            lines.append("  files_changed_total: %d" % e["files_changed_total"])
        lines.append("  what: %s" % q(e["what"]))
        lines.append("  status: %s" % e["status"])
        r = e.get("result")
        if r:
            lines.append(
                "  result: {metric: %s, value: %s, held_out: %s}"
                % (q(r["metric"]), q(r["value"]), q(r["held_out"]))
            )
        if e.get("next_ideas"):
            lines.append("  next_ideas:")
            lines.extend("    - %s" % q(idea) for idea in e["next_ideas"])
    return "\n".join(lines) + "\n"


def read_index(config):
    """The entries. A damaged line is skipped, not fatal."""
    path = os.path.join(config["record_dir"], "index.jsonl")
    entries = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and isinstance(entry.get("id"), int):
                    entries.append(entry)
    except OSError:
        pass
    return entries


def write_atomic(path, text):
    tmp = "%s.part-%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8", errors="replace") as f:
        f.write(text)
    os.replace(tmp, path)


def write_record(config, entries):
    base = config["record_dir"]
    write_atomic(
        os.path.join(base, "index.jsonl"),
        "".join(json.dumps(e) + "\n" for e in entries),
    )
    write_atomic(os.path.join(base, "snapshots.yaml"), to_yaml(entries))


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def walk_files(root):
    """Paths under root, relative to it, of regular files and symlinks.
    FIFOs, sockets and devices are skipped, as a version control tool would."""
    for base, dirs, files in os.walk(root):
        links = [d for d in dirs if os.path.islink(os.path.join(base, d))]
        for name in sorted(files) + links:
            full = os.path.join(base, name)
            mode = os.lstat(full).st_mode
            if stat.S_ISREG(mode) or stat.S_ISLNK(mode):
                yield os.path.relpath(full, root)


def plan_files(config):
    """(key in the snapshot, source path) for everything to save."""
    plan = []
    for source in config["paths"]:
        top = source.lstrip("/")
        if os.path.isdir(source) and not os.path.islink(source):
            plan += [
                (os.path.join(top, rel), os.path.join(source, rel))
                for rel in walk_files(source)
            ]
        elif os.path.lexists(source):
            plan.append((top, source))
    return plan


def next_id(config, entries):
    """One past the highest id in the record or on disk, so a folder left by
    a failed run is never reused."""
    used = [e["id"] for e in entries]
    try:
        used += [int(n) for n in os.listdir(config["snapshots_dir"]) if n.isdigit()]
    except OSError:
        pass
    return max(used) + 1 if used else 1


def load_hashes(folder):
    try:
        with open(folder + ".hashes.json", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def read_only(path):
    """Clear the write bits, so an in-place edit of a saved file (which a
    hardlink would share with other snapshots) fails for a non-root user."""
    mode = os.stat(path).st_mode & 0o7777
    os.chmod(path, mode & ~0o222)


def build_snapshot(config, tmp, previous_dir, previous):
    """Copy the work into tmp and return {key: content id}. A file is
    hardlinked from the previous snapshot only when that saved copy still
    holds exactly the current content. Hashes are of the saved copies."""
    plan = plan_files(config)
    if not plan:
        raise ToolError(
            "nothing to save: none of %s exists or holds a file"
            % ", ".join(config["paths"])
        )
    hashes, to_copy, needed = {}, [], 0
    for key, full in plan:
        if os.path.islink(full):
            hashes[key] = "link:" + os.readlink(full)
        else:
            hashes[key] = sha256(full)
            if previous.get(key) != hashes[key]:
                needed += os.path.getsize(full)
        to_copy.append((key, full))
    free = shutil.disk_usage(config["snapshots_dir"]).free
    if needed + FREE_SPACE_MARGIN > free:
        raise ToolError(
            "not enough disk space for a snapshot: need %d MB, %d MB free"
            % (needed >> 20, free >> 20)
        )
    for key, full in to_copy:
        dest = os.path.join(tmp, key)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.islink(full):
            os.symlink(os.readlink(full), dest)
            continue
        saved = os.path.join(previous_dir, key) if previous_dir else None
        if (
            saved
            and previous.get(key) == hashes[key]
            and os.path.isfile(saved)
            and not os.path.islink(saved)
            and sha256(saved) == hashes[key]
        ):
            try:
                os.link(saved, dest)
                continue
            except OSError:
                pass
        shutil.copy2(full, dest)
        # The work may have changed since it was hashed: record what was saved.
        hashes[key] = sha256(dest)
        read_only(dest)
    return hashes


def cmd_snapshot(argv):
    p = argparse.ArgumentParser(
        prog="snapshot", description="Save the current version."
    )
    p.add_argument(
        "--what", required=True, help="One sentence: what this version is or tried."
    )
    p.add_argument("--status", choices=["kept", "dropped", "failed"], default="kept")
    p.add_argument("--metric", help="Name of the score you measured.")
    p.add_argument("--value", type=float, help="The score.")
    p.add_argument(
        "--held-out",
        choices=["yes", "no", "unknown"],
        default="unknown",
        help="yes if the score is on data the method was not fitted or tuned on.",
    )
    p.add_argument(
        "--next", action="append", default=[], help="An idea not tried yet. Repeatable."
    )
    a = p.parse_args(argv)
    if (a.metric is None) != (a.value is None):
        p.error("give --metric and --value together")
    if a.value is not None and not math.isfinite(a.value):
        p.error("--value must be a finite number")

    config = load_config()
    snapshots = config["snapshots_dir"]
    os.makedirs(snapshots, exist_ok=True)
    os.makedirs(config["record_dir"], exist_ok=True)
    with open(os.path.join(config["record_dir"], ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # parallel callers take turns
        entries = read_index(config)
        index = next_id(config, entries)
        target = os.path.join(snapshots, "%03d" % index)
        tmp = "%s.tmp-%d" % (target, os.getpid())
        previous_dir = entries[-1]["path"] if entries else None
        previous = load_hashes(previous_dir) if previous_dir else {}
        try:
            hashes = build_snapshot(config, tmp, previous_dir, previous)
            os.rename(tmp, target)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        write_atomic(target + ".hashes.json", json.dumps(hashes))
        changed = sorted(
            k for k in set(hashes) | set(previous) if hashes.get(k) != previous.get(k)
        )
        entry = {
            "id": index,
            "time": datetime.now(timezone.utc).isoformat(timespec="minutes"),
            "time_left": time_left(config),
            "path": target,
            "files_changed": changed[:MAX_FILES_LISTED],
            "files_changed_total": len(changed),
            "what": clean(a.what),
            "status": a.status,
            "result": None
            if a.metric is None
            else {
                "metric": clean(a.metric),
                "value": a.value,
                "held_out": {"yes": True, "no": False, "unknown": None}[a.held_out],
            },
            "next_ideas": [clean(i) for i in a.next if clean(i)],
        }
        write_record(config, entries + [entry])
    print("Saved snapshot %d at %s (%d files changed)." % (index, target, len(changed)))
    left = time_left(config)
    if left is not None:
        print("Time left: %s." % left)


def cmd_snapshots(argv):
    p = argparse.ArgumentParser(
        prog="snapshots", description="List the saved versions."
    )
    p.add_argument("--yaml", action="store_true", help="Print the full record.")
    a = p.parse_args(argv)
    config = load_config()
    entries = read_index(config)
    if a.yaml:
        sys.stdout.write(to_yaml(entries))
    elif not entries:
        print("No snapshots yet.")
    else:
        print("id  status   held-out  score                 what")
        for e in entries:
            r = e.get("result") or {}
            held = (
                {True: "yes", False: "no", None: "?"}[r.get("held_out")] if r else "-"
            )
            score = "%s=%s" % (r["metric"], r["value"]) if r else "-"
            print(
                "%-3d %-8s %-9s %-21s %s"
                % (e["id"], e["status"], held, score[:21], e["what"])
            )
        print("Full record: %s" % os.path.join(config["record_dir"], "snapshots.yaml"))
    left = time_left(config)
    if left is not None:
        print("Time left: %s." % left)


def cmd_init(_argv):
    """Create the folders and stamp the start time once. A later call (a
    retry or a resumed run) keeps the first stamp, so the deadline never moves."""
    config = load_config()
    for key in ("record_dir", "snapshots_dir", "work_dir"):
        os.makedirs(config[key], exist_ok=True)
    state = os.path.join(config["record_dir"], "state.json")
    if not os.path.exists(state):
        write_atomic(state, json.dumps({"start": time.time()}))
    print("ok")


COMMANDS = {"snapshot": cmd_snapshot, "snapshots": cmd_snapshots, "init": cmd_init}


def main():
    name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
    if name not in COMMANDS and args and args[0] in COMMANDS:
        name, args = args[0], args[1:]
    if name not in COMMANDS:
        sys.exit("usage: snapshot ... | snapshots [--yaml]")
    try:
        COMMANDS[name](args)
    except ToolError as e:
        sys.exit("%s: %s" % (name, e))
    except OSError as e:
        sys.exit("%s failed: %s" % (name, e))


if __name__ == "__main__":
    main()
