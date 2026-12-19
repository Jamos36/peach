"""`from_source_config` for kind "file_export" (convention: argus.adapters).

options: path (absolute operator path of the designated export, inside settings.import_dir), definition (approved definition reference:
{"format", "mapping", "bounds", optional "covered_from" / "covered_to"}).

The declared covered period (04D) is the time span the export job was run for (UTC). Requests reaching outside it
are `absent` (`outside_export_period`), never zero; without it, days the export does not cover read as zero
activity, so declare it for every export whose period is known.
"""

from collections.abc import Callable
from pathlib import Path

from pydantic import model_validator

from argus.contracts import Contract, UtcDatetime
from argus.db.sources import SourceConfig
from argus.settings import Settings

from ..common import DefinitionUnavailable, FieldMapping, load_definition
from .adapter import FileExportAdapter
from .config import FileFormat, ImportBounds
from .staging import UNAUTHORIZED, FileRejected, UnreadableFile, open_in_place, stage_file

DIRECT_RUN = "direct"


class FileExportDefinition(Contract):
    format: FileFormat
    mapping: FieldMapping
    bounds: ImportBounds
    covered_from: UtcDatetime | None = None  # first instant the export covers (inclusive)
    covered_to: UtcDatetime | None = None  # end of the covered period (exclusive)

    @model_validator(mode="after")
    def _period(self) -> "FileExportDefinition":
        if self.covered_from is not None and self.covered_to is not None and self.covered_from >= self.covered_to:
            raise ValueError("covered_from must be before covered_to")
        return self


def from_source_config(cfg: SourceConfig, settings: Settings, *, run_id: str | None = None,
                       stage: bool = False, quota_check: Callable[[], object] | None = None) -> FileExportAdapter:
    """stage=True: private copy in <scratch_dir>/<run_id> (removed with the run's scratch), with `quota_check`
    called during the copy. Otherwise the file is read in place. Raises DefinitionUnavailable, FileRejected or
    MappingNotApproved. An export the service account may not read binds as an UnreadableFile: every request
    then reports `unauthorized` coverage (04D)."""
    path = cfg.options.get("path")
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise DefinitionUnavailable("path_unset")
    d = load_definition(cfg.options, settings.config_dir, FileExportDefinition)
    if stage and run_id is None:
        raise ValueError("staging needs the run id")
    try:
        original = export_path(Path(path), settings)
    except FileRejected as e:
        if e.reason != UNAUTHORIZED:
            raise
        staged = UnreadableFile(original=Path(path), path=Path(path), scratch=Path(path), run_id=run_id or DIRECT_RUN,
                                source_id=cfg.id, sha256="", size=0)
    else:
        if stage:
            staged = stage_file(original, settings=settings, run_id=run_id, source_id=cfg.id, bounds=d.bounds,
                                quota_check=quota_check)
        else:
            staged = open_in_place(original, run_id=run_id or DIRECT_RUN, source_id=cfg.id, bounds=d.bounds,
                                   root=settings.import_dir)
    try:
        return FileExportAdapter(staged, d.format, d.mapping, d.bounds, settings=settings,
                                 read_ahead_pages=settings.file_export_read_ahead_pages or 1,
                                 aggregate_index_rows=settings.file_export_aggregate_index_rows,
                                 covered_from=d.covered_from, covered_to=d.covered_to)
    except BaseException:
        staged.cleanup()
        raise


def export_path(path: Path, settings: Settings) -> Path:
    """The configured export with symlinks resolved, refused unless it is a regular file inside settings.import_dir.
    Raises DefinitionUnavailable import_dir_unset / path_outside_import_dir or FileRejected (`unauthorized` when a
    directory on the path denies access). The file is opened and checked again when read (staging.open_regular)."""
    if settings.import_dir is None:
        raise DefinitionUnavailable("import_dir_unset")
    try:
        root, resolved = settings.import_dir.resolve(strict=True), path.resolve(strict=True)
    except PermissionError:
        raise FileRejected(UNAUTHORIZED) from None
    except OSError:
        raise FileRejected("file_unavailable") from None
    if not resolved.is_relative_to(root):
        raise DefinitionUnavailable("path_outside_import_dir")
    if not resolved.is_file():
        raise FileRejected("not_a_regular_file")
    return resolved
