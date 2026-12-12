"""Numbered copies of the deliverable, kept on the host.

The host copy is the one that counts: the sandbox cannot change it, and it
is what gets graded if the sandbox dies. A second copy is put in the sandbox
so the agent can compare or copy back an earlier version with plain commands.
"""

import hashlib
import logging
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harbor_metis.safe_fs import copy_tree_inside, drop_links


@dataclass
class Snapshot:
    index: int
    host_path: Path
    sandbox_path: str
    tree_hash: str
    files_changed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    # Index of the earlier snapshot with the same content, if any.
    same_as: int | None = None


def file_hashes(root: Path) -> dict[str, str]:
    """sha256 of every regular file under root, by relative path."""
    out: dict[str, str] = {}
    if not root.exists():
        return out
    for path in sorted(
        p for p in root.rglob("*") if p.is_file() and not p.is_symlink()
    ):
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        out[path.relative_to(root).as_posix()] = h.hexdigest()
    return out


def tree_hash(hashes: dict[str, str]) -> str:
    h = hashlib.sha256()
    for rel, digest in sorted(hashes.items()):
        h.update(f"{rel}\0{digest}\n".encode())
    return h.hexdigest()


def changed_files(old: dict[str, str], new: dict[str, str]) -> list[str]:
    return sorted(rel for rel in set(old) | set(new) if old.get(rel) != new.get(rel))


class Snapshotter:
    def __init__(
        self,
        host_dir: Path,
        sandbox_dir: str,
        deliverables: list[str],
        max_mb: int,
        logger: logging.Logger,
        max_total_mb: int | None = None,
    ):
        self._host_dir = host_dir / "snapshots"
        self._sandbox_dir = f"{sandbox_dir.rstrip('/')}/snapshots"
        self._deliverables = deliverables
        self._max_mb = max_mb
        self._max_total_mb = max_total_mb
        self._logger = logger
        self._last: Snapshot | None = None
        self._last_hashes: dict[str, str] = {}

    @property
    def newest(self) -> Snapshot | None:
        return self._last

    @property
    def sandbox_dir(self) -> str:
        return self._sandbox_dir

    def host_copy_of(self, snapshot: Snapshot, deliverable: str) -> Path:
        return snapshot.host_path / deliverable.lstrip("/")

    async def _size_mb(self, environment: Any, path: str) -> int | None:
        result = await environment.exec(
            f"du -sm {shlex.quote(path)} 2>/dev/null | cut -f1", user="root"
        )
        try:
            return int(str(result.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None

    async def take(self, environment: Any, index: int) -> Snapshot:
        """Copy the deliverables to the host as snapshot `index`.

        A snapshot that failed part-way is removed, so the newest snapshot on
        the host is always a complete one. Raises when nothing could be read.
        """
        target = self._host_dir / f"{index:03d}"
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        skipped: list[str] = []
        try:
            for path in self._deliverables:
                size = await self._size_mb(environment, path)
                if size is None:
                    skipped.append(f"{path}: missing")
                    continue
                if size > self._max_mb:
                    skipped.append(
                        f"{path}: {size} MB is over the {self._max_mb} MB cap"
                    )
                    continue
                dest = target / path.lstrip("/")
                is_dir = await environment.exec(
                    f"test -d {shlex.quote(path)}", user="root"
                )
                if is_dir.return_code == 0:
                    dest.mkdir(parents=True, exist_ok=True)
                    await environment.download_dir(path, dest)
                else:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    await environment.download_file(path, dest)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise
        # A copied link could point at a host file. Drop them all, so nothing
        # later (hashing, mirroring, grading, upload) reads through one.
        skipped += [f"{rel}: link, not kept" for rel in drop_links(target)]
        hashes = file_hashes(target)
        if not hashes:
            shutil.rmtree(target, ignore_errors=True)
            raise RuntimeError(f"snapshot {index} is empty ({'; '.join(skipped)})")
        snapshot = Snapshot(
            index=index,
            host_path=target,
            sandbox_path=f"{self._sandbox_dir}/{index:03d}",
            tree_hash=tree_hash(hashes),
            files_changed=changed_files(self._last_hashes, hashes),
            skipped=skipped,
        )
        if self._last is not None and self._last.tree_hash == snapshot.tree_hash:
            # Same content: keep one copy and point to it.
            shutil.rmtree(target, ignore_errors=True)
            snapshot.same_as = self._last.same_as or self._last.index
            snapshot.host_path = self._last.host_path
            snapshot.sandbox_path = self._last.sandbox_path
        else:
            try:
                await environment.exec(
                    f"mkdir -p {shlex.quote(snapshot.sandbox_path)}", user="root"
                )
                await environment.upload_dir(target, snapshot.sandbox_path)
            except Exception as e:  # the host copy is the one that counts
                self._logger.warning(f"Could not mirror snapshot {index}: {e}")
        self._last, self._last_hashes = snapshot, hashes
        self._prune()
        return snapshot

    def _prune(self) -> None:
        """Remove the oldest host snapshots, never the newest, until all of
        them together fit in max_total_mb."""
        if self._max_total_mb is None or not self._host_dir.exists():
            return
        folders = sorted(p for p in self._host_dir.iterdir() if p.is_dir())
        keep = self._last.host_path if self._last else None

        def size_mb(path: Path) -> float:
            return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) / 2**20

        sizes = {p: size_mb(p) for p in folders}
        total = sum(sizes.values())
        for path in folders:
            if total <= self._max_total_mb:
                break
            if path == keep:
                continue
            shutil.rmtree(path, ignore_errors=True)
            total -= sizes[path]
            self._logger.warning(
                f"Removed host snapshot {path.name} to stay under "
                f"{self._max_total_mb} MB"
            )

    def place_for_grading(self, artifacts_dir: Path) -> list[Path]:
        """Put the newest snapshot in the trial's artifacts folder.

        Used only when the sandbox is gone or unreachable, for a verifier
        that runs in its own environment. The artifacts folder may be shared
        with the sandbox, so files are written without following links.
        """
        placed: list[Path] = []
        if self._last is None:
            return placed
        for path in self._deliverables:
            source = self.host_copy_of(self._last, path)
            rel = path.lstrip("/")
            if not source.exists() or (artifacts_dir / rel).exists():
                continue
            try:
                if copy_tree_inside(source, artifacts_dir, rel):
                    placed.append(artifacts_dir / rel)
            except OSError as e:
                self._logger.warning(f"Could not place {path} for grading: {e}")
        return placed
