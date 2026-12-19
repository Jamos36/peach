"""13B mapping core: rule suggestions with matched and contrary facts, model candidates post-validated against the
active snapshot and the evidence facts, abstention and policy guards, frameworks unavailable, analyst decisions.
Structural fixtures only: opaque tokens and public framework IDs."""

from datetime import UTC, datetime, timedelta

import pytest
from _frameworks_support import catalog, rule

from argus.aigov import AIEvidence, EvidenceProvenance, ModelRef
from argus.commands import CommandConfig, LaunchRecord, parse_launch
from argus.contracts import FrameworkMapping, Interval, NormalizedEvent
from argus.contracts.event import Provenance
from argus.frameworks import FrameworkCatalog
from argus.frameworks.mapping import (
    Decision,
    DecisionRejected,
    ModelCandidate,
    ModelOutput,
    aigov_facts,
    command_facts,
    decide,
    event_facts,
    evidence,
    explanation_facts,
    fact,
    guard,
    suggest,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
PERIOD = Interval(start=T0, end=datetime(2026, 1, 2, tzinfo=UTC))
URL = fact("command.ref", "url", "substantive", "record")
EXE = fact("command.executable", "tool-1", "descriptive", "record")
ENC = fact("command.flag", "encoded_command", "obfuscation", "record")
DEV = fact("aigov.explanation", "approved_local_development", "context", "aigov_explanation")
SIG = fact("signal", "events", "descriptive", "candidate")


@pytest.fixture
def cat(tmp_path):
    return catalog(tmp_path)


def ids(result):
    return [(s.framework, s.external_id, s.source) for s in result.suggestions]


def test_rule_suggestion_lists_matched_and_contrary_facts(cat):
    cat.put_local_mapping(rule("lm-1", "attack", "T1105", all_of=("command.ref=url",),
                               any_of=("command.executable=*",), contrary=("aigov.explanation=*",)))
    r = suggest(evidence([SIG, EXE, URL, DEV]), cat)
    assert r.state == "suggested" and ids(r) == [("attack", "T1105", "rule")]
    s = r.suggestions[0]
    assert s.matched_facts == ("command.ref=url", "command.executable=tool-1")
    assert s.contrary_facts == ("aigov.explanation=approved_local_development",)
    assert s.rule_id == "lm-1" and s.snapshot == cat.active("attack") and s.name == "name-T1105"
    assert r.local_mappings_version == 1


def test_unapproved_or_predicate_free_mappings_are_not_rules(cat):
    cat.put_local_mapping(rule("lm-1", "attack", "T1105", all_of=("command.ref=url",), approved_by=None))
    cat.put_local_mapping(rule("lm-2", "attack", "T1105"))
    r = suggest(evidence([URL]), cat)
    assert r.state == "abstained" and r.reasons == ("no_rule_matched",)


def test_rule_needing_a_missing_fact_does_not_fire(cat):
    cat.put_local_mapping(rule("lm-1", "attack", "T1105", all_of=("command.ref=url", "event.action=act-9")))
    assert suggest(evidence([URL]), cat).state == "abstained"


def test_model_candidates_are_validated_against_catalog_and_facts(cat):
    out = ModelOutput(abstain=False, candidates=[
        ModelCandidate(framework="attack", external_id="T1059", matched_facts=["command.ref=url"],
                       contrary_facts=["aigov.explanation=approved_local_development"], rationale="hyp-1"),
        ModelCandidate(framework="attack", external_id="T9999", matched_facts=["command.ref=url"]),  # invented
        ModelCandidate(framework="attack", external_id="T1086", matched_facts=["command.ref=url"]),  # revoked
        ModelCandidate(framework="attack", external_id="TA0002", matched_facts=["command.ref=url"]),  # tactic
        ModelCandidate(framework="attack", external_id="M1038", matched_facts=["command.ref=url"]),  # mitigation
        ModelCandidate(framework="atlas", external_id="AML.T0010", matched_facts=["event.action=act-9"]),  # fact
        ModelCandidate(framework="atlas", external_id="AML.T0011", matched_facts=[]),
    ])
    r = suggest(evidence([URL, DEV]), cat, model=out)
    assert ids(r) == [("attack", "T1059", "model")]
    assert r.suggestions[0].rationale == "hyp-1" and r.suggestions[0].contrary_facts == (DEV.fact_id,)
    assert [(x.external_id, x.reason) for x in r.rejected] == [
        ("T9999", "unknown_id"), ("T1086", "revoked"), ("TA0002", "unsupported_classification"),
        ("M1038", "unsupported_classification"), ("AML.T0010", "invented_fact"), ("AML.T0011", "no_matched_facts")]
    assert r.rejected[4].detail == ("event.action=act-9",)


def test_invented_contrary_fact_rejects_the_candidate(cat):
    out = ModelOutput(abstain=False, candidates=[ModelCandidate(
        framework="attack", external_id="T1059", matched_facts=["command.ref=url"], contrary_facts=["x=y"])])
    r = suggest(evidence([URL]), cat, model=out)
    assert r.state == "abstained" and r.rejected[0].reason == "invented_fact"
    assert set(r.reasons) == {"all_candidates_rejected", "no_rule_matched"}


def test_model_output_forbids_classifications_and_unknown_frameworks():
    with pytest.raises(ValueError):
        ModelOutput.model_validate({"abstain": False, "verdict": "malicious", "candidates": []})
    with pytest.raises(ValueError):
        ModelCandidate.model_validate({"framework": "attack", "external_id": "T1059", "severity": "high"})
    with pytest.raises(ValueError):
        ModelCandidate.model_validate({"framework": "other", "external_id": "X1"})


def test_abstention_is_a_valid_result(cat):
    r = suggest(evidence([URL]), cat, model=ModelOutput(abstain=True, abstain_reason="insufficient"))
    assert r.state == "abstained" and r.suggestions == () and r.rejected == ()
    assert r.reasons == ("no_rule_matched", "model_abstained")


def test_insufficient_evidence_abstains_by_default(cat):
    cat.put_local_mapping(rule("lm-1", "attack", "T1059", all_of=("signal=*",)))
    r = suggest(evidence([SIG, EXE]), cat)
    assert r.state == "abstained" and r.reasons == ("insufficient_evidence",)


def _ai(state, subject="subj-a"):
    return AIEvidence(state=state, subject_id=subject, identity_kind=None, resolution_status="resolved",
                      model=ModelRef(catalog_id="cat-1"), match_basis="name", match_strength="strong",
                      first_seen=T0, last_seen=T0, provenance=EvidenceProvenance())


def test_local_model_download_alone_gets_no_label(cat):
    facts = aigov_facts([_ai("transferred"), _ai("present"), _ai("authorized"), _ai("executed", "subj-b")],
                        "subj-a", PERIOD)
    assert {f.fact_id for f in facts} == {"aigov.state=transferred", "aigov.state=present", "aigov.state=authorized"}
    cat.put_local_mapping(rule("lm-1", "atlas", "AML.T0010", all_of=("aigov.state=transferred",)))
    model = ModelOutput(abstain=False, candidates=[ModelCandidate(
        framework="atlas", external_id="AML.T0010", matched_facts=["aigov.state=transferred"])])
    r = suggest(evidence([SIG, *facts]), cat, model=model)
    assert r.state == "abstained" and r.reasons == ("download_or_presence_only",) and r.suggestions == ()


def test_presence_cited_alone_is_rejected_even_beside_other_facts(cat):
    facts = aigov_facts([_ai("transferred")], "subj-a", PERIOD)
    cat.put_local_mapping(rule("lm-1", "atlas", "AML.T0010", all_of=("aigov.state=transferred",)))
    r = suggest(evidence([*facts, URL]), cat)
    assert r.state == "abstained" and r.rejected[0].reason == "download_or_presence_only"


def test_executed_model_is_substantive(cat):
    facts = aigov_facts([_ai("transferred"), _ai("executed")], "subj-a", PERIOD)
    cat.put_local_mapping(rule("lm-1", "atlas", "AML.T0011", all_of=("aigov.state=executed",)))
    assert ids(suggest(evidence(facts), cat)) == [("atlas", "AML.T0011", "rule")]


def test_aigov_evidence_outside_the_period_is_not_a_fact():
    late = _ai("executed").model_copy(update={"first_seen": PERIOD.end, "last_seen": PERIOD.end})
    assert aigov_facts([late], "subj-a", PERIOD) == []


def _parsed(cmd):
    cfg = CommandConfig(max_chars=4096, max_tokens=64, max_nesting=2, max_lineage_depth=4,
                        max_parent_age=timedelta(days=1), long_command_chars=1000,
                        min_base64_chars=40, min_obfuscation_hits=2)
    return parse_launch(LaunchRecord(record_id="rec-1", image="powershell.exe", command_line=cmd), cfg)


def test_encoding_flags_alone_abstain(cat):
    facts = command_facts(_parsed("powershell.exe -NoProfile -EncodedCommand " + "QQBB" * 20))
    assert {"command.family=powershell", "command.ref=encoded_command", "command.flag=encoded_command"} <= {
        f.fact_id for f in facts}
    cat.put_local_mapping(rule("lm-1", "attack", "T1059.001", all_of=("command.family=powershell",),
                               any_of=("command.flag=*",)))
    r = suggest(evidence(facts), cat)
    assert r.state == "abstained" and r.reasons == ("encoding_only",)


def test_encoding_cited_alone_is_rejected_when_other_facts_exist(cat):
    cat.put_local_mapping(rule("lm-1", "attack", "T1059.001", all_of=("command.flag=encoded_command",)))
    cat.put_local_mapping(rule("lm-2", "attack", "T1059.001", all_of=("command.flag=encoded_command",
                                                                       "command.ref=url")))
    r = suggest(evidence([ENC, URL]), cat)
    assert [x.reason for x in r.rejected] == ["encoding_only"]
    assert [s.rule_id for s in r.suggestions] == ["lm-2"]


def test_guard_codes():
    assert guard([]) == ("insufficient_evidence",)
    assert guard([ENC, fact("aigov.state", "present", "presence", "x")]) == ("download_or_presence_only",
                                                                             "encoding_only")
    assert guard([ENC, URL]) == ()
    assert explanation_facts(["other"])[0].category == "context"


def test_frameworks_not_imported_is_unavailable_not_empty(tmp_path):
    r = suggest(evidence([URL]), FrameworkCatalog(tmp_path / "none"))
    assert r.state == "unavailable" and r.reasons == ("frameworks_not_imported",)
    assert r.catalogs == {"attack": None, "atlas": None}


def test_one_framework_imported_rejects_the_other(tmp_path):
    cat = catalog(tmp_path, frameworks=("attack",))
    out = ModelOutput(abstain=False, candidates=[
        ModelCandidate(framework="atlas", external_id="AML.T0010", matched_facts=["command.ref=url"]),
        ModelCandidate(framework="attack", external_id="T1105", matched_facts=["command.ref=url"])])
    r = suggest(evidence([URL]), cat, model=out)
    assert ids(r) == [("attack", "T1105", "model")] and r.rejected[0].reason == "framework_unavailable"
    assert r.catalogs["atlas"] is None


def test_both_frameworks_or_neither(cat):
    cat.put_local_mapping(rule("lm-1", "attack", "T1105", all_of=("command.ref=url",)))
    cat.put_local_mapping(rule("lm-2", "atlas", "AML.T0011", all_of=("command.ref=url",)))
    assert ids(suggest(evidence([URL]), cat)) == [("attack", "T1105", "rule"), ("atlas", "AML.T0011", "rule")]
    neither = suggest(evidence([fact("event.action", "act-1", "substantive", "record")]), cat)
    assert neither.state == "abstained" and neither.suggestions == () and neither.reasons == ("no_rule_matched",)


def test_analyst_decisions_record_snapshot_and_replace_prior_decisions(cat):
    at = datetime(2026, 2, 1, tzinfo=UTC)
    ev = evidence([URL, DEV])
    first = decide(ev, cat, [Decision(framework="attack", external_id="T1105", decision="accepted", source="model",
                                      matched_facts=(URL.fact_id,), contrary_facts=(DEV.fact_id,))], (), "user-a", at)
    m = first[0]
    snap = cat.active("attack")
    assert (m.technique_id, m.catalog_version, m.catalog_sha256) == ("T1105", snap.version, snap.sha256)
    assert m.analyst_decision == "accepted" and m.decided_by == "user-a" and m.decided_at == at
    assert m.matched_facts == (URL.fact_id,) and m.contrary_facts == (DEV.fact_id,) and m.source == "model"
    second = decide(ev, cat, [
        Decision(framework="attack", external_id="T1105", decision="rejected", source="model", note="n-1"),
        Decision(framework="atlas", external_id="AML.T0011", decision="accepted", source="analyst",
                 edited_from="AML.T0010", matched_facts=(URL.fact_id,))], first, "user-b", at)
    assert [(x.framework, x.technique_id, x.analyst_decision, x.decided_by) for x in second] == [
        ("attack", "T1105", "rejected", "user-b"), ("atlas", "AML.T0011", "accepted", "user-b")]
    assert second[1].edited_from == "AML.T0010" and second[1].catalog_version == "4.9.0"


@pytest.mark.parametrize("d, reason", [
    ({"external_id": "T9999", "matched_facts": ("command.ref=url",)}, "unknown_id"),
    ({"external_id": "T1086", "matched_facts": ("command.ref=url",)}, "revoked"),
    ({"external_id": "TA0002", "matched_facts": ("command.ref=url",)}, "unsupported_classification"),
    ({"external_id": "T1105", "matched_facts": ("x=y",)}, "invented_fact"),
    ({"external_id": "T1105"}, "no_matched_facts"),
    ({"external_id": "T1105", "matched_facts": ("command.ref=url",), "source": "rule", "rule_id": "lm-9"}, "unknown_id"),
])
def test_decisions_are_validated(cat, d, reason):
    body = {"framework": "attack", "decision": "accepted", "source": "analyst", **d}
    with pytest.raises(DecisionRejected) as e:
        decide(evidence([URL]), cat, [Decision(**body)], (), "user-a", T0)
    assert e.value.rejected.reason == reason


def test_existing_mappings_without_13b_fields_still_load():
    m = FrameworkMapping(framework="attack", technique_id="T1105", catalog_version="17.1")
    assert m.matched_facts == () and m.source is None


def test_record_facts_are_categorical_only():
    """20C-D1: record values reach facts (and so the model and stored mappings) only as vocabulary tokens."""
    cred = "pass" + "word=pw-x9q7z"
    e = NormalizedEvent(source_id="src-1", source_event_id="eid-1", timestamp=T0, timestamp_precision="second",
                        subject_ref="subj-a", action=f"act-1 {cred}", outcome="out-1", mapping_version="1",
                        provenance=Provenance(adapter="adapter-1", adapter_version="0", retrieved_at=T0))
    ids = {f.fact_id for f in event_facts(e, None)}
    assert ids == {"source=src-1", "event.action=other", "event.outcome=out-1"}
    facts = command_facts(_parsed(f"powershell.exe -c echo tok-1 {cred}"))
    assert "command.executable=powershell" in {f.fact_id for f in facts}
    assert all("pw-x9q7z" not in f.fact_id and "tok-1" not in f.fact_id for f in facts)


def test_a_fact_folded_into_other_is_never_a_basis(cat):
    """D-019: `event.action=other` is context only, in the rule and the model path."""
    other = fact("event.action", "other", "substantive", "record")
    assert other.category == "context"
    cat.put_local_mapping(rule("lm-1", "attack", "T1059", any_of=("event.action=*",)))
    alone = suggest(evidence([other]), cat)
    assert alone.state == "abstained" and alone.reasons == ("insufficient_evidence",)
    out = ModelOutput(abstain=False, candidates=[
        ModelCandidate(framework="attack", external_id="T1059", matched_facts=["event.action=other"])])
    r = suggest(evidence([URL, other]), cat, model=out)
    assert ids(r) == []
    assert {(x.source, x.reason) for x in r.rejected} == {("rule", "insufficient_evidence"),
                                                           ("model", "insufficient_evidence")}


def test_command_facts_are_sent_as_command_text_and_carry_no_attached_values():
    """M6: shapes reduce `-pVALUE` to the flag and any command-derived fact declares the command_text class."""
    import asyncio
    from types import SimpleNamespace

    from argus.frameworks.mapping import ask_model

    secret = "Hun" + "ter2pw"
    def launch(cmd):
        return parse_launch(LaunchRecord(record_id="rec-1", command_line=cmd), CommandConfig(
            max_chars=4096, max_tokens=64, max_nesting=2, max_lineage_depth=4, max_parent_age=timedelta(days=1),
            long_command_chars=1000, min_base64_chars=40, min_obfuscation_hits=2))

    facts = command_facts(launch(f"7z.exe a -p{secret} out.7z")) + command_facts(launch("mysql -uroot db-1"))
    assert {"command.shape=7z <arg> -p <value> <arg>", "command.shape=mysql -u <value> <arg>"} <= \
        {f.fact_id for f in facts}
    assert all(secret not in f.fact_id and "root" not in f.fact_id for f in facts)
    seen = []

    class Fake:
        async def run_structured(self, task, out, parts, classes, limits, **kw):
            seen.append(set(classes))
            return SimpleNamespace(output=None, provenance=None)

    asyncio.run(ask_model(Fake(), evidence(facts), {}, None))
    asyncio.run(ask_model(Fake(), evidence([SIG, DEV]), {}, None))
    assert seen == [{"metadata", "event_fields", "command_text"}, {"metadata", "event_fields"}]
