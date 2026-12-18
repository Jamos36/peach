"""`from_source_config` for kind "sql" (convention: argus.adapters). Definition: an ApprovedView."""

from argus.db.sources import SourceConfig
from argus.settings import Settings

from ..common import connection_options, load_definition
from .adapter import SqlViewAdapter
from .view import ApprovedView


def from_source_config(cfg: SourceConfig, settings: Settings, **_: object) -> SqlViewAdapter:
    view = load_definition(cfg.options, settings.config_dir, ApprovedView)
    return SqlViewAdapter(cfg.model_copy(update={"options": connection_options(cfg.options)}), view, settings)
