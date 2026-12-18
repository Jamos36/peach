"""Approved observation mapping: which sources hold which kind of AI-relevant records, and which rows count.

Each source category yields exactly one evidence state; nothing is inferred across categories (a download is not
presence, presence is not execution, and execution needs process telemetry whose runtime name matches a configured
pattern). Patterns are full-match regular expressions over normalized fields. A resource pattern may name groups
sha256, model, version and route to identify the artifact or hosted route.
"""

import re
from typing import Literal

import polars as pl
from pydantic import Field, model_validator

from argus.contracts import Contract

Category = Literal["repository", "file", "process", "gateway", "agent_session"]
EvidenceState = Literal["authorized", "transferred", "present", "executed", "remotely_invoked"]
STATES: tuple[EvidenceState, ...] = ("authorized", "transferred", "present", "executed", "remotely_invoked")
STATE_OF: dict[str, EvidenceState] = {
    "repository": "transferred", "file": "present", "process": "executed", "gateway": "remotely_invoked",
    "agent_session": "remotely_invoked",
}
# Categories whose complete coverage makes "not observed" meaningful for a state. Agent-session logs add
# observations but cannot show the absence of remote calls, which only the gateway sees.
COVERED_BY: dict[EvidenceState, tuple[str, ...]] = {
    "transferred": ("repository",), "present": ("file",), "executed": ("process",), "remotely_invoked": ("gateway",),
}
GROUPS = frozenset({"sha256", "model", "version", "route"})
TOOL_GROUPS = frozenset({"tool"})


def anchored(pattern: str) -> str:
    return f"^(?:{pattern})$"


class SourceDeclaration(Contract):
    source_id: str = Field(min_length=1)
    category: Category
    repositories: tuple[str, ...] = ()  # repository sources: the registries/mirrors whose logs this source holds

    @model_validator(mode="after")
    def _repos(self):
        if (self.category == "repository") != bool(self.repositories):
            raise ValueError("repository sources, and only they, declare the repositories they log")
        return self


class ObservationRule(Contract):
    id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    category: Category
    action_pattern: str | None = None
    resource_pattern: str | None = None
    process_name_pattern: str | None = None  # the configured runtime names; required for process rules

    @model_validator(mode="after")
    def _check(self):
        if self.category == "process" and not self.process_name_pattern:
            raise ValueError("process rules must name the runtimes they accept (process_name_pattern)")
        for p in (self.action_pattern, self.resource_pattern, self.process_name_pattern):
            if p is not None:
                try:
                    re.compile(p)
                    pl.Series([""]).str.contains(anchored(p))  # must also suit the Polars (Rust) regex engine
                except (re.error, pl.exceptions.PolarsError) as e:
                    raise ValueError("invalid pattern") from e
        if self.resource_pattern and (extra := set(re.compile(self.resource_pattern).groupindex) - GROUPS):
            raise ValueError(f"unknown named groups: {sorted(extra)}")
        return self


class ToolRule(Contract):
    """12C: which agent-session rows are tool invocations and under which configured category. A resource pattern
    may name the group `tool`; the extracted tool name is inert text, never executed or interpreted."""

    id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)  # a declared agent_session source
    tool_category: str = Field(min_length=1, max_length=60)  # operator label, e.g. "file access"
    action_pattern: str | None = None
    resource_pattern: str | None = None

    @model_validator(mode="after")
    def _check(self):
        if not (self.action_pattern or self.resource_pattern):
            raise ValueError("a tool rule needs an action or resource pattern")
        for p in (self.action_pattern, self.resource_pattern):
            if p is not None:
                try:
                    re.compile(p)
                    pl.Series([""]).str.contains(anchored(p))
                except (re.error, pl.exceptions.PolarsError) as e:
                    raise ValueError("invalid pattern") from e
        if self.resource_pattern and (extra := set(re.compile(self.resource_pattern).groupindex) - TOOL_GROUPS):
            raise ValueError(f"unknown named groups: {sorted(extra)}")
        return self


class ObservationMapping(Contract):
    """Versioned and approved; rules are tried in order and the first match classifies a row."""

    id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    approved: bool
    approved_by: str | None = None
    sources: tuple[SourceDeclaration, ...]
    rules: tuple[ObservationRule, ...]
    tool_rules: tuple[ToolRule, ...] = ()  # 12C agent tool activity; tried in order, first match wins

    @model_validator(mode="after")
    def _check(self):
        cats = {s.source_id: s.category for s in self.sources}
        if len(cats) != len(self.sources):
            raise ValueError("a source is declared twice")
        for r in self.rules:
            if cats.get(r.source_id) != r.category:
                raise ValueError(f"rule {r.id} does not match a declared source of category {r.category}")
        for t in self.tool_rules:
            if cats.get(t.source_id) != "agent_session":
                raise ValueError(f"tool rule {t.id} does not name a declared agent_session source")
        return self

    @property
    def mapping_version(self) -> str:
        return f"{self.id}:{self.version}"
