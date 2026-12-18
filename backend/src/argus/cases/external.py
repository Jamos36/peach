"""Authenticated external alert integrations (05B).

Site configuration `<config_dir>/external_alerts.json` (no defaults; absent: every trigger is refused):

    {"integrations": {"<integration id>": {"token_secret": "<secret file name>", "case_id": "<case id>",
                                           "max_subjects": <int>}}}

A trigger presents `X-Argus-Integration` and `X-Argus-Token`; the token is compared in constant time with the
mounted secret file. Unknown integrations, unreadable secrets and wrong tokens get the same refusal. A trigger
only ever creates a draft selection in the integration's case for analyst and approver review; it never
launches a run (no site has approved automatic investigations from external alerts).
"""

import hmac
import re
import secrets

from pydantic import Field, PositiveInt

from argus.contracts import Contract
from argus.settings import Settings

CONFIG_FILE = "external_alerts.json"
_ID = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}$")
_DUMMY = secrets.token_hex(32)


class Integration(Contract):
    token_secret: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    max_subjects: PositiveInt


class ExternalAlertsConfig(Contract):
    integrations: dict[str, Integration]


def load_config(settings: Settings) -> ExternalAlertsConfig | None:
    try:
        raw = (settings.config_dir / CONFIG_FILE).read_text(encoding="utf-8")
        return ExternalAlertsConfig.model_validate_json(raw)
    except (OSError, ValueError):
        return None


def authenticate(settings: Settings, integration_id: str | None, token: str | None) -> Integration | None:
    """The integration when the token matches its secret, else None (always one constant-time comparison)."""
    config = load_config(settings)
    integration = None
    if config is not None and integration_id and _ID.match(integration_id):
        integration = config.integrations.get(integration_id)
    expected = _DUMMY
    if integration is not None:
        try:
            expected = settings.read_secret(integration.token_secret).get_secret_value()
        except (OSError, ValueError):
            integration = None
    ok = hmac.compare_digest((token or "").encode(), expected.encode())
    return integration if ok and integration is not None and expected else None
