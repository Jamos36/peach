"""09A links: shared keys with explanations and uncertainty, temporal-only never linked, replays and copies counted
once, lineage independence, window boundaries with clock skew, configured competing explanations, no causal wording.
Structural fixtures only: opaque tokens, a handful of inline rows."""

import re
from datetime import UTC, datetime, timedelta

import polars as pl
import pytest
from pydantic import ValidationError

from argus.contracts import EventRef, Interval
from argus.correlation import Anchor, ContextRule, CorrelationConfig, KeyRule, correlate
from argus.pipeline import EVENT_SCHEMA

T0 = datetime(2026, 3, 1, 12, tzinfo=UTC)
HASH = KeyRule(name="file_hash", label="file hash", column="resource", strength="shared_strong_key",
               pattern=r"hash-[0-9a-f]{8}", case_insensitive=True)
PATH = KeyRule(name="path", label="resource path", column="resource", strength="shared_resource",
               pattern=r"path-.+", case_insensitive=False)
SUBJECT = KeyRule(name="subject", label="resolved subject", column="resolved_subject",
                  strength="same_subject_sequence", case_insensitive=False)
WINDOW = Interval(start=T0 - timedelta(days=1), end=T0 + timedelta(days=1))
CAUSAL = re.compile(r"caus|because|trigger|resulted in", re.IGNORECASE)


def cfg(**kw) -> CorrelationConfig:  # test values (P-007), not production policy
    base = {"keys": (HASH, PATH), "max_link_seconds": 600, "max_uncertainty_seconds": 120,
            "clock_skew_seconds": {"src-1": 2, "src-2": 30, "src-3": 0}, "copy_tolerance_seconds": 1,
            "max_before_seconds": 86400, "max_after_seconds": 86400, "max_events": 100, "max_fan_out": 5,
            "max_depth": 3, "max_co_occurrences": 10, "source_timeout_seconds": 5}
    return CorrelationConfig(**{**base, **kw})


def ev(i: int, src: str, secs: float, resource: str | None, subject: str = "subj-a", action: str = "act-1",
       precision: str = "second", eid: str | None = None, **extra) -> dict:
    return {"source_id": src, "source_event_id": eid or f"eid-{i}", "ts_utc": T0 + timedelta(seconds=secs),
            "precision": precision, "subject_ref": subject, "action": action, "resource": resource,
            "mapping_version": "1", "raw_locator": f"loc-{i}", "resolved_subject": subject,
            "resolution_status": "resolved", **extra}


def frame(*rows: dict) -> pl.DataFrame:
    schema = {**EVENT_SCHEMA, "resolved_subject": pl.String(), "resolution_status": pl.String()}
    return pl.DataFrame([{k: r.get(k) for k in schema} for r in rows], schema=schema)


def anchor_on(*refs: tuple[str, str]) -> Anchor:
    return Anchor(kind="event", period=Interval(start=T0, end=T0 + timedelta(microseconds=1)),
                  refs=tuple(EventRef(source_id=s, source_event_id=e, raw_locator=f"loc-{e[4:]}") for s, e in refs))


def run(f: pl.DataFrame, anchor: Anchor | None = None, config: CorrelationConfig | None = None,
        derived_from=None, **kw):
    return correlate(f, anchor or anchor_on(("src-1", "eid-1")), WINDOW, config or cfg(), derived_from or {},
                     salt="run-1", **kw)


def links(result):
    return [lk for c in result.chains for lk in c.links]


def test_strong_key_link_explains_keys_timing_uncertainty_and_independence():
    r = run(frame(ev(1, "src-1", 0, "hash-0000abcd"), ev(2, "src-2", 252, "HASH-0000ABCD")))
    (lk,) = links(r)
    assert lk.strength == "shared_strong_key" and lk.keys[0].label == "file hash"
    assert lk.order == "preceded" and lk.window == "within" and lk.delta_seconds == 252
    assert lk.precision_seconds == 2 and lk.skew_seconds == 32 and lk.independent
    assert "0000abcd" not in lk.model_dump_json().lower()  # the key value is digested, never repeated
    assert lk.explanation == (
        "obs-1 (src-1) and obs-2 (src-2) share file hash. obs-2 was recorded 4m12s after obs-1 (±34s: ±2s "
        "timestamp precision, ±32s configured clock skew); within the 10m0s link window. Sources independent: yes "
        "(lineages src-1 / src-2). Shared keys and timing show association only, not that one event led to the other.")
    assert lk.competing == ()  # nothing invented without configured context
    assert r.counts.links == r.counts.links_followed == 1 and r.chains[0].anchored == ("obs-1",)


def test_resource_link_and_strongest_key_first():
    r = run(frame(ev(1, "src-1", 0, "path-a"), ev(2, "src-3", 30, "path-a")))
    (lk,) = links(r)
    assert lk.strength == "shared_resource" and "share resource path" in lk.explanation


def test_temporal_only_is_never_linked_and_only_reported_as_co_occurrence_when_requested():
    f = frame(ev(1, "src-1", 0, "path-a"), ev(2, "src-2", 5, "path-b"))
    r = run(f)
    assert r.counts.links == 0 and r.co_occurrences is None
    assert [c.observations[0].obs_id for c in r.chains] == ["obs-1"]  # the anchor alone: nothing joins it
    r = run(f, co_occurrence=True)
    assert r.counts.links == 0 and len(r.co_occurrences) == 1
    co = r.co_occurrences[0]
    assert (co.earlier, co.later, co.delta_seconds) == ("obs-1", "obs-2", 5) and "not linked" in co.note
    assert r.chains[0].links == ()


def test_same_subject_sequence_only_when_configured():
    f = frame(ev(1, "src-1", 0, None), ev(2, "src-3", 60, None))
    assert run(f).counts.links == 0
    (lk,) = links(run(f, config=cfg(keys=(HASH, SUBJECT))))
    assert lk.strength == "same_subject_sequence"


def test_replayed_duplicates_count_once():
    f = frame(ev(1, "src-1", 0, "hash-0000abcd"), ev(1, "src-1", 0, "hash-0000abcd"),  # replayed export line
              ev(1, "src-1", 0, "hash-0000abcd"), ev(2, "src-2", 60, "hash-0000abcd"))
    r = run(f)
    assert (r.counts.rows, r.counts.duplicates_removed, r.counts.observations) == (4, 2, 2)
    assert len(links(r)) == 1 and r.chains[0].independent_lineages == 2


def test_cross_source_copies_merge_and_same_lineage_is_not_independent():
    # src-2 re-ingests src-1 (derived_from): its copy merges into one observation with src-1's lineage
    f = frame(ev(1, "src-1", 0, "hash-0000abcd"), ev(2, "src-2", 0.5, "hash-0000abcd"),
              ev(3, "src-2", 90, "hash-0000abcd"))
    r = run(f, derived_from={"src-2": "src-1"})
    assert r.counts.copies_collapsed == 1 and r.counts.observations == 2
    first = r.chains[0].observations[0]
    assert set(first.source_ids) == {"src-1", "src-2"} and first.lineages == ("src-1",) and len(first.refs) == 2
    (lk,) = links(r)
    assert not lk.independent and "Sources independent: no" in lk.explanation
    assert r.chains[0].independent_lineages == 1


def test_window_boundary_allows_clock_skew_and_precision_only():
    f = frame(ev(1, "src-1", 0, "hash-0000abcd"), ev(2, "src-2", 620, "hash-0000abcd"))
    (lk,) = links(run(f))  # 20s over the window, uncertainty ±34s
    assert lk.window == "within_uncertainty" and "beyond the 10m0s link window by less than" in lk.explanation
    tight = cfg(clock_skew_seconds={"src-1": 0, "src-2": 0})
    assert run(f, config=tight).counts.links == 0  # ±2s cannot bridge 20s
    near = frame(ev(1, "src-1", 0, "hash-0000abcd"), ev(2, "src-2", 10, "hash-0000abcd"))
    (lk,) = links(run(near))
    assert lk.order == "indeterminate" and "order is uncertain" in lk.explanation


def test_unconfigured_skew_and_coarse_precision_are_not_linked_and_counted():
    f = frame(ev(1, "src-1", 0, "hash-0000abcd"), ev(2, "src-9", 5, "hash-0000abcd"))
    r = run(f)
    assert r.counts.links == 0 and r.counts.unlinked_skew_unset == 1 and r.unconfigured_sources == ("src-9",)
    f = frame(ev(1, "src-1", 0, "hash-0000abcd"), ev(2, "src-3", 5, "hash-0000abcd", precision="day"))
    r = run(f)
    assert r.counts.links == 0 and r.counts.unlinked_uncertain == 1


def test_competing_explanations_come_from_configuration_only():
    context = (ContextRule(kind="shared_infrastructure", note="note-1", key_rule="path", values=("path-a",)),
               ContextRule(kind="scheduled_task", note="note-2", actions=("act-9",)))
    f = frame(ev(1, "src-1", 0, "path-a", action="act-9"), ev(2, "src-3", 30, "path-a", action="act-9"))
    (lk,) = links(run(f, config=cfg(context=context)))
    assert [c.kind for c in lk.competing] == ["shared_infrastructure", "scheduled_task"]
    assert "Configured competing explanations: shared_infrastructure, scheduled_task." in lk.explanation
    f = frame(ev(1, "src-1", 0, "path-b"), ev(2, "src-3", 30, "path-b"))
    assert links(run(f, config=cfg(context=context)))[0].competing == ()


def test_rows_outside_the_window_are_ignored():
    f = frame(ev(1, "src-1", 0, "hash-0000abcd"), ev(2, "src-2", 2 * 86400, "hash-0000abcd"))
    r = run(f)
    assert r.counts.rows == 1 and r.counts.links == 0


def test_no_causal_wording_in_any_output():
    context = (ContextRule(kind="shared_infrastructure", note="note-1", key_rule="path", values=("path-a",)),)
    f = frame(ev(1, "src-1", 0, "hash-0000abcd"), ev(2, "src-2", 10, "hash-0000abcd"), ev(3, "src-3", 40, "path-a"),
              ev(4, "src-1", 50, "path-a"), ev(5, "src-2", 70, "path-z"))
    text = run(f, config=cfg(context=context), co_occurrence=True).model_dump_json()
    assert not CAUSAL.search(text), CAUSAL.search(text)
    assert "preceded" in text or "recorded" in text


def test_config_rejects_inconsistent_rules():
    with pytest.raises(ValidationError):
        KeyRule(name="dev", label="device", column="device_ref", strength="same_subject_sequence",
                case_insensitive=False)
    with pytest.raises(ValidationError):
        cfg(context=(ContextRule(kind="k", note="n", key_rule="missing"),))


def test_key_digests_are_keyed_not_salted_with_the_visible_run_id(tmp_path):
    """L4: a shared key's digest is an HMAC under a per-run secret derived from the deployment key, so it cannot be
    recomputed from the (visible) run id and a guessed value."""
    import hashlib

    from argus.correlation.links import run_key
    from argus.settings import Settings

    one, two = Settings(state_dir=tmp_path / "a"), Settings(state_dir=tmp_path / "b")
    key = run_key(one, "run-1")
    assert key == run_key(one, "run-1") and key != run_key(two, "run-1") and key != run_key(one, "run-2")
    assert "run-1" not in key
    r = correlate(frame(ev(1, "src-1", 0, "hash-0000abcd"), ev(2, "src-2", 252, "HASH-0000ABCD")),
                  anchor_on(("src-1", "eid-1")), WINDOW, cfg(), {}, salt=key)
    (lk,) = links(r)
    plain = hashlib.sha256(b"run-1|file_hash|hash-0000abcd").hexdigest()[:12]
    salted = hashlib.sha256(f"{key}|file_hash|hash-0000abcd".encode()).hexdigest()[:12]
    assert lk.keys[0].key_digest not in (plain, salted) and len(lk.keys[0].key_digest) >= 16
