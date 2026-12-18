"""Model provider configuration (stored in `model_providers.config_json`, edited at /api/v1/settings/models).

Non-secret settings only: credentials are secret reference names read from the secrets mount at call time.

Routing rules (argus.inference.service):
- `assignments` maps a task to the model this provider serves as the task's primary route. A task assigned by
  more than one provider is ambiguous and has no route.
- `fallback_for` maps a task to the model this provider serves as the task's explicitly approved fallback. It is
  used only after an availability failure on the primary, and only if its own data classes allow the request.
- `allowed_data_classes` lists the data classes the site approved sending to this provider.

Scheduling (07C, argus.inference.scheduler); all optional, no default policy:
- `max_concurrent`: calls running at once on this provider (interactive and background together). Unset: not
  bounded for interactive calls; background calls are refused (`inference_limits_unset`).
- `max_queued`: background calls that may wait for this provider. Unset: background calls are refused. A full
  queue refuses with `inference_queue_full`. Interactive calls never count against it.
- `requests_per_minute` / `tokens_per_minute`: token-bucket rates. Site decision: unset means no rate limit, only
  the concurrency limit applies.
"""

import json
from typing import Annotated, Any, Literal

import httpx
from pydantic import Field, PositiveInt, field_validator, model_validator

from argus.contracts import Contract

SECRET_NAME_PATTERN = r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$"  # same rule as Settings.read_secret

# Tasks that callers route by (07B/08A/11/15/16). Assignments may name other tasks; these are always reported.
KNOWN_TASKS = ("discovery.context", "discovery.challenge", "discovery.embedding", "assistant.plan", "assistant.ask",
               "commands.summary", "detection.mapping", "rules.proposal")
# Data classes a request may declare. Providers list the ones the site approved for them. `rule_request`: the
# analyst's natural-language rule request (rules.proposal), never record content.
KNOWN_DATA_CLASSES = ("metadata", "event_fields", "command_text", "identity", "free_text_content", "rule_request")

Token = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")]
ModelName = Annotated[str, Field(min_length=1, max_length=200)]
_PLACEHOLDERS = frozenset({"{{prompt}}", "{{messages}}", "{{schema}}", "{{model}}"})
_TEMPLATE_MAX_BYTES = 16_384


def _placeholders(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value} & _PLACEHOLDERS
    if isinstance(value, dict):
        return set().union(*(_placeholders(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_placeholders(v) for v in value))
    return set()


class RestOptions(Contract):
    """Configurable REST provider: one POST per model request.

    `request_template` is a JSON object. A string value that is exactly one of `{{prompt}}` (all messages as text
    plus the output schema), `{{messages}}` (list of {role, content}), `{{schema}}` (the output JSON schema object)
    or `{{model}}` (the assigned model name) is replaced by that value; placeholders are never interpolated inside
    longer strings. `response_path` locates the output in the response JSON (keys and list indexes); the value
    must be a JSON object, or a string holding one, matching the schema.
    """

    path: str = Field(default="", max_length=512, pattern=r"^(/[A-Za-z0-9._~/-]*)?$")
    request_template: dict[str, Any]
    response_path: tuple[str | int, ...] = Field(min_length=1, max_length=16)
    auth_header: str = Field(default="Authorization", max_length=64, pattern=r"^[A-Za-z0-9-]+$")
    auth_scheme: str = Field(default="Bearer", max_length=32, pattern=r"^[A-Za-z0-9._-]*$")  # "" sends the raw value
    health_path: str | None = Field(default=None, max_length=512, pattern=r"^/[A-Za-z0-9._~/-]*$")  # GET for probes

    @field_validator("request_template")
    @classmethod
    def _template(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value)) > _TEMPLATE_MAX_BYTES:
            raise ValueError("request template is too large")
        if not _placeholders(value) & {"{{prompt}}", "{{messages}}"}:
            raise ValueError("request template needs a {{prompt}} or {{messages}} placeholder")
        return value


class ModelProvider(Contract):
    id: Token
    kind: Literal["openai_compatible", "rest"]
    base_url: str = Field(max_length=2048)
    secret_ref: str | None = Field(default=None, pattern=SECRET_NAME_PATTERN)
    assignments: dict[Token, ModelName] = Field(default_factory=dict)
    allowed_data_classes: tuple[Token, ...] = ()
    fallback_for: dict[Token, ModelName] = Field(default_factory=dict)
    rest: RestOptions | None = None  # required for kind "rest"
    # Connection tests also send one fixed, non-sensitive structured-output request to the first assigned model.
    probe_structured_output: bool = False
    max_concurrent: PositiveInt | None = None
    max_queued: PositiveInt | None = None
    requests_per_minute: PositiveInt | None = None
    tokens_per_minute: PositiveInt | None = None

    @field_validator("base_url")
    @classmethod
    def _plain_endpoint(cls, value: str) -> str:
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL:
            raise ValueError("invalid URL") from None
        if url.scheme not in {"https", "http"} or not url.host:
            raise ValueError("endpoint must be an http(s) URL with a host")
        if url.userinfo or url.query or url.fragment:
            raise ValueError("credentials, query and fragment are not allowed; use a secret reference")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> "ModelProvider":
        if (self.kind == "rest") != (self.rest is not None):
            raise ValueError("rest options are required for kind 'rest' and only allowed there")
        if both := self.assignments.keys() & self.fallback_for.keys():
            raise ValueError(f"a task cannot be both primary and fallback on one provider: {sorted(both)}")
        return self
