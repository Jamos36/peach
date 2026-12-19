"""File export adapter (03A): bounded CSV, JSON and JSONL import from a staged copy of an authorized export.

Usage: stage_file() -> preview_fields() (transient) -> FileExportAdapter(approved mapping) -> stream/account
-> cleanup().
"""

from .adapter import ADAPTER, FileExportAdapter, ImportCounts
from .config import TARGETS, FieldMapping, FileFormat, ImportBounds, MappingNotApproved
from .factory import FileExportDefinition, from_source_config
from .reader import FieldPreview, FieldSummary, RowReader, preview_fields
from .staging import (
    FileRejected,
    InPlaceFile,
    StagedFile,
    UnreadableFile,
    open_in_place,
    open_regular,
    stage_file,
)

__all__ = [
    "ADAPTER",
    "TARGETS",
    "FieldMapping",
    "FieldPreview",
    "FieldSummary",
    "FileExportAdapter",
    "FileExportDefinition",
    "FileFormat",
    "FileRejected",
    "ImportBounds",
    "ImportCounts",
    "InPlaceFile",
    "MappingNotApproved",
    "RowReader",
    "StagedFile",
    "UnreadableFile",
    "from_source_config",
    "open_in_place",
    "open_regular",
    "preview_fields",
    "stage_file",
]
