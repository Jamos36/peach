"""`from_source_config` for kind "file_export" (convention: argus.adapters).

options: path (absolute operator path of the designated export), definition (approved definition reference:
{"format", "mapping", "bounds"}).
"""

from pathlib import Path

from argus.contracts import Contract
from argus.db.sources import SourceConfig
from argus.settings import Settings

from ..common import DefinitionUnavailable, FieldMapping, load_definition
from .adapter import FileExportAdapter
from .config import FileFormat, ImportBounds
from .staging import open_in_place, stage_file

DIRECT_RUN = "direct"


class FileExportDefinition(Contract):
    format: FileFormat
    mapping: FieldMapping
    bounds: ImportBounds


def from_source_config(cfg: SourceConfig, settings: Settings, *, run_id: str | None = None,
                       stage: bool = False) -> FileExportAdapter:
    """stage=True: private copy in <scratch_dir>/<run_id> (removed with the run's scratch). Otherwise the file is
    read in place. Raises DefinitionUnavailable, FileRejected or MappingNotApproved."""
    path = cfg.options.get("path")
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise DefinitionUnavailable("path_unset")
    d = load_definition(cfg.options, settings.config_dir, FileExportDefinition)
    if stage:
        if run_id is None:
            raise ValueError("staging needs the run id")
        staged = stage_file(Path(path), settings=settings, run_id=run_id, source_id=cfg.id, bounds=d.bounds)
    else:
        staged = open_in_place(Path(path), run_id=run_id or DIRECT_RUN, source_id=cfg.id, bounds=d.bounds)
    try:
        return FileExportAdapter(staged, d.format, d.mapping, d.bounds)
    except BaseException:
        staged.cleanup()
        raise
