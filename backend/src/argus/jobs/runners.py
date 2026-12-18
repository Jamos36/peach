"""Worker runner wiring shared by the API process and `python -m argus.worker`.

Both pipeline runners (single source 04A/05A and planned 04B/05B) are wrapped with behavioral analytics (06A):
analysis runs after the windows, inside the job, only when the frozen plan lists the "analytics" module. Then the
07C background discovery review pass runs when the plan lists "discovery" and review is configured, then the 15B
rule shadow evaluation (argus.rules.shadow) when any revision is approved for shadow, then the 15C rollout
evaluation (argus.alerts.rollout) when any rule revision has a current activation. The rule layers are wired only
while their modules are available in the registry (21B-M3): shadow needs `rules`, rollout `rules` and `alerts`.
Module enablement changes only at restart, so the startup check suffices.

Discovery (08A) reads `<config_dir>/discovery.json` with the same envelope (`config` a DiscoveryConfig), loaded once
at startup into app.state.discovery_config.

The analytics configuration is site configuration (P-007, no defaults): `<config_dir>/analytics.json`

    {"approved": true, "approved_by": "<approval reference>", "version": "<label>", "config": {AnalyticsConfig}}

It carries the optional 06B `calendar` and `changes` settings too and is read once per job. A missing file leaves
analytics `config_unset`. A file that is not approved or does not validate is treated the same way (never
guessed or partially applied) and logged by reason code only.
"""

import logging
from collections.abc import Callable, Sequence

from pydantic import Field

from argus.analytics import AnalyticsConfig, ChangeInputs, with_analysis
from argus.contracts import Contract
from argus.db import Database
from argus.identity import Directory
from argus.pipeline import KIND as SINGLE_SOURCE
from argus.pipeline import Binder
from argus.pipeline import make_runner as single_source_runner
from argus.pipeline.planner import KIND as PLANNED
from argus.pipeline.planner import make_runner as planned_runner
from argus.registry import ModuleRegistry
from argus.settings import Settings
from argus.worker import RUNNERS, Runner

log = logging.getLogger(__name__)

ANALYTICS_FILE = "analytics.json"


DISCOVERY_FILE = "discovery.json"


class AnalyticsSiteConfig(Contract):
    approved: bool
    approved_by: str | None = Field(default=None, min_length=1)
    version: str = Field(min_length=1)
    config: AnalyticsConfig


def _load_site_config(settings: Settings, filename: str, model: type[Contract], label: str):
    """The `config` of an approved site file `{"approved", "approved_by", "version", "config"}`, else None."""
    try:
        raw = (settings.config_dir / filename).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        log.warning("%s configuration unreadable", label)
        return None
    try:
        site = model.model_validate_json(raw)
    except ValueError:
        log.warning("%s configuration invalid", label)
        return None
    if not site.approved or not site.approved_by:
        log.warning("%s configuration not approved", label)
        return None
    return site.config


def load_analytics_config(settings: Settings) -> AnalyticsConfig | None:
    """The approved site analytics configuration, or None (missing, not approved or invalid)."""
    return _load_site_config(settings, ANALYTICS_FILE, AnalyticsSiteConfig, "analytics")


def load_discovery_config(settings: Settings):
    """The approved site discovery configuration (`<config_dir>/discovery.json`, same envelope as analytics,
    `config` a DiscoveryConfig), or None: discovery then reports config_unset."""
    from argus.discovery.candidates import DiscoveryConfig  # optional module; imported only when asked for

    class DiscoverySiteConfig(Contract):
        approved: bool
        approved_by: str | None = Field(default=None, min_length=1)
        version: str = Field(min_length=1)
        config: DiscoveryConfig

    return _load_site_config(settings, DISCOVERY_FILE, DiscoverySiteConfig, "discovery")


def change_inputs(directory: Callable[[], Directory | None] | None = None,
                  grants: Callable[[], Sequence | None] | None = None) -> Callable[[], ChangeInputs | None]:
    """Per-job 06B context: the site identity directory and grant records when providers exist, else None."""

    def inputs() -> ChangeInputs | None:
        d = directory() if directory else None
        g = grants() if grants else None
        return None if d is None and g is None else ChangeInputs(directory=d, grants=g)

    return inputs


RULES_CAPABILITY = "rules.versioned"
ALERTS_CAPABILITY = "alerts.manual"


def with_rule_layers(runner: Runner, db: Database, settings: Settings, capabilities: frozenset[str],
                     publisher: Callable[[], object] | None = None) -> Runner:
    """Wrap `runner` with 15B shadow evaluation (when `rules` is available) and 15C rollout (when `rules` and
    `alerts` are available). A disabled module leaves its rule data untouched and creates no rule alert."""
    if RULES_CAPABILITY not in capabilities:
        return runner
    try:
        from argus.rules.shadow import with_shadow  # optional module
    except ImportError:
        return runner
    # 15B shadow evaluation of approved-for-shadow rule revisions on the job's stored outputs: counts and a
    # bounded sample only; never an alert, a publisher call or a notification.
    shadowed = with_shadow(runner, db, discovery_config=lambda: load_discovery_config(settings))
    if ALERTS_CAPABILITY not in capabilities:
        return shadowed
    try:
        from argus.alerts import LocalOnlyPublisher
        from argus.alerts.rollout import with_rollout  # optional modules
    except ImportError:
        return shadowed
    # 15C: activated revisions create production alerts only when every gate passes (production authorized,
    # non-test run, active and within ceilings); otherwise their matches are counted as suppressed.
    return with_rollout(shadowed, db, settings=lambda: settings,
                        publisher=publisher or (lambda: LocalOnlyPublisher()),
                        discovery_config=lambda: load_discovery_config(settings))


def build_runners(settings: Settings, db: Database, binder: Binder,
                  directory: Callable[[], Directory | None] | None = None,
                  grants: Callable[[], Sequence | None] | None = None,
                  publisher: Callable[[], object] | None = None,
                  registry: ModuleRegistry | None = None) -> dict[str, Runner]:
    """Runners by job kind: the registered ones plus both pipeline kinds wrapped with analytics. `directory` and
    `grants` supply 06B context per job (no grant source is wired yet: None). `publisher` returns the deployment's
    alert publisher for rule alerts (default: argus.alerts.LocalOnlyPublisher). `registry` (default: resolved from
    `settings`) decides whether the rule layers are wired."""
    capabilities = (registry or ModuleRegistry.resolve(settings=settings)).capabilities

    def config() -> AnalyticsConfig | None:
        return load_analytics_config(settings)

    inputs = change_inputs(directory, grants)

    def wrap(runner: Runner) -> Runner:
        return with_rule_layers(with_discovery(with_analysis(runner, config, db, inputs=inputs)), db, settings,
                                capabilities, publisher)

    def with_discovery(analysed: Runner) -> Runner:
        try:
            from argus.discovery.background import with_review  # optional module
        except ImportError:
            return analysed
        # 07C background review pass: runs only when the plan lists "discovery" and the approved discovery
        # configuration enables review; model unavailability leaves the pipeline outcome unchanged.
        return with_review(analysed, db, settings, config=lambda: load_discovery_config(settings),
                           directory=directory)

    return {**RUNNERS,
            SINGLE_SOURCE: wrap(single_source_runner(settings, binder)),
            PLANNED: wrap(planned_runner(settings, binder))}
