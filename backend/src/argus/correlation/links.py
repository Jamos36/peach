"""Observations and links (09A) over resolved event frames (pipeline EVENT_SCHEMA + resolve columns).

prepare   exact replays removed (identity.dedup_exact), cross-source copies merged (identity.link_copies): each
          observed fact counts once, with the source lineages behind it
link      events sharing a configured key value, adjacent in time on that key, within the link window allowing for
          timestamp precision and configured clock skew. Proximity alone never links: a pair with no shared key is at
          most reported as co-occurrence context (co_occurrences), never as a link
"""

import hashlib
import hmac
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from itertools import pairwise

import polars as pl

from argus.adapters.common import cursor_key
from argus.contracts import EventRef
from argus.identity import dedup_exact, lineage_root, link_copies
from argus.settings import Settings

from .model import (
    STRENGTH_RANK,
    CompetingExplanation,
    CoOccurrence,
    CorrelationConfig,
    KeyRule,
    Link,
    Observation,
    SharedKey,
)

PRECISION_SECONDS = {"day": 86400.0, "second": 1.0, "millisecond": 1e-3, "microsecond": 1e-6, "nanosecond": 1e-9}
CO_OCCURRENCE_NOTE = "close in time only; no shared identity or resource key; not linked"


@dataclass
class Prepared:
    observations: list[Observation]
    keys: dict[str, dict[str, set[str]]]  # obs_id -> rule -> normalized key values
    actions: dict[str, set[str]]
    raw_subjects: dict[str, set[str]]
    rows: int = 0
    duplicates_removed: int = 0
    copies_collapsed: int = 0
    by_id: dict[str, Observation] = field(default_factory=dict)


def _norm(rule: KeyRule, value: object) -> str | None:
    if value is None:
        return None
    v = str(value).strip()
    if rule.case_insensitive:
        v = v.casefold()
    return v if v and (rule.pattern is None or re.fullmatch(rule.pattern, v)) else None


def prepare(frame: pl.DataFrame, cfg: CorrelationConfig, derived_from: Mapping[str, str]) -> Prepared:
    """Frame (with resolved_subject and resolution_status) -> observations in temporal order."""
    deduped, _ = dedup_exact(frame)
    copies, _ = link_copies(deduped, timedelta(seconds=cfg.copy_tolerance_seconds))
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for i, row in enumerate(copies.iter_rows(named=True)):
        g = row.get("copy_group")
        groups[("g", g) if g is not None else ("r", i)].append(row)
    ordered = sorted(groups.values(), key=lambda rs: (min(r["ts_utc"] for r in rs),
                                                      min((r["source_id"], r["source_event_id"] or "",
                                                           r["raw_locator"] or "") for r in rs)))
    prep = Prepared([], {}, {}, {}, rows=frame.height, duplicates_removed=frame.height - deduped.height,
                    copies_collapsed=deduped.height - len(ordered))
    for n, rows in enumerate(ordered, 1):
        oid = f"obs-{n}"
        sources = sorted({r["source_id"] for r in rows})
        subjects = {r["resolved_subject"] for r in rows if r.get("resolution_status") == "resolved"}
        obs = Observation(
            obs_id=oid, refs=tuple(EventRef(source_id=r["source_id"], source_event_id=r["source_event_id"],
                                            raw_locator=r["raw_locator"]) for r in rows),
            source_ids=tuple(sources), lineages=tuple(sorted({lineage_root(s, derived_from) for s in sources})),
            at=min(r["ts_utc"] for r in rows),
            precision_seconds=max(PRECISION_SECONDS.get(r["precision"], PRECISION_SECONDS["day"]) for r in rows),
            subject_id=next(iter(subjects)) if len(subjects) == 1 else None)
        prep.observations.append(obs)
        prep.by_id[oid] = obs
        prep.keys[oid] = {k.name: {v for r in rows if (v := _norm(k, r.get(k.column))) is not None}
                          for k in cfg.keys}
        prep.actions[oid] = {r["action"] for r in rows if r["action"] is not None}
        prep.raw_subjects[oid] = {r["subject_ref"] for r in rows if r["subject_ref"] is not None}
    return prep


def _duration(seconds: float) -> str:
    if seconds < 1:
        return (f"{seconds:.9f}".rstrip("0").rstrip(".") or "0") + "s"
    total = round(seconds)
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    return "".join(f"{v}{u}" for v, u in ((h, "h"), (m, "m")) if v or (u == "m" and h)) + f"{s}s"


_RUN_KEY_DOMAIN = b"argus.run_key/1\x00"
_DIGEST_DOMAIN = b"argus.correlation.key/1\x00"


def run_key(settings: Settings, run_id: str, purpose: str = "correlation") -> str:
    """The run's secret digest key for `purpose` (hex): HMAC-SHA256 of the purpose and run id under the deployment
    key (`<state_dir>/cursor.key`). Pass it as `salt` (correlation, graph); it is never stored or shown."""
    msg = _RUN_KEY_DOMAIN + purpose.encode() + b"\x00" + run_id.encode()
    return hmac.new(cursor_key(settings), msg, hashlib.sha256).hexdigest()


def _digest(salt: str, rule: str, value: str) -> str:
    """Keyed digest of a shared key value: HMAC-SHA256 under `salt` (the run key), so it cannot be recomputed from
    a guessed value without the deployment key."""
    return hmac.new(salt.encode(), _DIGEST_DOMAIN + f"{rule}\x00{value}".encode(), hashlib.sha256).hexdigest()[:24]


def _skew(cfg: CorrelationConfig, obs: Observation) -> float | None:
    vals = [cfg.clock_skew_seconds.get(s) for s in obs.source_ids]
    return None if None in vals else max(vals)


def _competing(cfg: CorrelationConfig, shared: dict[str, set[str]], acts_a: set[str], acts_b: set[str],
               rules: Mapping[str, KeyRule]) -> tuple[CompetingExplanation, ...]:
    out = []
    for c in cfg.context:
        if c.key_rule in shared and shared[c.key_rule] & {_norm(rules[c.key_rule], v) for v in c.values}:
            out.append(CompetingExplanation(kind=c.kind, note=c.note,
                                            basis=f"the shared {rules[c.key_rule].label} is listed for '{c.kind}'"))
        elif c.actions and acts_a & set(c.actions) and acts_b & set(c.actions):
            out.append(CompetingExplanation(kind=c.kind, note=c.note,
                                            basis=f"both events have an action listed for '{c.kind}'"))
    return tuple(out)


def _explain(a: Observation, b: Observation, labels: list[str], delta: float, prec: float, skew: float,
             order: str, window: str, cfg: CorrelationConfig, independent: bool,
             competing: tuple[CompetingExplanation, ...]) -> str:
    unc = prec + skew
    text = (f"{a.obs_id} ({', '.join(a.source_ids)}) and {b.obs_id} ({', '.join(b.source_ids)}) share "
            f"{', '.join(labels)}. {b.obs_id} was recorded {_duration(delta)} after {a.obs_id} "
            f"(±{_duration(unc)}: ±{_duration(prec)} timestamp precision, ±{_duration(skew)} configured clock skew)")
    if order == "indeterminate":
        text += "; their order is uncertain within that margin"
    limit = _duration(cfg.max_link_seconds)
    text += (f"; within the {limit} link window" if window == "within" else
             f"; beyond the {limit} link window by less than the timing uncertainty")
    text += (f". Sources independent: {'yes' if independent else 'no'} "
             f"(lineages {', '.join(a.lineages)} / {', '.join(b.lineages)}).")
    if competing:
        text += " Configured competing explanations: " + ", ".join(c.kind for c in competing) + "."
    return text + " Shared keys and timing show association only, not that one event led to the other."


@dataclass
class Linked:
    links: list[Link]
    unlinked_skew_unset: int
    unlinked_uncertain: int


def link(prep: Prepared, cfg: CorrelationConfig, salt: str) -> Linked:
    rules = {k.name: k for k in cfg.keys}
    groups: dict[tuple[str, str], list[Observation]] = defaultdict(list)
    for obs in prep.observations:
        for rule, values in prep.keys[obs.obs_id].items():
            for v in values:
                groups[(rule, v)].append(obs)
    sharing = {o.obs_id for g in groups.values() if len(g) > 1 for o in g}
    skew_unset = {o for o in sharing if _skew(cfg, prep.by_id[o]) is None}
    uncertain = {o for o in sharing - skew_unset
                 if prep.by_id[o].precision_seconds + _skew(cfg, prep.by_id[o]) > cfg.max_uncertainty_seconds}
    excluded = skew_unset | uncertain
    pairs: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for (rule, v), members in groups.items():
        members = [o for o in members if o.obs_id not in excluded]  # already in temporal order
        for a, b in pairwise(members):
            pairs[(a.obs_id, b.obs_id)][rule].add(v)
    links = []
    for (ia, ib), shared in pairs.items():
        a, b = prep.by_id[ia], prep.by_id[ib]
        delta = (b.at - a.at).total_seconds()
        prec, skew = a.precision_seconds + b.precision_seconds, _skew(cfg, a) + _skew(cfg, b)
        unc = prec + skew
        if unc > cfg.max_uncertainty_seconds:
            uncertain |= {ia, ib}
            continue
        if delta > cfg.max_link_seconds + unc:
            continue
        window = "within" if delta <= cfg.max_link_seconds else "within_uncertainty"
        order = "preceded" if delta > unc else "indeterminate"
        independent = set(a.lineages).isdisjoint(b.lineages)
        keys = tuple(sorted((SharedKey(rule=r, label=rules[r].label, strength=rules[r].strength,
                                       key_digest=_digest(salt, r, v)) for r, vs in shared.items() for v in vs),
                            key=lambda k: (STRENGTH_RANK[k.strength], k.rule, k.key_digest)))
        competing = _competing(cfg, shared, prep.actions[ia], prep.actions[ib], rules)
        labels = list(dict.fromkeys(k.label for k in keys))
        links.append(Link(
            link_id=f"link-{ia}-{ib}", earlier=ia, later=ib, order=order, strength=keys[0].strength, keys=keys,
            delta_seconds=delta, precision_seconds=prec, skew_seconds=skew, window=window, independent=independent,
            competing=competing,
            explanation=_explain(a, b, labels, delta, prec, skew, order, window, cfg, independent, competing)))
    links.sort(key=lambda lk: (prep.by_id[lk.earlier].at, prep.by_id[lk.later].at, lk.link_id))
    return Linked(links, len(skew_unset), len(uncertain))


def co_occurrences(prep: Prepared, links: list[Link], cfg: CorrelationConfig) -> tuple[list[CoOccurrence], bool]:
    """Neighbouring observations within the link window that share no key: context, never links."""
    linked = {(lk.earlier, lk.later) for lk in links}
    out = []
    obs = prep.observations
    for a, b in pairwise(obs):
        delta = (b.at - a.at).total_seconds()
        ka, kb = prep.keys[a.obs_id], prep.keys[b.obs_id]
        if (delta <= cfg.max_link_seconds and (a.obs_id, b.obs_id) not in linked
                and not any(ka[r] & kb[r] for r in ka)):
            out.append(CoOccurrence(earlier=a.obs_id, later=b.obs_id, delta_seconds=delta, note=CO_OCCURRENCE_NOTE))
    return out[:cfg.max_co_occurrences], len(out) > cfg.max_co_occurrences
