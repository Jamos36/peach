"""Inference errors. Each carries a machine code and a fixed safe message: never prompts, model output, response
bodies, endpoint URLs or secret values. `str(error)` is safe to log and to return to an administrator."""


class InferenceError(Exception):
    code = "inference_error"
    message = "the inference request failed"
    # Whether an explicitly approved fallback route may be tried after this error on the primary route.
    fallback_eligible = False

    def __init__(self, code: str | None = None, message: str | None = None):
        self.code = code or self.code
        self.message = message or self.message
        super().__init__(f"{self.code}: {self.message}")


class DataClassNotAllowed(InferenceError):
    """The request contains data classes the route's provider is not approved for. Raised before any I/O."""

    code = "data_class_not_allowed"

    def __init__(self, provider_id: str, classes: frozenset[str]):
        self.provider_id, self.classes = provider_id, tuple(sorted(classes))
        super().__init__(message=f"provider {provider_id} is not approved for data classes: "
                                 f"{', '.join(self.classes)}")


class ModelRouteUnavailable(InferenceError):
    """No usable route for the task: not configured, ambiguous, or the primary failed and no fallback is approved."""

    code = "route_not_configured"
    message = "no model route is configured for this task"


class InvalidModelOutput(InferenceError):
    code = "invalid_model_output"
    message = "the model output did not validate after the allowed retries"


class InferenceLimitExceeded(InferenceError):
    code = "usage_limit_exceeded"
    message = "the request, token or tool-call limit was reached"


class EndpointRedirect(InferenceError):
    code = "endpoint_redirect"
    message = "the model endpoint answered with a redirect; redirects are not followed"


class EgressBlocked(InferenceError):
    code = "egress_denied"
    message = "the model endpoint is not permitted by the egress allowlist"


class TrustNotConfigured(InferenceError):
    code = "trust_not_configured"
    message = "https model endpoints need the internal CA bundle (ARGUS_CA_BUNDLE)"


class SecretMissing(InferenceError):
    code = "secret_missing"
    message = "the referenced secret file is not mounted"


class ModelCallFailed(InferenceError):
    """Transport or HTTP failure. `fallback_eligible` only for availability failures (connection, timeout, 429/5xx)."""

    code = "model_call_failed"
    message = "the model endpoint call failed"

    def __init__(self, code: str | None = None, message: str | None = None, *, fallback_eligible: bool = False):
        super().__init__(code, message)
        self.fallback_eligible = fallback_eligible


class InferenceBusy(InferenceError):
    code = "inference_busy"
    message = "the concurrent model session limit is reached; try again later"


class ScopeExpansionRefused(InferenceError):
    """The model kept asking for evidence outside the frozen scope. Every attempt was refused and recorded."""

    code = "scope_expansion_refused"
    message = "the model repeatedly requested evidence outside the approved scope; the session was stopped"
    violations: tuple = ()  # the recorded ScopeViolations (tool and code only), set by the session


class InferenceQueueFull(InferenceError):
    """Background call refused: the provider's bounded background queue is full."""

    code = "inference_queue_full"
    message = "the background inference queue for this model route is full; the call was not queued"


class InferenceLimitsUnset(InferenceError):
    """Background call refused: the provider has no site concurrency and queue limits (no default policy)."""

    code = "inference_limits_unset"
    message = "background inference needs the provider's max_concurrent and max_queued to be configured"


class InferenceBudgetExhausted(InferenceError):
    """The job's inference budget (tokens or model requests) is spent. Spent budget is durable across resumes."""

    code = "inference_budget_exhausted"
    message = "the job's inference budget is spent"


class InferenceCancelled(InferenceError):
    """The call was cancelled (job cancel, worker stop or an explicit interactive cancel) while queued or running."""

    code = "inference_cancelled"
    message = "the inference call was cancelled"
