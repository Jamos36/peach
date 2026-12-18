"""SQL view adapter (03D): approved, parametrized, read-only views over optional PostgreSQL, MySQL and
SQL Server drivers. Usage: check_view() before approval -> SqlViewAdapter(source, approved view, settings)."""

from .adapter import ADAPTER, SqlSession, SqlUnavailable, SqlViewAdapter, check_view
from .dialects import DIALECTS, Dialect, SqlOptions, dialect_availability
from .factory import from_source_config
from .view import ApprovedView, Templates, ViewCheck, check_columns

__all__ = [
    "ADAPTER",
    "DIALECTS",
    "ApprovedView",
    "Dialect",
    "SqlOptions",
    "SqlSession",
    "SqlUnavailable",
    "SqlViewAdapter",
    "Templates",
    "ViewCheck",
    "check_columns",
    "check_view",
    "dialect_availability",
    "from_source_config",
]
