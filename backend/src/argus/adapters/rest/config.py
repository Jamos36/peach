"""Declarative, operator-approved REST connector definition. Every bound is explicit; no site defaults."""

import re
from typing import Literal

import httpx
from pydantic import Field, PositiveFloat, PositiveInt, field_validator, model_validator

from argus.contracts import Contract

from ..common import FieldMapping

MAX_ATTEMPTS = 10  # hard ceiling: retry policies above it (or unbounded) are rejected
_PARAM = re.compile(r"^[A-Za-z0-9_.\[\]-]{1,64}$")
_HEADER = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_PATH = re.compile(r"^/[A-Za-z0-9/_.~-]*$")
_JSON_PATH = re.compile(r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$")


def _path(v: str) -> str:
    if not _PATH.match(v) or ".." in v or "//" in v:
        raise ValueError("endpoint path must be an absolute path without host, query, '..' or '//'")
    return v


class RetryPolicy(Contract):
    max_attempts: int = Field(ge=1, le=MAX_ATTEMPTS)  # total attempts including the first
    backoff_initial_seconds: PositiveFloat = Field(le=60)
    backoff_max_seconds: PositiveFloat = Field(le=300)
    retry_after_cap_seconds: float = Field(ge=0, le=600)  # longer Retry-After: give up instead of waiting
    retry_statuses: tuple[int, ...] = (429, 502, 503, 504)

    @field_validator("retry_statuses")
    @classmethod
    def _transient_only(cls, v: tuple[int, ...]) -> tuple[int, ...]:
        if any(s not in (408, 425, 429, 500, 502, 503, 504) for s in v):
            raise ValueError("only transient statuses (408, 425, 429, 500, 502-504) may be retried")
        return v


class RateLimit(Contract):
    """Token bucket per source."""

    requests_per_second: PositiveFloat = Field(le=1000)
    burst: PositiveInt = Field(le=1000)


class Timeouts(Contract):
    connect_seconds: PositiveFloat = Field(le=300)
    read_seconds: PositiveFloat = Field(le=600)

    def httpx(self) -> httpx.Timeout:
        return httpx.Timeout(
            connect=self.connect_seconds,
            read=self.read_seconds,
            write=self.read_seconds,
            pool=self.connect_seconds,
        )


class Auth(Contract):
    """Token comes from the mounted secret named by SourceConfig.secret_ref."""

    kind: Literal["bearer", "header"]
    header: str = Field(default="Authorization", pattern=_HEADER.pattern)


class Pagination(Contract):
    style: Literal["token", "offset", "link"]
    page_size_param: str = Field(pattern=_PARAM.pattern)
    token_param: str | None = Field(
        default=None, pattern=_PARAM.pattern
    )  # token: request param for the token
    next_token_path: str | None = Field(default=None, pattern=_JSON_PATH.pattern)  # token: response JSON path
    offset_param: str | None = Field(default=None, pattern=_PARAM.pattern)  # offset: request param

    @model_validator(mode="after")
    def _complete(self) -> "Pagination":
        need = {"token": ("token_param", "next_token_path"), "offset": ("offset_param",), "link": ()}[
            self.style
        ]
        if any(getattr(self, f) is None for f in need):
            raise ValueError(f"{self.style} pagination needs {', '.join(need)}")
        return self


class EventParams(Contract):
    """How the scoped request is expressed as query parameters on the events endpoint."""

    subject_param: str = Field(pattern=_PARAM.pattern)
    subject_style: Literal["repeat", "comma"]
    start_param: str = Field(pattern=_PARAM.pattern)  # inclusive
    end_param: str = Field(pattern=_PARAM.pattern)  # exclusive
    time_format: Literal["iso8601", "epoch_seconds", "epoch_millis"]


class RestConnector(Contract):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    version: str = Field(min_length=1)
    approved: bool
    approved_by: str | None = None  # approver reference, not a name
    base_url: str  # also checked against the egress allowlist when the adapter is built
    auth: Auth | None
    health_path: str
    capabilities_path: str | None = None
    capabilities_fields_path: str | None = Field(
        default=None, pattern=_JSON_PATH.pattern
    )  # list of field names
    events_path: str
    params: EventParams
    items_path: str = Field(pattern=_JSON_PATH.pattern)
    total_path: str | None = Field(default=None, pattern=_JSON_PATH.pattern)
    pagination: Pagination
    page_size: PositiveInt = Field(le=10_000)
    max_pages: PositiveInt  # per stream call; reaching it truncates
    mapping: FieldMapping  # flattened item fields (dotted paths) -> NormalizedEvent
    rate_limit: RateLimit
    timeouts: Timeouts
    retry: RetryPolicy
    # Retention the API owner documents (days of history kept). Days before now - retention_days are `absent`
    # (before_retention), never zero; unset: retention unknown, nothing marked absent (04D).
    retention_days: PositiveInt | None = None

    @field_validator("health_path", "events_path", "capabilities_path")
    @classmethod
    def _paths(cls, v: str | None) -> str | None:
        return v if v is None else _path(v)

    @field_validator("base_url")
    @classmethod
    def _base(cls, v: str) -> str:
        url = httpx.URL(v)
        if url.scheme not in ("https", "http") or not url.host or url.userinfo or url.query or url.fragment:
            raise ValueError("base_url must be scheme://host[:port][/path] without credentials or query")
        return v.rstrip("/")

    @model_validator(mode="after")
    def _approval(self) -> "RestConnector":
        if self.approved and not self.approved_by:
            raise ValueError("an approved connector must reference its approver")
        return self
