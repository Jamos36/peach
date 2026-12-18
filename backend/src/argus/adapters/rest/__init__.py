"""Internal REST connector adapter (03E): approved declarative connectors over the egress client with token
references, pagination, per-source rate limits, timeouts, bounded retries and capability probes."""

from .adapter import ADAPTER, RestAdapter, TokenBucket
from .config import (
    MAX_ATTEMPTS,
    Auth,
    EventParams,
    Pagination,
    RateLimit,
    RestConnector,
    RetryPolicy,
    Timeouts,
)
from .factory import from_source_config

__all__ = [
    "ADAPTER",
    "MAX_ATTEMPTS",
    "Auth",
    "EventParams",
    "Pagination",
    "RateLimit",
    "RestAdapter",
    "RestConnector",
    "RetryPolicy",
    "Timeouts",
    "TokenBucket",
    "from_source_config",
]
