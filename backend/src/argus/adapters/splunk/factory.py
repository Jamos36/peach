"""`from_source_config` for kind "splunk" (convention: argus.adapters).
Definition: {"mapping": FieldMapping, "search": SearchTemplate}."""

from argus.contracts import Contract
from argus.db.sources import SourceConfig
from argus.settings import Settings

from ..common import FieldMapping, connection_options, load_definition
from .adapter import SearchTemplate, SplunkAdapter


class SplunkDefinition(Contract):
    mapping: FieldMapping
    search: SearchTemplate


def from_source_config(cfg: SourceConfig, settings: Settings, **_: object) -> SplunkAdapter:
    d = load_definition(cfg.options, settings.config_dir, SplunkDefinition)
    return SplunkAdapter(cfg.model_copy(update={"options": connection_options(cfg.options)}), d.mapping, d.search,
                         settings)
