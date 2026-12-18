"""Pure rule evaluation over facts: unit matches, then dedup and cooldown in day order.

    matches = evaluate(defn.condition, facts)          # one Match per (subject, day) unit where the condition holds
    outcome = fire(defn, matches, last_fired={})       # would-be alerts, duplicates and cooldown suppressions

Facts come from stored run outputs (argus.rules.facts) or inline in tests; nothing here reads records or the
database, and nothing here creates or publishes an alert.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date

from argus.contracts import Contract

from .model import All, Any_, Fact, Not, RuleDefinition, Test

MAX_REFS = 10  # references kept per match


class RuleFact(Contract):
    """One stored output reduced to the typed attributes rules may test, with opaque references."""

    kind: str
    subject_ref: str
    day: date
    attrs: dict[str, bool | float | str | tuple[str, ...] | None]
    refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class Match:
    subject_ref: str
    day: date
    refs: tuple[str, ...]


@dataclass
class Firing:
    """Result of dedup and cooldown over matches."""

    fired: list[Match] = field(default_factory=list)  # would-be alerts
    duplicates: list[Match] = field(default_factory=list)  # same dedup key as an earlier would-be alert
    cooled: list[Match] = field(default_factory=list)  # suppressed by the subject's cooldown
    last_fired: dict[str, date] = field(default_factory=dict)  # subject -> last would-be alert day


def _test(t: Test, v) -> bool:
    if v is None:
        return False  # an absent value never satisfies a test (unknown is not zero)
    match t.op:
        case "eq":
            return v == t.value
        case "ne":
            return v != t.value
        case "gt":
            return v > t.value
        case "gte":
            return v >= t.value
        case "lt":
            return v < t.value
        case "lte":
            return v <= t.value
        case "abs_gte":
            return abs(v) >= t.value
        case "in":
            return v in t.value
        case "contains":
            return t.value in v
    return False


def _passing(p: Fact, unit: list[RuleFact]) -> list[RuleFact]:
    return [f for f in unit if f.kind == p.kind and all(_test(t, f.attrs.get(t.field)) for t in p.where)]


def holds(c, unit: list[RuleFact]) -> tuple[bool, tuple[str, ...]]:
    """(condition holds, references of the facts that made positive predicates hold)."""
    if isinstance(c, Fact):
        hits = _passing(c, unit)
        ok = len(hits) >= c.min_count
        return ok, tuple(r for f in hits for r in f.refs) if ok else ()
    if isinstance(c, Not):
        ok, _ = holds(c.of, unit)
        return not ok, ()
    results = [holds(x, unit) for x in c.of]
    if isinstance(c, All):
        ok = all(r for r, _ in results)
        return ok, tuple(ref for r, refs in results for ref in refs) if ok else ()
    assert isinstance(c, Any_)
    ok = any(r for r, _ in results)
    return ok, tuple(ref for r, refs in results if r for ref in refs)


def evaluate(condition, facts: Iterable[RuleFact]) -> list[Match]:
    """Matches in (day, subject) order."""
    units: dict[tuple[date, str], list[RuleFact]] = defaultdict(list)
    for f in facts:
        units[(f.day, f.subject_ref)].append(f)
    out = []
    for (day, subject), unit in sorted(units.items()):
        ok, refs = holds(condition, unit)
        if ok:
            out.append(Match(subject, day, tuple(dict.fromkeys(refs))[:MAX_REFS]))
    return out


def fire(defn: RuleDefinition, matches: Iterable[Match], last_fired: Mapping[str, date] | None = None) -> Firing:
    """Dedup by the rule's key (within these matches), then the per-subject cooldown: a would-be alert on day d
    suppresses the subject's matches on days d+1 .. d+cooldown_days. `last_fired` carries cooldown state in."""
    out = Firing(last_fired=dict(last_fired or {}))
    seen: set[tuple] = set()
    for m in sorted(matches, key=lambda m: (m.day, m.subject_ref)):
        key = tuple(m.subject_ref if k == "subject" else m.day for k in defn.dedup_by)
        if key in seen:
            out.duplicates.append(m)
            continue
        last = out.last_fired.get(m.subject_ref)
        if last is not None and 0 < (m.day - last).days <= defn.cooldown_days:
            out.cooled.append(m)
            continue
        seen.add(key)
        out.fired.append(m)
        if last is None or m.day > last:
            out.last_fired[m.subject_ref] = m.day
    return out
