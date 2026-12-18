"""08C unit checks: deterministic verification (no model), merge order, applying a challenge to a new version and
the absence of any minimum finding or claim count. Structural fixtures only (opaque tokens)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import argus.api.challenge_routes
import argus.discovery
from argus.contracts import Claim, ClaimCount, EventRef, Finding, Interval, ModelProvenance
from argus.discovery import challenge as ch
from argus.discovery import findings as store
from argus.discovery.candidates import ChallengeConfig, ConsequentialPolicy, DiscoveryConfig
from argus.inference.scoped import ChallengeDraft, ClaimVerdict, ConflictingEvidence, WindowCount
from argus.inference.service import Usage

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
RUN = Interval(start=T0, end=T0 + 10 * DAY)
R1 = EventRef(source_id="src-1", raw_locator="row:1")
R2 = EventRef(source_id="src-1", raw_locator="row:2")
R9 = EventRef(source_id="src-9", raw_locator="row:9")


def finding(*claims: Claim) -> Finding:
    return Finding(finding_id="fnd-1", version=1, run_id="run-1", period=Interval(start=T0 + 3 * DAY, end=T0 + 4 * DAY),
                   claims=claims, event_refs=(R1,), uncertainty="unc-1")


def live(ref: EventRef, day: int = 3) -> ch.RefCheck:
    return ch.RefCheck(ref=ref, state="live", timestamp=T0 + day * DAY + timedelta(hours=1))


def checks(f: Finding, refs=(), windows=()) -> tuple[ch.ClaimCheck, ...]:
    return ch.verify(f, RUN, ("src-1",), {ch.ref_key(r.ref): r for r in refs}, tuple(windows))


def stored(f: Finding) -> store.StoredFinding:
    return store.StoredFinding.model_construct(finding=f, latest_version=f.version, removed_claims=())


def draft(*verdicts: ClaimVerdict, conflicts=(), alternatives=()) -> ChallengeDraft:
    return ChallengeDraft(run_id="run-1", verdicts=verdicts, conflicting_evidence=conflicts, dropped_conflicts=0,
                          alternative_explanations=alternatives, uncertainty="unc-c", scope_violations=(),
                          events_retrieved=1, model_provenance=ModelProvenance(provider="prov-2", model="m-2",
                                                                               produced_at=T0), usage=Usage(requests=1, input_tokens=0, output_tokens=0, tool_calls=0,
                                                                               unmeasured_requests=0))


# Deterministic verification ---------------------------------------------------------------------------------

def test_live_and_preserved_citations_pass_unresolved_ones_do_not():
    f = finding(Claim(text="c-1", event_refs=(R1,)), Claim(text="c-2", event_refs=(R2,)),
                Claim(text="c-3", event_refs=(R1, R2)), Claim(text="c-4"), Claim(text="h-1", kind="hypothesis"))
    got = checks(f, (live(R1), ch.RefCheck(ref=R2, state="preserved")))
    assert [c.outcome for c in got] == ["passed", "passed", "passed", "unresolved", "passed"]
    assert got[3].reasons == ("no_citation",)
    got = checks(f, (live(R1), ch.RefCheck(ref=R2, state="unresolved", reason="run_data_expired")))
    assert [c.outcome for c in got] == ["passed", "unresolved", "unresolved", "unresolved", "passed"]
    assert got[1].reasons == ("citation_unresolved",)


def test_sources_and_dates_are_checked_against_the_run():
    f = finding(Claim(text="c-1", event_refs=(R9,)),
                Claim(text="c-2 on 2025-06-01", event_refs=(R1,)),
                Claim(text="c-3 on 2026-01-08", event_refs=(R1,)),
                Claim(text="c-4 on 2026-01-08", event_refs=(R1,)),
                Claim(text="c-5 on 2026-01-04", event_refs=(R1,)))
    got = checks(f, (live(R1), live(R9)))
    assert got[0].outcome == "contradicted" and got[0].reasons == ("source_not_in_run",)
    assert got[1].reasons == ("date_outside_run",)
    assert got[2].outcome == "unresolved" and got[2].reasons == ("date_not_in_evidence",)
    assert checks(f, (live(R1, day=7),))[3].outcome == "passed"  # the cited event is on that day
    assert got[4].outcome == "passed"  # inside the finding period
    late = checks(finding(Claim(text="c-1", event_refs=(R1,))), (live(R1, day=12),))[0]
    assert late.reasons == ("event_outside_run",)


def test_counts_are_recomputed_from_committed_windows():
    def count(n: int, start=3, end=4, subject=None) -> Claim:
        return Claim(text="c", event_refs=(R1,), count=ClaimCount(source_id="src-1", start=T0 + start * DAY,
                                                                  end=T0 + end * DAY, subject=subject, events=n))

    windows = [WindowCount("src-1", Interval(start=T0 + 3 * DAY, end=T0 + 4 * DAY), 5, True)]
    f = finding(count(5), count(4), count(4, 2, 4), count(4, subject="subj-a"), count(1, 3, 12))
    got = checks(f, (live(R1),), windows)
    assert [(c.outcome, c.reasons, c.notes) for c in got] == [
        ("passed", (), ("count_matched",)), ("contradicted", ("count_mismatch",), ()),
        ("passed", (), ("count_unknown",)), ("passed", (), ("count_unknown",)),
        ("contradicted", ("count_outside_run",), ())]
    incomplete = [WindowCount("src-1", windows[0].interval, 5, False)]
    assert checks(finding(count(4)), (live(R1),), incomplete)[0].notes == ("count_unknown",)  # never guessed


# Merge and apply --------------------------------------------------------------------------------------------

def test_worst_verdict_wins_and_passed_alone_changes_no_label():
    f = finding(Claim(text="c-1", event_refs=(R1,)), Claim(text="c-2", event_refs=(R1,)),
                Claim(text="c-3", event_refs=(R2,)), Claim(text="c-4", event_refs=(R1,)))
    det = checks(f, (live(R1),))  # R2 missing: c-3 unresolved
    d = draft(ClaimVerdict(claim=0, verdict="supported"), ClaimVerdict(claim=1, verdict="contradicted"),
              ClaimVerdict(claim=2, verdict="supported"))
    out = ch.merge(f, det, d)
    assert [(o.final, o.action) for o in out] == [
        ("supported", "labeled_supported"), ("contradicted", "removed"), ("unresolved", "labeled_unresolved"),
        ("passed", "unchanged")]
    assert next((o.final, o.action) for o in ch.merge(f, det, None)) == ("passed", "unchanged")


def test_apply_moves_contradicted_claims_out_and_attaches_conflicts():
    f = finding(Claim(text="c-1", event_refs=(R1,)), Claim(text="c-2", event_refs=(R2,),
                                                           verification="analyst_accepted"))
    d = draft(ClaimVerdict(claim=0, verdict="contradicted"), ClaimVerdict(claim=1, verdict="contradicted"),
              conflicts=(ConflictingEvidence(text="x-1", event_refs=(R2,)),), alternatives=("alt-1",))
    out = ch.merge(f, checks(f, (live(R1), live(R2))), d)
    assert [o.action for o in out] == ["removed", "override_kept"]
    new, removed = ch.apply_challenge(stored(f), out, d, "chl-1", T0)
    assert [c.text for c in new.claims] == ["c-2"] and new.claims[0].verification == "analyst_accepted"
    assert [r.claim.text for r in removed] == ["c-1"] and new.version == 2
    assert [(c.text, c.kind, c.event_refs) for c in new.contrary_evidence] == [
        ("x-1", "observed", (R2,)), ("alt-1", "hypothesis", ())]


def test_no_change_writes_no_version():
    f = finding(Claim(text="c-1", event_refs=(R1,)))
    assert ch.apply_challenge(stored(f), ch.merge(f, checks(f, (live(R1),)), None), None, "chl-1", T0) is None


# No minimum count -------------------------------------------------------------------------------------------

def test_zero_claims_and_zero_findings_are_valid_and_never_padded():
    f = finding(Claim(text="c-1", event_refs=(R1,)))
    d = draft(ClaimVerdict(claim=0, verdict="contradicted"))
    new, removed = ch.apply_challenge(stored(f), ch.merge(f, checks(f, (live(R1),)), d), d, "chl-1", T0)
    assert new.claims == () and len(removed) == 1 and new.event_refs == (R1,)  # references kept, nothing added
    empty = finding()
    assert ch.verify(empty, RUN, ("src-1",), {}, ()) == () and ch.merge(empty, (), d) == ()
    fields = set(DiscoveryConfig.model_fields) | set(ChallengeConfig.model_fields) | set(
        ConsequentialPolicy.model_fields)
    assert not [n for n in fields if n.startswith("min_") and ("finding" in n or "claim" in n)]
    roots = [Path(argus.discovery.__file__).parent, Path(argus.api.challenge_routes.__file__)]
    texts = [p.read_text() for r in roots for p in ([r] if r.is_file() else r.glob("*.py"))]
    assert not [t for t in texts if "min_findings" in t or "minimum_findings" in t]


def test_challenge_interval_never_leaves_the_run():
    period = Interval(start=T0 + 3 * DAY, end=T0 + 4 * DAY)
    assert ch.challenge_interval(period, RUN, 1, 2) == (Interval(start=T0 + 2 * DAY, end=T0 + 6 * DAY), False)
    assert ch.challenge_interval(period, RUN, 9, 9) == (RUN, True)
