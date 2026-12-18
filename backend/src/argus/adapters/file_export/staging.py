"""Copy an operator-designated export into the run's scratch directory. The original is only ever read."""

import hashlib
import os
import re
import shutil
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

    def cleanup(self) -> None:
        """Remove the staged copy and everything else this adapter put in scratch. Never touches the original."""
        shutil.rmtree(self.scratch, ignore_errors=True)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def stage_file(
    original: Path, *, settings: Settings, run_id: str, source_id: str, bounds: ImportBounds,
    quota_check: Callable[[], object] | None = None,
) -> StagedFile:
    """Copy `original` into the run's scratch. `quota_check` (e.g. JobContext.check_scratch) runs after every
    written chunk, so the copy stops within one chunk of the scratch quota instead of after max_file_bytes."""
    for part in (run_id, source_id):
        if not _COMPONENT.match(part) or part in {".", ".."}:
            raise ValueError("run_id and source_id must be plain path components")
    original = Path(original)
    try:
        st = original.stat()
    except OSError as e:
        raise FileRejected("file_unavailable") from e
    if not original.is_file():
        raise FileRejected("not_a_regular_file")
    if st.st_size > bounds.max_file_bytes:
        raise FileRejected("file_too_large")

    scratch = Path(settings.scratch_dir) / run_id / "file_export" / source_id
    scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged = scratch / (original.name if _COMPONENT.match(original.name) else "export")
    h, size = hashlib.sha256(), 0
    try:
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with original.open("rb") as src, os.fdopen(fd, "wb") as dst:
            while chunk := src.read(_CHUNK):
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
        if _sha256(original) != h.hexdigest():
            raise FileRejected("original_changed_during_copy")
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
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


def open_in_place(original: Path, *, run_id: str, source_id: str, bounds: ImportBounds) -> InPlaceFile:
    """Bind the original read-only for connection tests, estimates and event browsing. The snapshot hash is taken
    now; a later change to the file invalidates cursors bound to it."""
    original = Path(original)
    try:
        st = original.stat()
    except OSError as e:
        raise FileRejected("file_unavailable") from e
    if not original.is_file():
        raise FileRejected("not_a_regular_file")
    if st.st_size > bounds.max_file_bytes:
        raise FileRejected("file_too_large")
    return InPlaceFile(original=original, path=original, scratch=original, run_id=run_id, source_id=source_id,
                       sha256=_sha256(original), size=st.st_size)
