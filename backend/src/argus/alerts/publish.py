"""Alert publication boundary. No external publisher exists: the deployment uses `LocalOnlyPublisher`, which keeps
production alerts in the local queue and sends nothing anywhere. A future publisher (15C) plugs in here and is
reached only through `publish`, which refuses anything but an authorized production alert."""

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


def publish(settings: Settings, publisher: AlertPublisher, alert) -> None:
    """Second gate in front of every publisher: test-mode alerts and a disabled deployment never get through."""
    if alert.mode != "production" or not settings.alerts_production_enabled:
        raise PublicationRefused("only authorized production alerts are published")
    publisher.publish(alert)
