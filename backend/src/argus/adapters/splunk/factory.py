"""`from_source_config` for kind "splunk" (convention: argus.adapters).
Definition: {"mapping": FieldMapping, "search": SearchTemplate, optional "retention_days"}."""

from pydantic import PositiveInt

from argus.contracts import Contract
from argus.db.sources import SourceConfig
from argus.settings import Settings

from ..common import FieldMapping, connection_options, load_definition
from .adapter import SearchTemplate, SplunkAdapter


class SplunkDefinition(Contract):
    mapping: FieldMapping
    search: SearchTemplate
    retention_days: PositiveInt | None = None  # the index's declared retention (04D); unset: unknown


def from_source_config(cfg: SourceConfig, settings: Settings, **_: object) -> SplunkAdapter:
    d = load_definition(cfg.options, settings.config_dir, SplunkDefinition)
    return SplunkAdapter(cfg.model_copy(update={"options": connection_options(cfg.options)}), d.mapping, d.search,
                         settings, retention_days=d.retention_days)
