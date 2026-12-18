from typing import Any, Literal

from .common import Contract


class ErrorEnvelope(Contract):
    """Every API error. Never carries request or record payload content."""

    code: str
    message: str
    detail: dict[str, Any] | None = None


class VersionInfo(Contract):
    api_version: Literal["v1"] = "v1"
    app_version: str
    contracts: dict[str, int]


class Health(Contract):
    status: Literal["ok"] = "ok"
