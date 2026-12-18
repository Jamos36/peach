"""Splunk adapter (03C): scoped search jobs with status polling, bounded offset paging, cancellation and
result-limit detection. Configuration: docs/sources/splunk.md."""

from .adapter import ADAPTER, SearchTemplate, SplunkAdapter, SplunkOptions, quote
from .factory import SplunkDefinition, from_source_config

__all__ = ["ADAPTER", "SearchTemplate", "SplunkAdapter", "SplunkDefinition", "SplunkOptions", "from_source_config", "quote"]
