"""Editor validation (15D): a raw definition -> issues with paths, before anything is stored.

    issues = schema_issues(raw, RuleDefinition, lint=rule_shape)     # schema and typed attributes, with paths
    issues += rule_issues(defn, RuleContext(...))                   # sources, modules, scope

Paths are dotted positions in the submitted JSON (`condition.of.0.where.1.field`, `steps.2.after.0`), so an editor
can place each message on the field it concerns. Discriminator tags never appear in a path. Rules cannot reference
other rules, so a rule has no reference cycles; workflow cycles are checked in argus.rules.workflow.

What is rejected, beyond the schema:
- unknown_attribute / operator_mismatch / value_type: a predicate testing an attribute its fact kind does not
  carry, or with an operator or value that does not fit the attribute's type (FIELDS, OPS);
- missing_source: a `source` test naming a source id that is not configured;
- module_unavailable: a fact kind (or model judgment) whose providing module is not available;
- scope_expansion: when validated against an approved scope, a `source` test naming a source outside it.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from argus.contracts import Contract

from .model import FIELDS, OPS, All, Any_, Fact, Not, RuleDefinition

# Capability that provides each fact kind (argus.registry.manifests); model judgment needs a model route.
KIND_CAPABILITY: dict[str, str] = {
    "deviation": "analytics.baseline", "change_point": "analytics.baseline", "candidate": "discovery.windows",
    "command": "commands.parse", "aigov": "aigov.review", "correlation_link": "correlation.history",
}
JUDGMENT_CAPABILITY = "inference.model"
_TAGS = frozenset({"fact", "all", "any", "not"})


class Issue(Contract):
    path: str  # dotted position in the submitted JSON; "" is the whole definition
    code: str
    message: str


@dataclass(frozen=True)
class RuleContext:
    sources: frozenset[str]                     # configured source ids
    capabilities: frozenset[str]                # available capabilities
    scope_sources: frozenset[str] | None = None  # sources of the approved scope validated against, if any


def join(*parts: object) -> str:
    return ".".join(str(p) for p in parts if p != "")


def _loc(loc: tuple[Any, ...], tags: frozenset[str]) -> str:
    out: list[str] = []
    for part in loc:
        if isinstance(part, str) and (part in tags or not part.replace("_", "").isalnum()):
            continue  # discriminator tags and union member labels (e.g. "constrained-str")
        out.append(str(part))
        if part in ("value", "type"):
            break  # the remainder names union members, not positions in the JSON
    return ".".join(out)


def schema_issues(raw: Any, model: type[BaseModel], lint: Callable[[Any], list[Issue]] | None = None,
                  tags: frozenset[str] = _TAGS) -> tuple[BaseModel | None, list[Issue]]:
    """Validate `raw` against `model`. `lint` adds precise issues first; a schema error at the same place or at an
    enclosing node (e.g. a validator on the fact) is then dropped as a duplicate. `tags` are discriminator values,
    left out of paths."""
    issues = lint(raw) if lint else []
    try:
        return model.model_validate(raw), issues
    except ValidationError as e:
        for err in e.errors(include_url=False, include_context=False, include_input=False):
            path = _loc(err["loc"], tags)
            if any(i.path == path or (path and i.path.startswith(path + ".")) for i in issues):
                continue
            issues.append(Issue(path=path, code="schema", message=err["msg"]))
    return None, issues


def _fits(ftype: str, op: str, value: Any) -> bool:
    if ftype == "num":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if ftype == "bool":
        return isinstance(value, bool)
    if ftype == "str" and op == "in":
        return isinstance(value, list | tuple) and all(isinstance(v, str) for v in value)
    return isinstance(value, str)


def _raw_facts(node: Any, path: str) -> Iterator[tuple[str, dict]]:
    if not isinstance(node, dict):
        return
    kind = node.get("type")
    if kind == "fact":
        yield path, node
    elif kind in ("all", "any") and isinstance(node.get("of"), list):
        for i, child in enumerate(node["of"]):
            yield from _raw_facts(child, join(path, "of", i))
    elif kind == "not":
        yield from _raw_facts(node.get("of"), join(path, "of"))


def fact_shape(node: dict, path: str) -> list[Issue]:
    """Typed-attribute issues of one raw fact predicate, at the field they concern."""
    kind = node.get("kind")
    if kind not in FIELDS:
        return [Issue(path=join(path, "kind"), code="unknown_kind", message=f"unknown fact kind {kind!r}")]
    fields, out = FIELDS[kind], []
    where = node.get("where")
    for i, test in enumerate(where if isinstance(where, list) else []):
        if not isinstance(test, dict):
            continue
        at = join(path, "where", i)
        name, op, value = test.get("field"), test.get("op"), test.get("value")
        ftype = fields.get(name) if isinstance(name, str) else None
        if ftype is None:
            out.append(Issue(path=join(at, "field"), code="unknown_attribute",
                             message=f"{kind} has no attribute {name!r}; known: {', '.join(sorted(fields))}"))
        elif op not in OPS[ftype]:
            out.append(Issue(path=join(at, "op"), code="operator_mismatch",
                             message=f"operator {op!r} does not apply to {ftype} attribute {name}; "
                                     f"use one of {', '.join(sorted(OPS[ftype]))}"))
        elif not _fits(ftype, op, value):
            out.append(Issue(path=join(at, "value"), code="value_type",
                             message=f"{name} {op} needs a {'list of strings' if op == 'in' else ftype} value"))
    return out


def rule_shape(raw: Any, base: str = "") -> list[Issue]:
    cond = raw.get("condition") if isinstance(raw, dict) else None
    return [i for path, node in _raw_facts(cond, join(base, "condition")) for i in fact_shape(node, path)]


def facts(c, path: str = "condition") -> Iterator[tuple[str, Fact]]:
    """Every fact predicate of a parsed condition with its path."""
    if isinstance(c, Fact):
        yield path, c
    elif isinstance(c, All | Any_):
        for i, child in enumerate(c.of):
            yield from facts(child, join(path, "of", i))
    elif isinstance(c, Not):
        yield from facts(c.of, join(path, "of"))


def named_sources(defn: RuleDefinition) -> Iterator[tuple[str, str]]:
    """(path, source id) of every `source` test value."""
    for path, f in facts(defn.condition):
        for i, t in enumerate(f.where):
            if t.field == "source":
                values = t.value if isinstance(t.value, tuple) else (t.value,)
                yield from ((join(path, "where", i, "value"), str(v)) for v in values)


def rule_issues(defn: RuleDefinition, ctx: RuleContext, base: str = "") -> list[Issue]:
    out: list[Issue] = []
    for path, f in facts(defn.condition, join(base, "condition")):
        cap = KIND_CAPABILITY[f.kind]
        if cap not in ctx.capabilities:
            out.append(Issue(path=join(path, "kind"), code="module_unavailable",
                             message=f"{f.kind} facts need {cap}, which is not available"))
    if defn.judgment is not None and JUDGMENT_CAPABILITY not in ctx.capabilities:
        out.append(Issue(path=join(base, "judgment"), code="module_unavailable",
                         message=f"model judgment needs {JUDGMENT_CAPABILITY}, which is not available"))
    for path, source in named_sources(defn):
        path = join(base, path) if base else path
        if source not in ctx.sources:
            out.append(Issue(path=path, code="missing_source", message=f"source {source} is not configured"))
        elif ctx.scope_sources is not None and source not in ctx.scope_sources:
            out.append(Issue(path=path, code="scope_expansion",
                             message=f"source {source} is outside the approved scope"))
    return out


def validate_rule(raw: Any, ctx: RuleContext) -> tuple[RuleDefinition | None, list[Issue]]:
    defn, issues = schema_issues(raw, RuleDefinition, rule_shape)
    if defn is not None:
        issues += rule_issues(defn, ctx)
    return defn, issues
