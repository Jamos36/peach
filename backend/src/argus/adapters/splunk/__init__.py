"""Splunk adapter (03C): scoped search jobs with status polling, bounded offset paging, cancellation and
result-limit detection. Configuration: docs/sources/splunk.md."""

from .adapter import ADAPTER, SearchTemplate, SplunkAdapter, SplunkOptions, quote

__all__ = ["ADAPTER", "SearchTemplate", "SplunkAdapter", "SplunkOptions", "quote"]
