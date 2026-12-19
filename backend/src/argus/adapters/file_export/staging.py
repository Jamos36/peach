"""Copy an operator-designated export into the run's scratch directory. The original is only ever read."""

import errno
import hashlib
import os
import re
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from argus.settings import Settings

from .config import ImportBounds

_COMPONENT = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")
_CHUNK = 1 << 20


class FileRejected(Exception):
    """The whole file cannot be imported. `reason` is a code, never record content."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class StagedFile:
    original: Path
    path: Path  # private copy under scratch
    scratch: Path  # <scratch_dir>/<run_id>/file_export/<source_id>
    run_id: str
    source_id: str
    sha256: str
    size: int
    root: Path | None = None  # in-place reads: every reopen must stay inside this directory (import_dir)

    def cleanup(self) -> None:
        """Remove the staged copy and everything else this adapter put in scratch. Never touches the original."""
        shutil.rmtree(self.scratch, ignore_errors=True)


# Opened once, read-only, without following a symlink in the final component and without blocking on a FIFO.
_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
UNAUTHORIZED = "unauthorized"


def _inside(fd: int, path: Path, root: Path) -> bool:
    """The file behind `fd` lies inside `root`: its real path from /proc/self/fd where available, else the
    (st_dev, st_ino) of the fd equals that of `path` resolved now, and that resolved path is inside root."""
    try:
        root = root.resolve(strict=True)
    except OSError:
        return False
    try:
        real = Path(os.readlink(f"/proc/self/fd/{fd}"))
    except OSError:
        real = None
    if real is not None and real.is_absolute():
        return real.is_relative_to(root)
    try:
        resolved = path.resolve(strict=True)
        st, now = os.fstat(fd), os.stat(resolved)
    except OSError:
        return False
    return resolved.is_relative_to(root) and (st.st_dev, st.st_ino) == (now.st_dev, now.st_ino)


def open_regular(path: Path, root: Path | None = None) -> int:
    """File descriptor of `path`, opened once (TOCTOU, security review): O_NOFOLLOW, O_NONBLOCK; refused unless
    fstat says it is a regular file and, with `root`, it lies inside root (see `_inside`). Callers read from the
    descriptor only. Raises FileRejected: unauthorized (permission denied), file_unavailable,
    not_a_regular_file (including a symlink as final component) or path_outside_import_dir."""
    try:
        fd = os.open(path, _OPEN_FLAGS)
    except PermissionError:
        raise FileRejected(UNAUTHORIZED) from None
    except OSError as e:
        raise FileRejected("not_a_regular_file" if e.errno == errno.ELOOP else "file_unavailable") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise FileRejected("not_a_regular_file")
        if root is not None and not _inside(fd, Path(path), Path(root)):
            raise FileRejected("path_outside_import_dir")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _hash_fd(fd: int) -> str:
    h = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while chunk := os.read(fd, _CHUNK):
        h.update(chunk)
    return h.hexdigest()


def _sha256(path: Path) -> str:
    fd = open_regular(path)
    try:
        return _hash_fd(fd)
    finally:
        os.close(fd)


def _unchanged(before: os.stat_result, after: os.stat_result) -> bool:
    return (before.st_size, before.st_mtime_ns, before.st_ino, before.st_dev) == (
        after.st_size, after.st_mtime_ns, after.st_ino, after.st_dev)


def stage_file(
    original: Path, *, settings: Settings, run_id: str, source_id: str, bounds: ImportBounds,
    quota_check: Callable[[], object] | None = None,
) -> StagedFile:
    """Copy `original` into the run's scratch. `quota_check` (e.g. JobContext.check_scratch) runs after every
    written chunk, so the copy stops within one chunk of the scratch quota instead of after max_file_bytes.

    The original is opened once (`open_regular`, inside settings.import_dir when set) and copied and re-hashed
    from that descriptor, so a path swapped after the check is never read. A permission denial is not raised:
    the result is an `UnreadableFile` and the adapter reports every request `unauthorized` (04D), never zero."""
    for part in (run_id, source_id):
        if not _COMPONENT.match(part) or part in {".", ".."}:
            raise ValueError("run_id and source_id must be plain path components")
    original = Path(original)
    scratch = Path(settings.scratch_dir) / run_id / "file_export" / source_id
    try:
        src = open_regular(original, settings.import_dir)
    except FileRejected as e:
        if e.reason == UNAUTHORIZED:
            return UnreadableFile(original=original, path=original, scratch=scratch, run_id=run_id,
                                  source_id=source_id, sha256="", size=0)
        raise
    try:
        st = os.fstat(src)
        if st.st_size > bounds.max_file_bytes:
            raise FileRejected("file_too_large")
        scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
        staged = scratch / (original.name if _COMPONENT.match(original.name) else "export")
        h, size = hashlib.sha256(), 0
        try:
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as dst:
                while chunk := os.read(src, _CHUNK):
                    size += len(chunk)
                    if size > bounds.max_file_bytes:  # grew after stat
                        raise FileRejected("file_too_large")
                    h.update(chunk)
                    dst.write(chunk)
                    if quota_check is not None:
                        dst.flush()
                        quota_check()
            if _sha256(staged) != h.hexdigest():
                raise FileRejected("staged_copy_mismatch")
            if not _unchanged(st, os.fstat(src)) or _hash_fd(src) != h.hexdigest():
                raise FileRejected("original_changed_during_copy")
        except BaseException:
            shutil.rmtree(scratch, ignore_errors=True)
            raise
    finally:
        os.close(src)
    return StagedFile(
        original=original,
        path=staged,
        scratch=scratch,
        run_id=run_id,
        source_id=source_id,
        sha256=h.hexdigest(),
        size=size,
    )


@dataclass(frozen=True)
class InPlaceFile(StagedFile):
    """The designated export read where it is, without a copy. Only ever opened for reading; cleanup is a no-op
    (there is nothing of ours to remove and the original must never be touched)."""

    def cleanup(self) -> None:
        return None


@dataclass(frozen=True)
class UnreadableFile(StagedFile):
    """The designated export exists but the service account may not read it (permission denied, 04D). Nothing
    was copied (sha256 empty); every adapter request reports `unauthorized` coverage, never zero."""

    def cleanup(self) -> None:
        return None


def open_in_place(original: Path, *, run_id: str, source_id: str, bounds: ImportBounds,
                  root: Path | None = None) -> InPlaceFile:
    """Bind the original read-only for connection tests, estimates and event browsing. The snapshot hash is taken
    now; a later change to the file invalidates cursors bound to it. Each later read reopens the file with the
    same checks (`open_regular`, inside `root` when given). Permission denied: an UnreadableFile."""
    original = Path(original)
    try:
        fd = open_regular(original, root)
    except FileRejected as e:
        if e.reason == UNAUTHORIZED:
            return UnreadableFile(original=original, path=original, scratch=original, run_id=run_id,
                                  source_id=source_id, sha256="", size=0)
        raise
    try:
        st = os.fstat(fd)
        if st.st_size > bounds.max_file_bytes:
            raise FileRejected("file_too_large")
        sha = _hash_fd(fd)
    finally:
        os.close(fd)
    return InPlaceFile(original=original, path=original, scratch=original, run_id=run_id, source_id=source_id,
                       sha256=sha, size=st.st_size, root=root)
