"""Rule definitions (15B): nested boolean conditions over typed predicates on stored run outputs, dedup, cooldown,
an analyst-facing severity hint and an optional model-judgment configuration. Data only: no expression language,
no code, no templates that execute. Every revision is identified by the SHA-256 of its canonical JSON, which
covers thresholds, the prompt template and version and the model task/route, so any edit changes the hash.

Evaluation unit: one subject on one UTC day. A predicate holds for a unit when at least `min_count` facts of its
kind in that unit satisfy every attribute test.
"""

import hashlib
import json
import math
from typing import Annotated, Literal

from pydantic import Field, NonNegativeInt, PositiveInt, field_validator, model_validator

from argus.contracts import Contract

FactKind = Literal["deviation", "change_point", "candidate", "command", "aigov", "correlation_link"]
FieldType = Literal["num", "str", "bool", "list"]

# Typed attributes per fact kind: what a predicate may test. Facts carry exactly these attributes (argus.rules.facts).
FIELDS: dict[str, dict[str, FieldType]] = {
    "deviation": {"source": "str", "feature": "str", "key": "str", "label": "str", "robust_z": "num",
                  "abs_change": "num", "value": "num", "hint": "str"},
    "change_point": {"source": "str", "feature": "str", "key": "str", "hint": "str", "effect": "num",
                     "abs_change": "num", "gap_days_between": "num"},
    "candidate": {"basis": "str", "isolated": "bool", "robust_z": "num", "deviating_days": "num",
                  "span_days": "num", "longest_run_days": "num", "independent_sources": "num",
                  "change_points": "num", "coverage": "str"},
    "command": {"family": "str", "flags": "list", "truncated": "bool"},
    "aigov": {"state": "str", "match_strength": "str", "category": "str", "hash_conflict": "bool"},
    "correlation_link": {"strength": "str", "order": "str", "window": "str", "independent": "bool",
                         "key_rules": "list"},
}
OPS: dict[str, frozenset[str]] = {
    "num": frozenset({"eq", "ne", "gt", "gte", "lt", "lte", "abs_gte"}),
    "str": frozenset({"eq", "ne", "in"}),
    "bool": frozenset({"eq"}),
    "list": frozenset({"contains"}),
}
MAX_DEPTH = 6
MAX_NODES = 60
Token = Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.:@/-]+$")]
PlainText = Annotated[str, Field(max_length=2000, pattern=r"^[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f]*$")]


class Test(Contract):
    """One attribute test. Numbers are stored as floats so 3 and 3.0 hash alike."""

    field: Annotated[str, Field(pattern=r"^[a-z_]{1,40}$")]
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte", "abs_gte", "in", "contains"]
    value: bool | float | Token | tuple[Token, ...]

    @field_validator("value", mode="before")
    @classmethod
    def _numbers_as_float(cls, v):
        if isinstance(v, int) and not isinstance(v, bool):
            return float(v)
        return v

    @field_validator("value")
    @classmethod
    def _finite(cls, v):
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError("thresholds must be finite")
        return v


class Fact(Contract):
    """Predicate leaf: facts of `kind` in the unit passing every test, at least `min_count` of them."""

    type: Literal["fact"] = "fact"
    kind: FactKind
    where: tuple[Test, ...] = Field(default=(), max_length=10)
    min_count: PositiveInt = 1

    @model_validator(mode="after")
    def _typed(self):
        fields = FIELDS[self.kind]
        for t in self.where:
            ftype = fields.get(t.field)
            if ftype is None:
                raise ValueError(f"{self.kind} has no attribute {t.field}")
            if t.op not in OPS[ftype]:
                raise ValueError(f"operator {t.op} does not apply to {ftype} attribute {t.field}")
            ok = {"num": isinstance(t.value, float), "bool": isinstance(t.value, bool),
                  "list": isinstance(t.value, str),
                  "str": isinstance(t.value, tuple) if t.op == "in" else isinstance(t.value, str)}[ftype]
            if not ok:
                raise ValueError(f"value type does not match {ftype} attribute {t.field} with {t.op}")
        return self


class All(Contract):
    type: Literal["all"] = "all"
    of: tuple["Condition", ...] = Field(min_length=1, max_length=20)


class Any_(Contract):
    type: Literal["any"] = "any"
    of: tuple["Condition", ...] = Field(min_length=1, max_length=20)


class Not(Contract):
    type: Literal["not"] = "not"
    of: "Condition"


Condition = Annotated[Fact | All | Any_ | Not, Field(discriminator="type")]
All.model_rebuild()
Any_.model_rebuild()
Not.model_rebuild()


class ModelJudgment(Contract):
    """A model reviews each would-be alert before it counts (evaluated by 15C activation only; replay and shadow
    report pre-judgment counts). Prompt template, version and model assignment are part of the revision hash."""

    task: Token
    prompt_template: Token
    prompt_version: Token
    route: Token  # provider id or model assignment the judgment runs on


class TechniqueRef(Contract):
    """A framework technique the rule is written to detect (13C rule implementation). Format-checked only: the
    coverage matrix resolves it against the snapshot it shows and lists IDs absent from it separately."""

    framework: Literal["attack", "atlas"]
    external_id: Annotated[str, Field(pattern=r"^(AML\.)?T\d{4}(\.\d{3})?$")]


class RuleDefinition(Contract):
    name: Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")]
    description: PlainText = ""
    condition: Condition
    dedup_by: tuple[Literal["subject", "day"], ...] = Field(min_length=1, max_length=2)
    cooldown_days: NonNegativeInt  # after a would-be alert, the subject's matches on the next N days are suppressed
    severity_hint: Literal["low", "medium", "high"]  # analyst-facing priority of the rule, never a person score
    judgment: ModelJudgment | None = None
    techniques: tuple[TechniqueRef, ...] = Field(default=(), max_length=20)

    @model_validator(mode="after")
    def _bounded(self):
        if len(set(self.dedup_by)) != len(self.dedup_by):
            raise ValueError("dedup_by lists a key twice")
        if len(set(self.techniques)) != len(self.techniques):
            raise ValueError("techniques lists a technique twice")
        nodes = 0

        def walk(c, depth: int) -> None:
            nonlocal nodes
            nodes += 1
            if depth > MAX_DEPTH or nodes > MAX_NODES:
                raise ValueError(f"condition deeper than {MAX_DEPTH} or larger than {MAX_NODES} nodes")
            if isinstance(c, All | Any_):
                for child in c.of:
                    walk(child, depth + 1)
            elif isinstance(c, Not):
                walk(c.of, depth + 1)

        walk(self.condition, 1)
        return self


def canonical(defn: RuleDefinition) -> str:
    d = defn.model_dump(mode="json")
    if not d["techniques"]:  # added in 13C: definitions without technique references keep their earlier hash
        del d["techniques"]
    return json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def content_hash(defn: RuleDefinition) -> str:
    return "sha256:" + hashlib.sha256(canonical(defn).encode()).hexdigest()


def kinds(c) -> frozenset[str]:
    """Fact kinds a condition reads."""
    if isinstance(c, Fact):
        return frozenset({c.kind})
    if isinstance(c, Not):
        return kinds(c.of)
    return frozenset().union(*(kinds(x) for x in c.of))
