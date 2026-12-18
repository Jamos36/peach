"""`from_source_config` for kind "rest" (convention: argus.adapters). Definition: a RestConnector."""

from argus.db.sources import SourceConfig
from argus.settings import Settings

from ..common import load_definition
from .adapter import RestAdapter
from .config import RestConnector


def from_source_config(cfg: SourceConfig, settings: Settings, **_: object) -> RestAdapter:
    return RestAdapter(cfg, load_definition(cfg.options, settings.config_dir, RestConnector), settings)
