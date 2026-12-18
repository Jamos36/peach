"""Elasticsearch and OpenSearch adapter (03B): scoped search_after paging with point-in-time snapshots where
supported, native counts and composite date-histogram aggregation. Configuration: docs/sources/elastic.md."""

from .adapter import ADAPTER, ElasticAdapter, ElasticOptions
from .factory import ElasticDefinition, from_source_config

__all__ = ["ADAPTER", "ElasticAdapter", "ElasticDefinition", "ElasticOptions", "from_source_config"]
