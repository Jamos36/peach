"""File export adapter (03A): bounded CSV, JSON and JSONL import from a staged copy of an authorized export.

Usage: stage_file() -> preview_fields() (transient) -> FileExportAdapter(approved mapping) -> stream/account
-> cleanup().
"""

from .adapter import ADAPTER, FileExportAdapter, ImportCounts
from .config import TARGETS, FieldMapping, FileFormat, ImportBounds, MappingNotApproved
from .reader import FieldPreview, FieldSummary, RowReader, preview_fields
from .staging import FileRejected, StagedFile, stage_file

__all__ = [
    "ADAPTER",
    "TARGETS",
    "FieldMapping",
    "FieldPreview",
    "FieldSummary",
    "FileExportAdapter",
    "FileFormat",
    "FileRejected",
    "ImportBounds",
    "ImportCounts",
    "MappingNotApproved",
    "RowReader",
    "StagedFile",
    "preview_fields",
    "stage_file",
]
