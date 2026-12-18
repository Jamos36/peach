from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from argus.contracts import (
    CONTRACT_VERSIONS,
    AggregateResult,
    CoverageRecord,
    CoverageState,
    ErrorEnvelope,
    EventRef,
    Finding,
    Interval,
    NormalizedEvent,
    Page,
    PageCounts,
    Provenance,
    SourceAdapter,
    SourceRequest,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
IV = Interval(start=T0, end=T0 + timedelta(days=1))


def _event(**kw):
    data = {
        "source_id": "src-1",
        "timestamp": T0,
        "timestamp_precision": "second",
        "mapping_version": "map-1",
        "provenance": Provenance(adapter="adapter-1", adapter_version="0", retrieved_at=T0),
    }
    data.update(kw)
    return NormalizedEvent(**data)


def test_event_preserves_nulls_and_requires_utc():
    ev = _event()
    dumped = ev.model_dump()
    for field in ("tenant", "source_event_id", "subject_ref", "device_ref", "action", "resource",
                  "outcome", "process", "raw_locator", "original_offset_minutes"):
        assert field in dumped and dumped[field] is None
    assert ev.schema_version == CONTRACT_VERSIONS["normalized_event"]
    with pytest.raises(ValidationError):
        _event(timestamp=datetime(2026, 1, 1))


def test_unknown_counts_stay_none():
    counts = PageCounts(returned=0)
    assert counts.matched_total is None
    page = Page(events=(), counts=counts, coverage=(), truncated=False, resumable=False)
    assert page.counts.matched_total is None
    assert AggregateResult(buckets=(), coverage=(), truncated=False).buckets == ()


def test_coverage_separates_processed_and_model_inputs_and_sampled_needs_policy():
    rec = CoverageRecord(source_id="src-1", subject_ref="subj-a", interval=IV, stage="retrieval",
                         state=CoverageState.unknown)
    assert rec.processed_records is None and rec.model_input_records is None
    assert {s.value for s in CoverageState} == {
        "available", "absent", "unauthorized", "failed", "truncated", "sampled", "examined", "unknown"}
    with pytest.raises(ValidationError):
        CoverageRecord(source_id="src-1", subject_ref="subj-a", interval=IV, stage="features",
                       state=CoverageState.sampled)


def test_source_request_requires_stable_ordering():
    with pytest.raises(ValidationError):
        SourceRequest(run_id="run-1", source_id="src-1", subject_refs=("subj-a",), fields=(),
                      interval=IV, order_by=())


def test_finding_separates_severity_confidence_novelty_and_has_no_score():
    f = Finding(finding_id="fnd-1", version=1, run_id="run-1", period=IV, uncertainty="u",
                event_refs=(EventRef(source_id="src-1", source_event_id="e-1"),))
    assert {"severity", "evidence_confidence", "novelty"} <= set(Finding.model_fields)
    assert not any("score" in name for name in Finding.model_fields)
    assert f.severity is None and f.disposition.state == "pending"
    with pytest.raises(ValidationError):
        Finding.model_validate(f.model_dump() | {"risk_score": 1})


def test_error_envelope_shape():
    assert set(ErrorEnvelope.model_fields) == {"code", "message", "detail"}


def test_adapter_protocol_is_runtime_checkable():
    class Incomplete:
        def capabilities(self): ...

    assert not isinstance(Incomplete(), SourceAdapter)


def test_framework_mapping_records_catalog_snapshot_hash():
    from argus.contracts import FrameworkMapping

    m = FrameworkMapping(framework="attack", technique_id="T0000", catalog_version="v-1", catalog_sha256="0" * 64)
    assert m.catalog_sha256 == "0" * 64
    assert FrameworkMapping(framework="atlas", technique_id="T0000", catalog_version="v-1").catalog_sha256 is None
