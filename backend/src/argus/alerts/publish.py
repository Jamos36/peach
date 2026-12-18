"""Alert publication boundary. No external publisher exists: the deployment uses `LocalOnlyPublisher`, which keeps
production alerts in the local queue and sends nothing anywhere. Manual production alerts (15A) and rule alerts of
activated revisions (15C, argus.alerts.rollout) reach it only through `publish`, which refuses anything but an
authorized production alert. A future external publisher plugs in here (app.state.alert_publisher)."""

from collections.abc import Callable
from typing import Protocol

from argus.settings import Settings


class AlertPublisher(Protocol):
    def publish(self, alert: object) -> None:
        """Deliver one production alert. Called only by `publish` after the production gate."""


class LocalOnlyPublisher:
    """Keeps alerts local: no notification, page, external case or network call."""

    def publish(self, alert: object) -> None:
        return None


class PublicationRefused(RuntimeError):
    pass


def publish(settings: Settings, publisher: AlertPublisher, alert,
            rule_check: Callable[[str, str], bool] | None = None) -> None:
    """Second gate in front of every publisher: test-mode alerts and a disabled deployment never get through.
    A rule-originated alert (rule_ref set) also needs `rule_check(rule_ref, mode)` to pass; that check is
    argus.rules.guard.rule_check (may_publish_rule), and without it rule alerts are always refused."""
    if alert.mode != "production" or not settings.alerts_production_enabled:
        raise PublicationRefused("only authorized production alerts are published")
    rule_ref = getattr(alert, "rule_ref", None)
    if rule_ref is not None and (rule_check is None or not rule_check(rule_ref, alert.mode)):
        raise PublicationRefused("a rule alert needs an approved rollout of its exact revision")
    publisher.publish(alert)
