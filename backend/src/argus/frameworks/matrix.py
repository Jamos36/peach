"""Coverage matrix (13C): per technique of one framework snapshot, six dimensions reported side by side and never
combined into one score or state.

    knowledge        the technique is an active entry of the snapshot shown. An import adds knowledge only.
    availability     could a configured source observe it now: the site's approved data-source mapping (technique
                     -> observation kinds, source -> observation kinds) joined with each source's live module
                     status and last contact (04D). Recomputed on every read; nothing is stored.
    implementation   approved local mapping rules (13B suggestion rules) and the latest revision of every detection
                     rule (15B) that names the technique, with their state.
    validation       replays and shadow runs of those detection rules (counts only, runs of the reader's cases).
    observation      findings of the reader's cases whose latest version holds an accepted mapping to it.
    confirmation     accepted, rejected and pending analyst decisions on those findings' mappings.

Unknown stays unknown: no mapping entry for a technique reports availability `unknown`, never `unavailable`;
a dimension the reader cannot see (module unavailable, missing permission) reports `unknown` with the reason and
no counts. Historical findings and their mappings are read, never rewritten: a disconnected or disabled source
changes availability only.
"""

import json
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Annotated, Literal

from pydantic import Field, NonNegativeInt

from argus.contracts import Contract, UtcDatetime
from argus.db import list_sources, now_utc, ts
from argus.db.source_status import SourceContact, load_contacts

from .catalog import Entry, Framework, LocalMappings, SnapshotRef

ObsKind = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.]{0,63}$")]
SourceId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")]
State = Literal["available", "degraded", "unknown", "unavailable"]


# Site data-source mapping -----------------------------------------------------------------------------------

class TechniqueRequirement(Contract):
    """A technique is observable when any one of `any_of` observation kinds comes from a usable source."""

    framework: Framework
    external_id: Annotated[str, Field(pattern=r"^(AML\.)?T\d{4}(\.\d{3})?$")]
    any_of: tuple[ObsKind, ...] = Field(min_length=1)


class CoverageConfig(Contract):
    """`config` of the approved site file `<config_dir>/framework_coverage.json`. No defaults (P-007)."""

    source_observations: dict[SourceId, tuple[ObsKind, ...]]  # what each configured source can observe
    techniques: tuple[TechniqueRequirement, ...]


# Dimensions -------------------------------------------------------------------------------------------------

class SourceAvailability(Contract):
    source_id: str
    name: str | None = None
    kind: str | None = None
    state: State
    reason: str | None = None  # not_configured | module_<status> | disconnected | not_contacted
    module_status: str | None = None
    last_success_at: UtcDatetime | None = None
    last_failure_at: UtcDatetime | None = None
    last_failure_code: str | None = None
    observations: tuple[str, ...] = ()


class Availability(Contract):
    state: State
    reason: str | None = None  # config_unset | no_data_source_mapping | no_source_declared
    required_any_of: tuple[str, ...] = ()
    uncovered: tuple[str, ...] = ()  # required kinds without an available source
    sources: dict[State, int] = Field(default_factory=dict)  # per source state; empty when unknown


class RuleRef(Contract):
    kind: Literal["mapping_rule", "detection_rule"]
    rule_id: str
    revision: int | None = None
    name: str
    state: Literal["approved", "unapproved", "draft", "proposed", "approved_for_shadow"]


class Implementation(Contract):
    state: Literal["approved", "unapproved", "none", "unknown"]
    reason: str | None = None
    counts: dict[str, int] = Field(default_factory=dict)  # per RuleRef.state


class RuleValidation(Contract):
    rule_id: str
    revision: int
    replay_ids: tuple[str, ...]  # unexpired replays of runs of the reader's cases that evaluated a run
    replays_unevaluated: NonNegativeInt  # replays where no run had the inputs the rule reads
    shadow_runs: NonNegativeInt  # evaluated shadow runs of the reader's cases
    shadow_inputs_unavailable: NonNegativeInt
    shadow_match_days: NonNegativeInt  # days with at least one shadow match (all runs; counts only)


class Validation(Contract):
    state: Literal["validated", "not_validated", "no_detection_rules", "unknown"]
    reason: str | None = None
    replays: NonNegativeInt | None = None
    shadow_runs: NonNegativeInt | None = None


class Observation(Contract):
    findings: NonNegativeInt
    cases: NonNegativeInt


class Confirmation(Contract):
    accepted: NonNegativeInt
    rejected: NonNegativeInt
    pending: NonNegativeInt


class Cell(Contract):
    external_id: str
    name: str
    kind: Literal["technique", "subtechnique"]
    parent: str | None = None
    tactics: tuple[str, ...]
    availability: Availability
    implementation: Implementation
    validation: Validation
    observation: Observation
    confirmation: Confirmation


class FindingMappingRef(Contract):
    finding_id: str
    version: int
    case_id: str
    decision: str
    catalog_version: str
    catalog_sha256: str | None = None
    snapshot_matches: bool  # mapped against the snapshot shown
    source: str | None = None
    decided_at: UtcDatetime | None = None


class CellDetail(Contract):
    snapshot: SnapshotRef
    cell: Cell
    description: str
    sources: tuple[SourceAvailability, ...]  # sources declared for the required observation kinds
    rules: tuple[RuleRef, ...]
    validation: tuple[RuleValidation, ...]
    findings: tuple[FindingMappingRef, ...]  # reader's cases only


class TacticColumn(Contract):
    external_id: str | None  # None: techniques without a known tactic in this snapshot
    name: str
    techniques: tuple[str, ...]


class Unmatched(Contract):
    """A rule or finding names an ID that is not an active entry of the snapshot shown (kept as recorded)."""

    external_id: str
    retired: str | None = None  # revoked | deprecated in this snapshot, else absent from it
    rules: NonNegativeInt
    findings: NonNegativeInt


class Matrix(Contract):
    snapshot: SnapshotRef
    active: bool
    coverage_config: Literal["configured", "config_unset"]
    rules_dimensions: Literal["available", "module_unavailable", "permission_missing"]
    tactics: tuple[TacticColumn, ...]
    cells: tuple[Cell, ...]
    unmatched: tuple[Unmatched, ...]


# Inputs -----------------------------------------------------------------------------------------------------

def source_states(conn: sqlite3.Connection, module_status: Callable[[str], str | None],
                  cfg: CoverageConfig) -> dict[str, SourceAvailability]:
    """Live state of every source the mapping declares: module availability first, then last contact."""
    configured = {s.id: s for s in list_sources(conn)}
    contacts = load_contacts(conn)
    out = {}
    for sid, kinds in cfg.source_observations.items():
        src = configured.get(sid)
        if src is None:
            out[sid] = SourceAvailability(source_id=sid, state="unavailable", reason="not_configured",
                                          observations=tuple(sorted(set(kinds))))
            continue
        status = module_status(src.kind) or "unknown"
        contact = contacts.get(sid) or SourceContact()
        if status != "available":
            state, reason = "unavailable", f"module_{status}"
        else:
            state, reason = {"connected": ("available", None), "disconnected": ("degraded", "disconnected"),
                             "not_contacted": ("unknown", "not_contacted")}[contact.state]
        out[sid] = SourceAvailability(source_id=sid, name=src.name, kind=src.kind, state=state, reason=reason,
                                      module_status=status, last_success_at=contact.last_success_at,
                                      last_failure_at=contact.last_failure_at,
                                      last_failure_code=contact.last_failure_code,
                                      observations=tuple(sorted(set(kinds))))
    return out


def requirements(cfg: CoverageConfig | None, framework: str) -> dict[str, TechniqueRequirement]:
    return {} if cfg is None else {r.external_id: r for r in cfg.techniques if r.framework == framework}


def availability(cfg: CoverageConfig | None, req: TechniqueRequirement | None,
                 sources: dict[str, SourceAvailability]) -> tuple[Availability, list[SourceAvailability]]:
    if cfg is None:
        return Availability(state="unknown", reason="config_unset"), []
    if req is None:
        return Availability(state="unknown", reason="no_data_source_mapping"), []
    need = set(req.any_of)
    used = [s for s in sources.values() if need & set(s.observations)]
    if not used:
        return Availability(state="unavailable", reason="no_source_declared", required_any_of=req.any_of,
                            uncovered=req.any_of), []
    counts: dict[State, int] = defaultdict(int)
    for s in used:
        counts[s.state] += 1
    covered = {k for s in used if s.state == "available" for k in s.observations}
    state = next(s for s in ("available", "degraded", "unknown", "unavailable") if counts.get(s))
    return Availability(state=state, required_any_of=req.any_of,
                        uncovered=tuple(k for k in req.any_of if k not in covered), sources=dict(counts)), used


class RuleInputs(Contract):
    """Rule references and validation evidence per technique ID of one framework."""

    rules: dict[str, tuple[RuleRef, ...]]
    validation: dict[str, tuple[RuleValidation, ...]]


def rule_inputs(conn: sqlite3.Connection, framework: str, local: LocalMappings,
                visible_job: Callable[[str], bool]) -> RuleInputs:
    from argus.rules import list_rules  # the rules module is optional; read only when the caller may

    refs: dict[str, list[RuleRef]] = defaultdict(list)
    vals: dict[str, list[RuleValidation]] = defaultdict(list)
    for m in local.mappings:
        if m.framework == framework and (m.all_of or m.any_of):  # a predicate makes it a suggestion rule
            refs[m.external_id].append(RuleRef(kind="mapping_rule", rule_id=m.mapping_id, name=m.policy,
                                               state="approved" if m.is_rule else "unapproved"))
    now = ts(now_utc())
    for rev in list_rules(conn):
        ids = [t.external_id for t in rev.definition.techniques if t.framework == framework]
        if not ids or rev.state == "superseded":
            continue
        state = rev.state if rev.state != "approved_for_shadow" or rev.live_approval("shadow") else "unapproved"
        key = (rev.rule_id, rev.revision)
        replays, unevaluated = [], 0
        for rid, jobs, result in conn.execute(
                "SELECT id, job_ids_json, result_json FROM rule_replays WHERE rule_id = ? AND revision = ? AND "
                "(expires_at IS NULL OR expires_at > ?) ORDER BY created_at, id", (*key, now)):
            if not all(map(visible_job, json.loads(jobs))):
                continue
            if any(j["state"] == "evaluated" for j in json.loads(result)["jobs"]):
                replays.append(rid)
            else:  # no run had the inputs the rule reads: not validation evidence
                unevaluated += 1
        runs = [r for r in conn.execute("SELECT job_id, state FROM rule_shadow_runs WHERE rule_id = ? AND "
                                        "revision = ?", key) if visible_job(r[0])]
        match_days = conn.execute("SELECT count(*) FROM rule_shadow_days WHERE rule_id = ? AND revision = ? "
                                  "AND matches > 0", key).fetchone()[0]
        v = RuleValidation(rule_id=rev.rule_id, revision=rev.revision, replay_ids=tuple(replays),
                           replays_unevaluated=unevaluated,
                           shadow_runs=sum(r[1] == "evaluated" for r in runs),
                           shadow_inputs_unavailable=sum(r[1] == "inputs_unavailable" for r in runs),
                           shadow_match_days=match_days)
        for eid in ids:
            refs[eid].append(RuleRef(kind="detection_rule", rule_id=rev.rule_id, revision=rev.revision,
                                     name=rev.definition.name, state=state))
            vals[eid].append(v)
    return RuleInputs(rules={k: tuple(v) for k, v in refs.items()}, validation={k: tuple(v) for k, v in vals.items()})


def implementation(rules: Iterable[RuleRef] | None, reason: str | None = None) -> Implementation:
    if rules is None:
        return Implementation(state="unknown", reason=reason)
    counts: dict[str, int] = defaultdict(int)
    for r in rules:
        counts[r.state] += 1
    state = ("approved" if counts.get("approved") or counts.get("approved_for_shadow")
             else "unapproved" if counts else "none")
    return Implementation(state=state, counts=dict(counts))


def validation(vals: Iterable[RuleValidation] | None, reason: str | None = None) -> Validation:
    if vals is None:
        return Validation(state="unknown", reason=reason)
    vals = list(vals)
    if not vals:
        return Validation(state="no_detection_rules")
    replays = sum(len(v.replay_ids) for v in vals)
    shadow = sum(v.shadow_runs for v in vals)
    return Validation(state="validated" if replays or shadow else "not_validated", replays=replays,
                      shadow_runs=shadow)


def finding_mappings(conn: sqlite3.Connection, user_id: str, snapshot: SnapshotRef
                     ) -> dict[str, list[FindingMappingRef]]:
    """Mappings to `snapshot.framework` on the latest version of every unexpired finding of the user's cases."""
    out: dict[str, list[FindingMappingRef]] = defaultdict(list)
    rows = conn.execute(
        "SELECT f.id, f.version, f.case_id, f.body_json FROM findings f "
        "JOIN (SELECT id, max(version) AS v FROM findings GROUP BY id) m ON f.id = m.id AND f.version = m.v "
        "JOIN case_members cm ON cm.case_id = f.case_id AND cm.user_id = ? "
        "WHERE f.expires_at IS NULL OR f.expires_at > ? ORDER BY f.created_at, f.id", (user_id, ts(now_utc())))
    for fid, version, case_id, body in rows:
        for m in json.loads(body)["finding"].get("framework_mappings") or ():
            if m["framework"] != snapshot.framework:
                continue
            out[m["technique_id"]].append(FindingMappingRef(
                finding_id=fid, version=version, case_id=case_id, decision=m.get("analyst_decision", "pending"),
                catalog_version=m["catalog_version"], catalog_sha256=m.get("catalog_sha256"),
                snapshot_matches=(m["catalog_version"], m.get("catalog_sha256")) == (snapshot.version,
                                                                                      snapshot.sha256),
                source=m.get("source"), decided_at=m.get("decided_at")))
    return out


def observation(refs: Iterable[FindingMappingRef]) -> Observation:
    accepted = [r for r in refs if r.decision == "accepted"]
    return Observation(findings=len({r.finding_id for r in accepted}), cases=len({r.case_id for r in accepted}))


def confirmation(refs: Iterable[FindingMappingRef]) -> Confirmation:
    refs = list(refs)
    return Confirmation(**{d: sum(r.decision == d for r in refs) for d in ("accepted", "rejected", "pending")})


# Assembly ---------------------------------------------------------------------------------------------------

class Inputs(Contract):
    snapshot: SnapshotRef
    cfg: CoverageConfig | None
    sources: dict[str, SourceAvailability]
    rules: RuleInputs | None  # None: rules dimensions unknown (`rules_reason`)
    rules_reason: str | None = None
    findings: dict[str, list[FindingMappingRef]]


def cell(entry: Entry, inp: Inputs) -> tuple[Cell, list[SourceAvailability]]:
    eid = entry.external_id
    avail, used = availability(inp.cfg, requirements(inp.cfg, entry.framework).get(eid), inp.sources)
    rules = None if inp.rules is None else inp.rules.rules.get(eid, ())
    vals = None if inp.rules is None else inp.rules.validation.get(eid, ())
    refs = inp.findings.get(eid, [])
    return Cell(external_id=eid, name=entry.name, kind=entry.kind, parent=entry.parent, tactics=entry.tactics,
                availability=avail, implementation=implementation(rules, inp.rules_reason),
                validation=validation(vals, inp.rules_reason), observation=observation(refs),
                confirmation=confirmation(refs)), used


def _key(eid: str) -> tuple:
    return tuple(int(p) if p.isdigit() else p for p in eid.replace("AML.", "").lstrip("T").split("."))


def matrix(entries: list[Entry], inp: Inputs, active: bool, retired: Callable[[str], str | None],
           rules_dimensions: str) -> Matrix:
    by_id = {e.external_id: e for e in entries}
    techniques = sorted((e for e in entries if e.kind in ("technique", "subtechnique")),
                        key=lambda e: _key(e.external_id))
    cells = tuple(cell(e, inp)[0] for e in techniques)
    columns = []
    for t in sorted((e for e in entries if e.kind == "tactic"), key=lambda e: e.external_id):
        columns.append(TacticColumn(external_id=t.external_id, name=t.name, techniques=tuple(
            c.external_id for c in cells if t.external_id in c.tactics)))
    loose = tuple(c.external_id for c in cells if not any(x in by_id for x in c.tactics))
    if loose:
        columns.append(TacticColumn(external_id=None, name="No tactic in this snapshot", techniques=loose))
    named = set(inp.findings) | (set(inp.rules.rules) if inp.rules else set())
    known = {c.external_id for c in cells}
    unmatched = tuple(Unmatched(external_id=eid, retired=retired(eid),
                                rules=len(inp.rules.rules.get(eid, ())) if inp.rules else 0,
                                findings=len({r.finding_id for r in inp.findings.get(eid, [])}))
                      for eid in sorted(named - known, key=_key))
    return Matrix(snapshot=inp.snapshot, active=active,
                  coverage_config="configured" if inp.cfg is not None else "config_unset",
                  rules_dimensions=rules_dimensions, tactics=tuple(columns), cells=cells, unmatched=unmatched)


def detail(entry: Entry, inp: Inputs) -> CellDetail:
    c, used = cell(entry, inp)
    eid = entry.external_id
    return CellDetail(snapshot=inp.snapshot, cell=c, description=entry.description, sources=tuple(used),
                      rules=inp.rules.rules.get(eid, ()) if inp.rules else (),
                      validation=inp.rules.validation.get(eid, ()) if inp.rules else (),
                      findings=tuple(inp.findings.get(eid, ())))
