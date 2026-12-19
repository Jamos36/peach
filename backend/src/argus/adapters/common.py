"""Code shared by source adapters: approved field mappings, record mapping, explicit aggregate buckets,
scope-bound cursors, coverage records and payload-free HTTP errors.

Nothing here logs, renders or executes record content. Errors carry codes, never URLs or response bodies.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pydantic import BaseModel, Field, model_validator

from argus.contracts import (
    AggregateBucket,
    AggregateRequest,
    Contract,
    CoverageRecord,
    CoverageState,
    Interval,
    NormalizedEvent,
    Precision,
    ProcessInfo,
    Provenance,
    SourceRequest,
    config_hash,
)
from argus.net import EgressDenied
from argus.settings import Settings

STAGE = "retrieval"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_PIDS = {"process.pid", "process.parent_pid"}

Values = dict[str, object]


class MappingNotApproved(PermissionError):
    """Import was attempted with a mapping that has no recorded approval."""


# NormalizedEvent fields a mapping may fill besides timestamp and subject_ref.
TARGETS = frozenset(
    {
        "source_event_id",
        "tenant",
        "device_ref",
        "action",
        "resource",
        "outcome",
        "process.name",
        "process.pid",
        "process.parent_name",
        "process.parent_pid",
        "process.command_line",
    }
)


class FieldMapping(Contract):
    """Versioned source-field -> NormalizedEvent mapping. Adapters refuse it until approved."""

    id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    approved: bool
    approved_by: str | None = None  # approver reference, not a name
    timestamp_field: str
    subject_field: str
    fields: dict[str, str] = Field(default_factory=dict)  # target (see TARGETS) -> source field
    # "iso8601", "epoch_millis", "epoch_seconds" or strptime patterns, tried in order
    timestamp_formats: tuple[str, ...] = Field(min_length=1)
    timezone: str | None = None  # IANA zone applied to naive timestamps
    timestamps_carry_offset: bool = False  # declare instead of timezone: naive values are then rejected
    precision: Precision
    required: tuple[str, ...] = ()  # source fields that must be non-empty (timestamp and subject always are)

    @model_validator(mode="after")
    def _check(self) -> "FieldMapping":
        if self.approved and not self.approved_by:
            raise ValueError("an approved mapping must reference its approver")
        if (self.timezone is None) == (not self.timestamps_carry_offset):
            raise ValueError("declare exactly one of timezone or timestamps_carry_offset")
        if self.timezone is not None:
            try:
                ZoneInfo(self.timezone)
            except (ZoneInfoNotFoundError, ValueError) as e:
                raise ValueError("unknown IANA timezone") from e
        if unknown := set(self.fields) - TARGETS:
            raise ValueError(f"unknown mapping targets: {sorted(unknown)}")
        return self

    @property
    def mapping_version(self) -> str:
        return f"{self.id}:{self.version}"

    @property
    def columns(self) -> set[str]:
        return {self.timestamp_field, self.subject_field, *self.fields.values(), *self.required}

    def source_fields(self, requested: Iterable[str]) -> list[str]:
        """Source fields needed for the requested targets (always timestamp, subject and required)."""
        keep = set(requested)
        wanted = {self.timestamp_field, self.subject_field, *self.required}
        wanted |= {src for target, src in self.fields.items() if target.split(".")[0] in keep}
        return sorted(wanted)


def require_approved(mapping: FieldMapping) -> None:
    if not (mapping.approved and mapping.approved_by):
        raise MappingNotApproved(f"mapping {mapping.mapping_version} is not approved")


class RecordMapper:
    """Maps one record's values to a NormalizedEvent, or returns a rejection reason code."""

    def __init__(self, mapping: FieldMapping, source_id: str, provenance: Provenance):
        require_approved(mapping)
        self.mapping, self.source_id, self.provenance = mapping, source_id, provenance
        self._zone = ZoneInfo(mapping.timezone) if mapping.timezone else None

    def map(self, values: Values, keep: set[str], locator: str | None) -> NormalizedEvent | str:
        """All present mapped values are validated whatever is requested, so accounting does not depend on
        the requested fields; only requested targets are kept."""
        m = self.mapping
        if any(values.get(c) in (None, "") for c in (m.timestamp_field, m.subject_field, *m.required)):
            return "missing_required"
        parsed = self.timestamp(values[m.timestamp_field])
        if isinstance(parsed, str):
            return parsed
        subject = values[m.subject_field]
        if isinstance(subject, dict | list):
            return "non_scalar_value"
        out: dict[str, object] = {}
        for target in sorted(m.fields):
            v = values.get(m.fields[target])
            if v is None or v == "":
                continue
            if isinstance(v, dict | list):
                return "non_scalar_value"
            if target in _PIDS:
                if isinstance(v, bool) or not (isinstance(v, int) or (isinstance(v, str) and v.isdigit())):
                    return "invalid_value"
                v = int(v)
            elif not isinstance(v, str):
                v = json.dumps(v)
            if target.split(".")[0] in keep:
                out[target] = v
        process = {k.removeprefix("process."): out.pop(k) for k in list(out) if k.startswith("process.")}
        ts, offset = parsed
        return NormalizedEvent(
            source_id=self.source_id,
            timestamp=ts,
            original_offset_minutes=offset,
            timestamp_precision=m.precision,
            subject_ref=subject if isinstance(subject, str) else json.dumps(subject),
            process=ProcessInfo(**process) if process else None,
            mapping_version=m.mapping_version,
            provenance=self.provenance,
            raw_locator=locator,
            **out,
        )

    def timestamp(self, value: object) -> tuple[datetime, int] | str:
        return parse_timestamp(value, self.mapping.timestamp_formats, self._zone)


def parse_timestamp(value: object, formats: Iterable[str], zone: ZoneInfo | None) -> tuple[datetime, int] | str:
    """(UTC datetime, original offset minutes) or a rejection reason. Naive values need `zone`; never assumed UTC."""
    dt = None
    for fmt in formats:
        if fmt in ("epoch_millis", "epoch_seconds"):
            dt = _epoch(value, 1000 if fmt == "epoch_millis" else 1)
        elif isinstance(value, str):
            try:
                dt = datetime.fromisoformat(value) if fmt == "iso8601" else datetime.strptime(value, fmt)
            except ValueError:
                dt = None
        if dt is not None:
            break
    else:
        return "invalid_timestamp"
    if dt.tzinfo is None:
        if zone is None:
            return "naive_timestamp"
        early, late = dt.replace(tzinfo=zone, fold=0), dt.replace(tzinfo=zone, fold=1)
        if early.utcoffset() != late.utcoffset():
            back = early.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
            return "ambiguous_local_time" if back == dt else "nonexistent_local_time"
        dt = early
    return dt.astimezone(UTC), dt.utcoffset() // timedelta(minutes=1)


def _epoch(value: object, per_second: int) -> datetime | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = int(value) if value.isdigit() else float(value)
        except ValueError:
            return None
    if not isinstance(value, int | float):
        return None
    try:
        whole, frac = divmod(value, per_second)
        return EPOCH + timedelta(seconds=whole, microseconds=round(frac * 1_000_000 / per_second))
    except (OverflowError, ValueError):
        return None


def flatten(doc: object, prefix: str = "") -> Values:
    """Nested JSON object -> dotted keys ("a": {"b": 1} -> "a.b"). Lists stay values (rejected if mapped)."""
    out: Values = {}
    if not isinstance(doc, dict):
        return out
    for k, v in doc.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(flatten(v, key + "."))
        else:
            out[key] = v
    return out


# --- aggregation -----------------------------------------------------------------------------------


def bucket_step(request: AggregateRequest) -> timedelta:
    if tuple(request.group_by) != ("subject_ref",):
        raise ValueError("aggregation is by subject_ref only")
    return timedelta(days=1) if request.bucket == "day" else timedelta(hours=1)


def floor_time(ts: datetime, step: timedelta) -> datetime:
    return EPOCH + (ts - EPOCH) // step * step


def explicit_buckets(
    request: AggregateRequest, counts: Counter[tuple[str, datetime]], complete: bool
) -> tuple[AggregateBucket, ...]:
    """Every subject x UTC bucket of the interval, clipped to it. Absent buckets are 0 only when the count is
    complete; otherwise every count is unknown (None)."""
    step = bucket_step(request)
    iv, out, t = request.interval, [], floor_time(request.interval.start, step)
    while t < iv.end:
        bucket_iv = Interval(start=max(t, iv.start), end=min(t + step, iv.end))
        for s in request.subject_refs:
            out.append(
                AggregateBucket(
                    key=(("subject_ref", s),), interval=bucket_iv, count=counts[(s, t)] if complete else None
                )
            )
        t += step
    return tuple(out)


# --- coverage and cursors --------------------------------------------------------------------------


def coverage(
    request: SourceRequest, state: CoverageState, reason: str | None = None, per_subject: Counter | None = None
) -> tuple[CoverageRecord, ...]:
    """One record per requested subject. processed_records is None (unknown) unless per_subject is given."""
    return tuple(
        CoverageRecord(
            source_id=request.source_id,
            subject_ref=s,
            interval=request.interval,
            stage=STAGE,
            state=state,
            reason=reason,
            processed_records=None if per_subject is None else per_subject[s],
        )
        for s in request.subject_refs
    )


def scope_key(request: SourceRequest) -> str:
    """Hash of everything that bounds a request's result set. A cursor only resumes the same scope."""
    scope = request.model_dump(mode="json", include={"run_id", "source_id", "subject_refs", "tenant", "fields",
                                                     "interval"})
    return config_hash(scope)[:32]


class CursorInvalid(ValueError):
    """A resume cursor is malformed, unsigned, tampered with or bound to another scope. Message: `cursor_invalid`."""

    code = "cursor_invalid"

    def __init__(self) -> None:
        super().__init__(self.code)


def cursor_key(settings: Settings) -> bytes:
    """Deployment HMAC key for cursors: <state_dir>/cursor.key, 32 random bytes created (0600) on first use."""
    path = Path(settings.state_dir) / "cursor.key"
    try:
        key = path.read_bytes()
    except FileNotFoundError:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = secrets.token_bytes(32)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:  # another process created it first
            return cursor_key(settings)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
    if len(key) < 32:
        raise OSError("cursor key is too short")
    return key


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


CURSOR_DOMAIN = b"argus.cursor.v1\0"  # domain separation: the deployment key also signs nothing else this way


def _mac(settings: Settings, payload: str) -> str:
    return _b64(hmac.new(cursor_key(settings), CURSOR_DOMAIN + payload.encode(), hashlib.sha256).digest())


def encode_cursor(settings: Settings, request: SourceRequest, state: dict) -> str:
    """`<payload>.<hmac>`: the state plus its request scope, signed so a client cannot edit offsets, ids or counts."""
    payload = _b64(json.dumps({"scope": scope_key(request), **state}, separators=(",", ":"), sort_keys=True).encode())
    return f"{payload}.{_mac(settings, payload)}"


def decode_cursor(settings: Settings, request: SourceRequest, cursor: str) -> dict:
    """The signed state of a cursor issued for this request scope, or CursorInvalid."""
    payload, _, mac = cursor.partition(".")
    if not hmac.compare_digest(mac.encode(), _mac(settings, payload).encode()):
        raise CursorInvalid
    try:
        state = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if not isinstance(state, dict) or state.pop("scope") != scope_key(request):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise CursorInvalid from None
    return state


# --- declared retention ----------------------------------------------------------------------------


Now = Callable[[], datetime]


def declared_retention_start(retention_days: int | None, now: Now) -> datetime | None:
    """Retention floor from a retention period declared in the approved definition (04D): `now - retention_days`,
    exact. Records younger than the declared period are retained by policy; older days may be partly or wholly
    expired and are reported `absent` (`before_retention`), never zero. None when nothing is declared (unknown:
    nothing is marked absent)."""
    return None if retention_days is None else now().astimezone(UTC) - timedelta(days=retention_days)


def utc_now() -> datetime:
    return datetime.now(UTC)


# --- HTTP ------------------------------------------------------------------------------------------


class SourceError(Exception):
    """Source call failed. `code` is safe to show and store; no URL, query or response body is kept.
    `error_type` is the source's own error class name when it reports one (e.g. Elasticsearch error.type)."""

    def __init__(self, code: str, status: int | None = None, error_type: str | None = None):
        super().__init__(code)
        self.code, self.status, self.error_type = code, status, error_type


def _error_type(response: httpx.Response) -> str | None:
    try:
        err = response.json().get("error")
    except (ValueError, AttributeError):
        return None
    t = err.get("type") if isinstance(err, dict) else None
    return t if isinstance(t, str) and t.replace("_", "").isalnum() else None


async def request_json(client: httpx.AsyncClient, method: str, url: str, **kwargs) -> dict:
    """One request; returns the JSON object body or raises SourceError with a payload-free code."""
    try:
        response = await client.request(method, url, **kwargs)
    except EgressDenied:
        raise SourceError("egress_denied") from None
    except httpx.TimeoutException:
        raise SourceError("timeout") from None
    except httpx.HTTPError:
        raise SourceError("transport_error") from None
    if response.status_code in (401, 403):
        raise SourceError("unauthorized", response.status_code)
    if response.status_code == 404:
        raise SourceError("not_found", 404, _error_type(response))
    if response.status_code >= 400:
        raise SourceError(f"http_{response.status_code}", response.status_code, _error_type(response))
    try:
        body = response.json()
    except ValueError:
        raise SourceError("invalid_response", response.status_code) from None
    if not isinstance(body, dict):
        raise SourceError("invalid_response", response.status_code)
    return body


# --- approved definitions (configuration references) ------------------------------------------------


_DEFINITION_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")


class DefinitionUnavailable(Exception):
    """The source's approved definition reference is missing, unreadable or invalid. `code` only."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def load_definition[M: BaseModel](options: dict, config_dir: Path, model: type[M]) -> M:
    """Parse `<config_dir>/sources/<options["definition"]>.json` as `model`. Raises DefinitionUnavailable with
    definition_unset, definition_invalid_name, definition_missing or definition_invalid (no content echoed)."""
    name = options.get("definition")
    if not isinstance(name, str) or not name:
        raise DefinitionUnavailable("definition_unset")
    if not _DEFINITION_NAME.match(name) or name in {".", ".."}:
        raise DefinitionUnavailable("definition_invalid_name")
    path = Path(config_dir) / "sources" / f"{name}.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        raise DefinitionUnavailable("definition_missing") from None
    try:
        return model.model_validate_json(raw)
    except ValueError:
        raise DefinitionUnavailable("definition_invalid") from None


# Source options read by core (binder, explorer) or the factory, not by adapter connection settings.
CORE_OPTIONS = frozenset({"definition", "subject_identity", "identity_namespace", "link_template"})


def connection_options(options: dict) -> dict:
    """Options without core keys, for adapters whose option models forbid unknown keys."""
    return {k: v for k, v in options.items() if k not in CORE_OPTIONS}
