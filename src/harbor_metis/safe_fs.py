"""Host file access in folders the sandbox can also write.

On a mounted environment (Docker) the agent log folder is shared with the
sandbox, so code in the sandbox can put links there that point at the host's
own files. Everything Metis reads from or writes to such a folder goes
through these helpers. They walk the path one part at a time without
following links, and only touch regular files, so a planted link is refused
instead of followed.
"""

import os
import stat
from pathlib import Path, PurePosixPath

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class UnsafePath(OSError):
    """A path part was a link or not the expected kind of file."""


def _parts(rel: str) -> list[str]:
    path = PurePosixPath(rel)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise UnsafePath(f"not a plain relative path: {rel!r}")
    return list(path.parts)


def _open_dir(root: Path, parts: list[str], create: bool) -> int:
    """An fd for root/parts..., never following a link on the way."""
    fd = os.open(root, _DIR_FLAGS)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                except FileExistsError:
                    pass
            try:
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except OSError as e:
                raise UnsafePath(f"{part!r} under {root} is not a folder: {e}") from e
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_inside(root: Path, rel: str) -> bytes:
    """Bytes of the regular file root/rel. Refuses links anywhere on the way."""
    *dirs, name = _parts(rel)
    dir_fd = _open_dir(root, dirs, create=False)
    try:
        try:
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd
            )
        except OSError as e:
            if isinstance(e, FileNotFoundError):
                raise
            raise UnsafePath(f"cannot open {rel!r} under {root}: {e}") from e
    finally:
        os.close(dir_fd)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise UnsafePath(f"{rel!r} under {root} is not a regular file")
        return f.read()


def write_inside(root: Path, rel: str, data: bytes) -> None:
    """Write root/rel as a new regular file. Whatever was there, a link
    included, is replaced, never written through."""
    *dirs, name = _parts(rel)
    # root itself is chosen by the host (the agent log folder), not the sandbox.
    root.mkdir(parents=True, exist_ok=True)
    dir_fd = _open_dir(root, dirs, create=True)
    try:
        tmp = f".{name}.metis-{os.getpid()}-{os.urandom(4).hex()}"
        fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
            dir_fd=dir_fd,
        )
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            # rename replaces the entry itself, so a link there is dropped.
            os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dir_fd)
            except OSError:
                pass
            raise
    finally:
        os.close(dir_fd)


def drop_links(root: Path) -> list[str]:
    """Remove every link under root, so later host reads and copies of the
    tree cannot reach outside it. Returns the removed relative paths."""
    removed: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in [*dirnames, *filenames]:
            path = Path(dirpath) / name
            if path.is_symlink():
                path.unlink()
                removed.append(path.relative_to(root).as_posix())
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
    return removed


def copy_tree_inside(source: Path, root: Path, rel: str) -> int:
    """Copy the regular files of source (a file or folder with no links)
    to root/rel through write_inside. Returns the number of files."""
    if source.is_symlink():
        return 0
    if source.is_file():
        write_inside(root, rel, source.read_bytes())
        return 1
    count = 0
    for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_file():
                continue
            sub = path.relative_to(source).as_posix()
            write_inside(root, f"{rel}/{sub}", path.read_bytes())
            count += 1
    return count
