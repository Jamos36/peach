"""`from_source_config` for kind "elastic" (convention: argus.adapters). Definition: {"mapping": FieldMapping}."""

from argus.contracts import Contract
from argus.db.sources import SourceConfig
from argus.settings import Settings

from ..common import FieldMapping, connection_options, load_definition
from .adapter import ElasticAdapter


class ElasticDefinition(Contract):
    mapping: FieldMapping


def from_source_config(cfg: SourceConfig, settings: Settings, **_: object) -> ElasticAdapter:
    d = load_definition(cfg.options, settings.config_dir, ElasticDefinition)
    return ElasticAdapter(cfg.model_copy(update={"options": connection_options(cfg.options)}), d.mapping, settings)
