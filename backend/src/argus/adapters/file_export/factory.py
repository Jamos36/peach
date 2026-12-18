"""`from_source_config` for kind "file_export" (convention: argus.adapters).

options: path (absolute operator path of the designated export, inside settings.import_dir), definition (approved definition reference:
{"format", "mapping", "bounds"}).
"""

from collections.abc import Callable
from pathlib import Path

from argus.contracts import Contract
from argus.db.sources import SourceConfig
from argus.settings import Settings

from ..common import DefinitionUnavailable, FieldMapping, load_definition
from .adapter import FileExportAdapter
from .config import FileFormat, ImportBounds
from .staging import FileRejected, open_in_place, stage_file

DIRECT_RUN = "direct"


class FileExportDefinition(Contract):
    format: FileFormat
    mapping: FieldMapping
    bounds: ImportBounds


def from_source_config(cfg: SourceConfig, settings: Settings, *, run_id: str | None = None,
                       stage: bool = False, quota_check: Callable[[], object] | None = None) -> FileExportAdapter:
    """stage=True: private copy in <scratch_dir>/<run_id> (removed with the run's scratch), with `quota_check`
    called during the copy. Otherwise the file is read in place. Raises DefinitionUnavailable, FileRejected or
    MappingNotApproved."""
    path = cfg.options.get("path")
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise DefinitionUnavailable("path_unset")
    original = export_path(Path(path), settings)
    d = load_definition(cfg.options, settings.config_dir, FileExportDefinition)
    if stage:
        if run_id is None:
            raise ValueError("staging needs the run id")
        staged = stage_file(original, settings=settings, run_id=run_id, source_id=cfg.id, bounds=d.bounds,
                            quota_check=quota_check)
    else:
        staged = open_in_place(original, run_id=run_id or DIRECT_RUN, source_id=cfg.id, bounds=d.bounds)
    try:
        return FileExportAdapter(staged, d.format, d.mapping, d.bounds,
                                 read_ahead_pages=settings.file_export_read_ahead_pages or 1,
                                 aggregate_index_rows=settings.file_export_aggregate_index_rows)
    except BaseException:
        staged.cleanup()
        raise


def export_path(path: Path, settings: Settings) -> Path:
    """The configured export with symlinks resolved, refused unless it is a regular file inside settings.import_dir.
    Raises DefinitionUnavailable import_dir_unset / path_outside_import_dir or FileRejected."""
    if settings.import_dir is None:
        raise DefinitionUnavailable("import_dir_unset")
    try:
        root, resolved = settings.import_dir.resolve(strict=True), path.resolve(strict=True)
    except OSError:
        raise FileRejected("file_unavailable") from None
    if not resolved.is_relative_to(root):
        raise DefinitionUnavailable("path_outside_import_dir")
    if not resolved.is_file():
        raise FileRejected("not_a_regular_file")
    return resolved
