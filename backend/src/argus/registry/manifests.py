"""Every known module's manifest, in one place. Owning roles add or edit their entry here (via the lead).

A manifest whose `package` cannot be found reports as absent. UI routes and analyses listed here are hidden
or reported unavailable whenever the module is not available.
"""

from argus.contracts import CONTRACT_VERSIONS, ModuleManifest

_SRC = {"source_adapter": (1,), "normalized_event": (1,), "coverage": (1,)}


def _m(id: str, package: str, provides: set[str], analyses: tuple[str, ...], ui_routes: tuple[str, ...] = (),
       requires: set[str] = frozenset(), contracts: dict[str, tuple[int, ...]] | None = None,
       kind: str = "optional", probe: str | None = None) -> ModuleManifest:
    return ModuleManifest(id=id, version="0.1.0", kind=kind, package=package, provides=frozenset(provides),
                          requires=frozenset(requires), contracts=contracts or {}, ui_routes=ui_routes,
                          analyses=analyses, probe=probe)


def _source(id: str, label: str, extra: set[str] = frozenset(), probe: str | None = None) -> ModuleManifest:
    return _m(id, f"argus.adapters.{id}", {f"source.{id}", *extra}, (f"{label} retrieval",),
              (f"/setup/sources/{id}",), contracts=_SRC, probe=probe)


MANIFESTS: tuple[ModuleManifest, ...] = (
    _m("core", "argus", {"core.runs", "core.jobs"}, (), ("/", "/investigations", "/setup"),
       contracts={k: (v,) for k, v in CONTRACT_VERSIONS.items()}, kind="mandatory"),
    _source("file_export", "File export (CSV, JSON, JSONL)"),
    _source("elastic", "Elasticsearch/OpenSearch"),
    _source("splunk", "Splunk"),
    # Drivers are optional extras; the probe reports absent when none imports (e.g. pyodbc without libodbc).
    _source("sql", "SQL view", {"source.sql.postgres", "source.sql.mysql", "source.sql.mssql"},
            probe="argus.adapters.sql.dialects:probe"),
    _source("rest", "Internal REST"),
    _m("analytics", "argus.analytics", {"analytics.baseline"},
       ("per-account daily features", "baseline deviation"), ("/analytics",)),
    _m("inference", "argus.inference", {"inference.model"}, ("model-assisted evidence review",),
       ("/setup/models",)),
    # Model review is optional inside discovery (reported unavailable per candidate); ranking needs analytics only.
    _m("discovery", "argus.discovery", {"discovery.windows"}, ("ranked review periods",), ("/discovery",),
       requires={"analytics.baseline"}),
    _m("correlation", "argus.correlation", {"correlation.history"}, ("historical correlation",),
       ("/correlation",), requires={"discovery.windows"}),
    _m("commands", "argus.commands", {"commands.parse", "commands.review"}, ("command and script review",), ("/commands",),
       requires={"analytics.baseline"}),
    _m("ai_governance", "argus.aigov", {"aigov.review"}, ("AI activity review",), ("/ai-governance",)),
    _m("frameworks", "argus.frameworks", {"frameworks.catalog", "frameworks.attack", "frameworks.atlas"},
       ("ATT&CK and ATLAS mapping",), ("/frameworks",)),
    _m("graph", "argus.graph", {"graph.relationships"}, ("relationship analysis",), ("/graph",),
       requires={"correlation.history"}),
    _m("alerts", "argus.alerts", {"alerts.manual"}, ("manual alerts",), ("/alerts",)),
    # Versioned detection rules (15B): replay and shadow read stored analytics outputs; never publish.
    _m("rules", "argus.rules", {"rules.versioned"}, ("detection rules", "rule replay and shadow evaluation"),
       ("/rules",), requires={"analytics.baseline"}),
    _m("assistant", "argus.assistant", {"assistant.chat"}, ("conversational investigation",), ("/assistant",),
       requires={"inference.model"}),
    _m("reports", "argus.reports", {"reports.render"}, ("case reports",), ("/reports",)),
)
