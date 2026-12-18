"""Evidence refresh (10C): look a set of references up again and say, per reference, whether the record is
unchanged, changed, expired or gone since the analyst last saw it.

    POST /investigations/{job_id}/evidence/refresh   {refs, previous: [{ref, fingerprint}]} -> per-ref state

Each found record is reduced to a fingerprint: an HMAC-SHA256, under the deployment key and bound to the job, of
its canonical normalized fields (provenance excluded: retrieval time and snapshot change on every read). The
response carries references, lookup status, state codes and digests only; no record field value. The client
keeps the digests to compare later; the server stores nothing.

Gates are the evidence lookup's (argus.api.runs): case membership, frozen scope per source, source available.
An expired scope or expired run data marks every reference expired without any source call.
"""

import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field, model_validator

from argus.adapters.common import cursor_key
from argus.auth import Conn, Principal, require
from argus.contracts import Contract, ErrorEnvelope, EventRef, EvidenceStatus, NormalizedEvent, SourceRequest
from argus.db import audit
from argus.jobs.binding import RUN_FIELDS

from . import runs

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Evidence = Annotated[Principal, Depends(require("evidence.read"))]

MAX_REFS = 50
LOOKUP_CONCURRENCY = 4
_DOMAIN = b"argus.evidence.fingerprint.v1\x00"

State = Literal["recorded", "unchanged", "changed", "expired", "missing", "unauthorized", "unavailable"]


class _Ref(EventRef):
    source_id: str = Field(min_length=1, max_length=64)
    source_event_id: str | None = Field(default=None, max_length=500)
    raw_locator: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _pointer(self) -> "_Ref":
        if not self.source_event_id and not self.raw_locator:
            raise ValueError("give a raw locator or a source event id")
        return self


class PreviousFingerprint(Contract):
    ref: _Ref
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class RefreshRequest(Contract):
    refs: list[_Ref] = Field(min_length=1, max_length=MAX_REFS)
    previous: list[PreviousFingerprint] = Field(default=[], max_length=MAX_REFS)


class RefreshItem(Contract):
    ref: EventRef
    status: EvidenceStatus  # what the lookup returned now
    state: State  # compared with the previous fingerprint the client sent
    fingerprint: str | None  # None unless the record was found inside the frozen scope
    previous: str | None  # the fingerprint the client sent for this reference
    reason: str | None = None


class RefreshView(Contract):
    job_id: str
    checked_at: datetime
    items: tuple[RefreshItem, ...]


def _key(r: EventRef) -> tuple[str, str | None, str | None]:
    return r.source_id, r.source_event_id, r.raw_locator


def fingerprint(key: bytes, job_id: str, event: NormalizedEvent) -> str:
    """Keyed digest of the canonical normalized record. Without the key it cannot be tested against guesses."""
    canonical = json.dumps(event.model_dump(mode="json", exclude={"provenance"}), sort_keys=True,
                           separators=(",", ":"), ensure_ascii=True)
    return hmac.new(key, _DOMAIN + job_id.encode() + b"\x00" + canonical.encode(), hashlib.sha256).hexdigest()


def _compare(previous: str | None, current: str) -> State:
    if previous is None:
        return "recorded"
    return "unchanged" if hmac.compare_digest(previous, current) else "changed"


_STATE: dict[EvidenceStatus, State] = {
    EvidenceStatus.expired: "expired", EvidenceStatus.not_found: "missing",
    EvidenceStatus.unauthorized: "unauthorized", EvidenceStatus.unavailable: "unavailable",
}


@router.post("/investigations/{job_id}/evidence/refresh")
def refresh_evidence(job_id: str, body: RefreshRequest, request: Request, conn: Conn, who: Evidence) -> RefreshView:
    """Look each reference up again within the run's frozen scope and compare with the fingerprint seen before."""
    refs = list(dict.fromkeys(EventRef(**r.model_dump()) for r in body.refs))
    previous = {_key(p.ref): p.fingerprint for p in body.previous}
    gated = {src: runs._gate_job(conn, request, who, job_id, src, None, "evidence.lookup")
             for src in dict.fromkeys(r.source_id for r in refs)}
    now = datetime.now(UTC)
    expired = next((g.expired for g in gated.values() if g.expired), None)
    if expired:
        return RefreshView(job_id=job_id, checked_at=now, items=tuple(
            RefreshItem(ref=r, status=EvidenceStatus.expired, state="expired", fingerprint=None,
                        previous=previous.get(_key(r)), reason=expired) for r in refs))
    adapters = {src: runs._adapter(request, g.cfg, g.plan.subject_ids, g.plan.interval, g.plan.run_id)
                for src, g in gated.items()}
    audit(conn, who.user_id, "evidence.refresh", "job", job_id, f"granted {len(refs)} refs")
    conn.commit()  # no write lock is held while sources are read
    key = cursor_key(request.app.state.settings)

    async def one(r: EventRef, gate: asyncio.Semaphore) -> RefreshItem:
        g, (adapter, subject_refs) = gated[r.source_id], adapters[r.source_id]
        before = previous.get(_key(r))
        req = SourceRequest(run_id=g.plan.run_id, source_id=r.source_id, subject_refs=subject_refs,
                            fields=RUN_FIELDS, interval=g.plan.interval)
        async with gate:
            try:
                result = await runs._bounded(adapter.evidence_lookup(r, req))
            except Exception as e:  # noqa: BLE001 - one failing lookup does not fail the others
                code = (runs._source_failure(e).envelope.detail or {}).get("source_code")
                return RefreshItem(ref=r, status=EvidenceStatus.unavailable, state="unavailable", fingerprint=None,
                                   previous=before, reason=f"source_error:{code}")
        event = result.event
        if result.status != EvidenceStatus.found or event is None:
            status = result.status if result.status != EvidenceStatus.found else EvidenceStatus.not_found
            return RefreshItem(ref=r, status=status, state=_STATE[status], fingerprint=None, previous=before,
                               reason=result.reason)
        if not (event.subject_ref in subject_refs and g.plan.interval.contains(event.timestamp)):
            return RefreshItem(ref=r, status=EvidenceStatus.unauthorized, state="unauthorized", fingerprint=None,
                               previous=before, reason="outside_frozen_scope")
        fp = fingerprint(key, job_id, event)
        return RefreshItem(ref=r, status=EvidenceStatus.found, state=_compare(before, fp), fingerprint=fp,
                           previous=before)

    async def all_refs() -> list[RefreshItem]:
        gate = asyncio.Semaphore(LOOKUP_CONCURRENCY)
        return list(await asyncio.gather(*(one(r, gate) for r in refs)))

    return RefreshView(job_id=job_id, checked_at=now, items=tuple(asyncio.run(all_refs())))
