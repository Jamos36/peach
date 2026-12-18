"""Relationship graph contracts (14A): site configuration, nodes, time-bounded evidence edges, truncation.

Every edge carries its period [first, last) over the records behind it, the sources and source lineages, a bounded
sample of event references and the basis of the association. Devices and resources used by more than one identity
keep every user (ownership "shared" or "sequential"); no owner is ever chosen. Accounts are joined to each other only
by records of a configured direct-interaction kind; shared infrastructure never joins them.
"""

from typing import Literal

from pydantic import Field, NonNegativeInt, PositiveFloat, PositiveInt

from argus.contracts import Contract, EventRef, Interval, UtcDatetime
from argus.correlation.model import SourceRead

NodeKind = Literal["account", "agent", "device", "resource", "model", "observation"]
NODE_KINDS: tuple[NodeKind, ...] = ("account", "agent", "device", "resource", "model", "observation")
EdgeKind = Literal[
    "used_on",              # account -> device: records of the account name the device
    "accessed",             # account -> resource
    "resource_on_device",   # device -> resource: one record names both
    "authorized", "transferred", "present", "executed", "remotely_invoked",  # account -> model (12A states)
    "acted_for",            # agent -> account: delegation in effect (delegation export)
    "recorded_for",         # observation -> account
    "names_device", "names_resource",  # observation -> device / resource
    "linked",               # observation -> observation: 09A link (shared key, temporal order only)
    "interacted",           # account -> account: a configured direct-interaction record only
]
Basis = Literal[
    "direct_subject_reference",  # the source names the approved subject id itself
    "directory_authority",       # alias resolved through the identity directory at the record's time
    "strong_key",                # file hash, hosted route or other configured strong key
    "weak_name_match",           # model name (and version) only
    "ambiguous_match",           # several catalog entries fit
    "unmatched_artifact",        # artifact as the records described it, no catalog entry
    "grant_authority",           # effective access grant export
    "delegation_authority",      # delegation export
    "same_record",               # both ends are named by the same records
    "shared_resource_key",       # 09A link over a shared resource
    "same_subject_sequence",     # 09A link over the same resolved subject
    "configured_direct_interaction",
]
Ownership = Literal["single", "sequential", "shared"]

SHARED_LABEL = "shared infrastructure — not evidence of collaboration"
STATEMENT = ("Edges state what records show for each pair over the stated period, with their sources and basis. "
             "A device or resource used by several identities is shared infrastructure, not evidence of "
             "collaboration, and no owner is chosen for it. Accounts are joined to each other only by records of a "
             "configured direct-interaction kind. Identities outside the run appear as counts only.")


class InteractionRule(Contract):
    """Records of `source_id` with one of `actions` are direct interactions whose resource field names the
    counterpart identity (resolved like the source's subjects). Site-approved; none by default."""

    source_id: str = Field(min_length=1)
    actions: tuple[str, ...] = Field(min_length=1)
    note: str = Field(min_length=1, max_length=200)


class GraphConfig(Contract):
    """Site configuration (P-007: no defaults; tests set explicit values)."""

    max_events: PositiveInt  # rows read per build, split across the run's sources
    source_timeout_seconds: PositiveFloat
    max_neighbors: PositiveInt  # edges followed per node in one expansion
    max_nodes: PositiveInt  # nodes returned per expansion
    max_depth: PositiveInt  # hops from the anchor
    max_refs: PositiveInt  # event references kept per edge
    fold_device_case: bool
    fold_resource_case: bool
    interactions: tuple[InteractionRule, ...] = ()


class Node(Contract):
    node_id: str
    kind: NodeKind
    label: str | None = None  # subject id, catalog id or the record's normalized value (inert text)
    first_seen: UtcDatetime | None = None
    last_seen: UtcDatetime | None = None
    records: NonNegativeInt = 0
    account_types: tuple[str, ...] = ()  # directory account types seen (direct sources state none)
    ownership: Ownership | None = None  # devices and resources
    accounts: tuple[str, ...] = ()  # devices and resources: run account node ids that used it
    other_identities: NonNegativeInt = 0  # distinct identities outside the run or unresolved: count only
    unattributed_records: NonNegativeInt = 0  # records whose identity is not a run subject: count only


class Edge(Contract):
    edge_id: str
    kind: EdgeKind
    source: str  # node ids
    target: str
    period: Interval  # [first record, last record + 1µs); grants: effective window inside the run
    source_ids: tuple[str, ...]
    lineages: tuple[str, ...]  # independent source lineages behind the edge
    records: NonNegativeInt | None  # None: not a record count (grants)
    refs: tuple[EventRef, ...] = ()
    refs_truncated: bool = False
    basis: Basis
    authorities: tuple[str, ...] = ()  # directory, grant or delegation authorities asserting the basis
    ambiguous: bool = False  # the device or resource end is used by several identities: no ownership implied
    note: str | None = None


class SharedInfrastructure(Contract):
    node_id: str
    kind: NodeKind
    ownership: Ownership
    accounts: tuple[str, ...]  # run account node ids
    other_identities: NonNegativeInt
    overlap: Interval | None  # when two identities used it at the same time; None: one after another
    label: str = SHARED_LABEL


class Inputs(Contract):
    sources: tuple[SourceRead, ...]
    rows: NonNegativeInt
    correlation_summaries: NonNegativeInt  # stored 09A summaries of the job drawn in as observations
    aigov_review: bool  # a stored 12A review drawn in as model edges


class Graph(Contract):
    """The whole case-scoped graph of one run, built in memory per request and never stored."""

    nodes: tuple[Node, ...]
    edges: tuple[Edge, ...]
    shared: tuple[SharedInfrastructure, ...]
    inputs: Inputs
    other_interactions: NonNegativeInt = 0  # configured interactions with identities outside the run: count only


class Truncation(Contract):
    retrieval: bool  # a source read stopped at the event cap or failed
    neighbors_omitted: NonNegativeInt  # edges not followed: per-node neighbor cap
    nodes_omitted: NonNegativeInt  # distinct nodes not added: node cap
    depth_limited: NonNegativeInt  # returned nodes at the depth limit with further neighbors


class NodeRow(Contract):
    node_id: str
    kind: NodeKind
    label: str | None
    first_seen: UtcDatetime | None
    last_seen: UtcDatetime | None
    records: int
    ownership: Ownership | None
    other_identities: int


class EdgeRow(Contract):
    edge_id: str
    kind: EdgeKind
    source: str
    source_label: str | None
    target: str
    target_label: str | None
    start: UtcDatetime
    end: UtcDatetime
    records: int | None
    sources: str  # comma-separated source ids
    lineages: int
    basis: Basis
    ambiguous: bool


class Table(Contract):
    nodes: tuple[NodeRow, ...]
    edges: tuple[EdgeRow, ...]


class Neighborhood(Contract):
    anchor: str | None  # None: every run account as a seed
    depth: int
    kinds: tuple[NodeKind, ...] | None
    nodes: tuple[Node, ...]
    edges: tuple[Edge, ...]
    shared_infrastructure: tuple[SharedInfrastructure, ...]
    truncation: Truncation
    table: Table
    inputs: Inputs
    statement: str = STATEMENT
