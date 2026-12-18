"""File export adapter (03A): bounded CSV, JSON and JSONL import from a staged copy of an authorized export.

Usage: stage_file() -> preview_fields() (transient) -> FileExportAdapter(approved mapping) -> stream/account
-> cleanup().
"""

from .adapter import ADAPTER, FileExportAdapter, ImportCounts
from .config import TARGETS, FieldMapping, FileFormat, ImportBounds, MappingNotApproved
from .factory import FileExportDefinition, from_source_config
from .reader import FieldPreview, FieldSummary, RowReader, preview_fields
from .staging import FileRejected, InPlaceFile, StagedFile, open_in_place, stage_file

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
    "from_source_config",
    "open_in_place",
    "preview_fields",
    "stage_file",
]
