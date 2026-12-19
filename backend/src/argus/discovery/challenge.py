"""Independent challenge and verification of kept findings (08C), and analyst correction.

    checks = verify(finding, run, run_sources, refs, windows)             # deterministic, no model
    draft = await scoped.challenge(inference, scope, claims, question, limits)   # separate session (optional)
    outcomes = merge(finding, checks, draft)
    finding, body = apply_challenge(stored, outcomes, draft, record_id, now)    # new version, or None

Deterministic verification (always runs, also when no model can):
- citations: every cited reference is re-read through the run's evidence lookup; a reference is `live` (found),
  `preserved` (a 17A authorized excerpt of the case holds it) or `unresolved` (expired, not found, refused or the
  source is unreachable). An observed claim with an unresolved citation, or with none, is unresolved.
- sources: a cited reference or stated count naming a source outside the run contradicts the claim.
- dates: a live cited event outside the run interval contradicts the claim; an ISO date written in the claim text
  outside the run interval contradicts it; a date inside the run that is neither in the finding period nor the day
  of a cited live event leaves the claim unresolved.
- counts: a stated count (ClaimCount) is recomputed from the run's committed windows (complete windows that tile
  the counted range exactly); a different number contradicts the claim, an unknown total is noted, not guessed.

Merge (worst wins): contradicted > unsupported > unresolved > supported; deterministic-only "passed" changes no
label (it is not a verification of meaning). Apply, in a new finding version:
- contradicted claims leave the active claim set and are kept in `removed_claims` with the reason;
- unsupported / unresolved claims stay, labeled `unresolved` with the reason (hypotheses the challenger merely
  found unsupported keep their label: they never claimed to be observed);
- supported claims are labeled `supported`; an analyst_accepted claim keeps the analyst's override (recorded);
- conflicting evidence whose citations re-resolved is attached to `contrary_evidence` with its references;
  alternative explanations as hypotheses.
Nothing here adds claims or findings: zero claims and zero findings are valid results (no minimum count).
"""

import re
import sqlite3
import uuid
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from typing import Literal

from argus.contracts import Claim, Contract, EventRef, Finding, Interval, UtcDatetime
from argus.db import ts
from argus.inference.scoped import (
    CHALLENGE_PROMPT_VERSION,
    ChallengeDraft,
    ClaimVerdict,
    ConflictingEvidence,
    WindowCount,
    _window_total,
)

from . import findings as store

RefState = Literal["live", "preserved", "unresolved"]
Final = Literal["supported", "contradicted", "unsupported", "unresolved", "passed"]
Action = Literal["removed", "labeled_unresolved", "labeled_supported", "unchanged", "override_kept"]
QUESTION_VERSION = "discovery.challenge/1"
PROMPT_VERSION = f"{CHALLENGE_PROMPT_VERSION}+{QUESTION_VERSION}"
_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_RANK = {"contradicted": 4, "unsupported": 3, "unresolved": 2, "supported": 1, "passed": 0}


class RefCheck(Contract):
    ref: EventRef
    state: RefState
    reason: str | None = None  # lookup status or reason code when not live
    timestamp: UtcDatetime | None = None  # live events only (not stored content: the record's time)


class ClaimCheck(Contract):
    claim: int
    outcome: Literal["passed", "contradicted", "unresolved"]
    reasons: tuple[str, ...] = ()  # failing checks (machine codes)
    notes: tuple[str, ...] = ()  # e.g. count_matched, count_unknown


class ClaimOutcome(Contract):
    claim: int  # index in the challenged version
    text: str
    deterministic: ClaimCheck
    model: ClaimVerdict | None = None
    final: Final
    reason: str | None = None  # machine code of the deciding check
    action: Action


class ModelChallenge(Contract):
    state: Literal["complete", "unavailable", "failed", "not_configured", "cancelled", "busy"]
    reason: str | None = None
    draft: ChallengeDraft | None = None


class WindowContext(Contract):
    """Committed run window of a deeper-context interval: measured events or unknown (never estimated)."""

    source_id: str
    interval: Interval
    events: int | None
    complete: bool


class Decision(Contract):
    claim: int
    target: Literal["active", "removed"]
    decision: Literal["accept", "remove", "unresolved", "correct"]
    text: str | None = None  # corrected claim text
    period: Interval | None = None  # corrected finding period


class ChallengeRecord(Contract):
    record_id: str
    finding_id: str
    kind: Literal["challenge", "deepen", "decision", "reject"]
    base_version: int
    result_version: int | None = None
    analyst: str
    at: UtcDatetime
    reason: str | None = None
    consequential: tuple[str, ...] = ()  # why the finding was consequential when challenged
    interval: Interval | None = None  # challenger's evidence interval (deepen: the extended one)
    requested: tuple[int, int] | None = None  # deepen: days before / after asked for
    clipped: bool = False  # deepen: the extension was cut at the run interval (never widened past it)
    context: tuple[WindowContext, ...] = ()
    refs: tuple[RefCheck, ...] = ()
    outcomes: tuple[ClaimOutcome, ...] = ()
    model: ModelChallenge | None = None
    decision: Decision | None = None


# Deterministic verification --------------------------------------------------------------------------------

def ref_key(ref: EventRef) -> str:
    return ref.model_dump_json()


def _check(i: int, c: Claim, period: Interval, run: Interval, sources: frozenset[str],
           refs: Mapping[str, RefCheck], windows: tuple[WindowCount, ...]) -> ClaimCheck:
    contra, unres, notes = [], [], []
    checks = [refs.get(ref_key(r)) for r in c.event_refs]
    if any(r.source_id not in sources for r in c.event_refs):
        contra.append("source_not_in_run")
    if c.kind != "hypothesis":
        if not c.event_refs:
            unres.append("no_citation")
        elif any(x is None or x.state == "unresolved" for x in checks):
            unres.append("citation_unresolved")
    live_days = {x.timestamp.date() for x in checks if x is not None and x.timestamp is not None}
    if any(x is not None and x.timestamp is not None and not run.contains(x.timestamp) for x in checks):
        contra.append("event_outside_run")
    for text in _DATE.findall(c.text):
        try:
            d = date.fromisoformat(text)
        except ValueError:
            continue
        if not run.start.date() <= d <= run.end.date():
            contra.append("date_outside_run")
        elif not period.start.date() <= d <= period.end.date() and d not in live_days:
            unres.append("date_not_in_evidence")
    if (n := c.count) is not None:
        if n.source_id not in sources:
            contra.append("source_not_in_run")
        elif not (run.start <= n.start < n.end <= run.end):
            contra.append("count_outside_run")
        elif n.subject is not None:
            notes.append("count_unknown")  # committed windows count all subjects of the source
        elif (known := _window_total(windows, n.source_id, n.start, n.end)) is None:
            notes.append("count_unknown")
        elif known != n.events:
            contra.append("count_mismatch")
        else:
            notes.append("count_matched")
    reasons = tuple(dict.fromkeys(contra + unres))
    outcome = "contradicted" if contra else "unresolved" if unres else "passed"
    return ClaimCheck(claim=i, outcome=outcome, reasons=reasons, notes=tuple(notes))


def verify(finding: Finding, run: Interval, run_sources: Iterable[str], refs: Mapping[str, RefCheck],
           windows: tuple[WindowCount, ...]) -> tuple[ClaimCheck, ...]:
    """Deterministic checks of every active claim (no model). `refs` maps ref_key -> lookup state."""
    sources = frozenset(run_sources)
    return tuple(_check(i, c, finding.period, run, sources, refs, windows) for i, c in enumerate(finding.claims))


# Merge and apply -------------------------------------------------------------------------------------------

def merge(finding: Finding, checks: tuple[ClaimCheck, ...], draft: ChallengeDraft | None) -> tuple[ClaimOutcome, ...]:
    verdicts = {v.claim: v for v in draft.verdicts} if draft else {}
    out = []
    for c, det in zip(finding.claims, checks, strict=True):
        v = verdicts.get(det.claim)
        options: list[tuple[str, str | None]] = [(det.outcome, det.reasons[0] if det.reasons else None)]
        if v is not None:
            options.append((v.verdict, v.reason or f"challenge_{v.verdict}"))
        final, reason = max(options, key=lambda o: _RANK[o[0]])
        if c.verification == "analyst_accepted":
            action = "override_kept"
        elif final == "contradicted":
            action = "removed"
        elif final in ("unsupported", "unresolved"):
            action = "unchanged" if c.kind == "hypothesis" and final == "unsupported" else "labeled_unresolved"
        elif final == "supported":
            action = "labeled_supported"
        else:
            action = "unchanged"
        out.append(ClaimOutcome(claim=det.claim, text=c.text, deterministic=det, model=v, final=final,
                                reason=reason if final != "supported" else None, action=action))
    return tuple(out)


def refs_of(claims: Iterable[Claim]) -> tuple[EventRef, ...]:
    return tuple(dict.fromkeys(r for c in claims for r in c.event_refs))


def _contrary(old: tuple[Claim, ...], conflicts: tuple[ConflictingEvidence, ...], alternatives: tuple[str, ...],
              record_id: str) -> tuple[Claim, ...]:
    out = list(old)
    seen = {(c.text, c.event_refs) for c in old}
    for x in conflicts:
        claim = Claim(text=x.text, kind="observed", event_refs=x.event_refs,
                      verification_reason=f"challenge_conflict:{record_id}")
        if (claim.text, claim.event_refs) not in seen:
            out.append(claim)
            seen.add((claim.text, claim.event_refs))
    for t in alternatives:
        if (t, ()) not in seen:
            out.append(Claim(text=t, kind="hypothesis", verification_reason=f"challenge_alternative:{record_id}"))
            seen.add((t, ()))
    return tuple(out)


def _new_version(stored: store.StoredFinding, claims: tuple[Claim, ...], removed: tuple[store.RemovedClaim, ...],
                 **update) -> tuple[Finding, tuple[store.RemovedClaim, ...]]:
    old = stored.finding
    finding = Finding.model_validate({**dict(old), **update, "version": stored.latest_version + 1,
                                      "claims": claims, "event_refs": refs_of(claims) or old.event_refs})
    return finding, stored.removed_claims + removed


def apply_challenge(stored: store.StoredFinding, outcomes: tuple[ClaimOutcome, ...], draft: ChallengeDraft | None,
                    record_id: str, now: datetime) -> tuple[Finding, tuple[store.RemovedClaim, ...]] | None:
    """The next finding version for a challenge, or None when nothing changes. Never adds active claims."""
    old = stored.finding
    claims, removed = [], []
    for c, o in zip(old.claims, outcomes, strict=True):
        if o.action == "removed":
            removed.append(store.RemovedClaim(claim=c, by="challenge", reason=o.reason or "contradicted",
                                              record_id=record_id, at=now))
        elif o.action == "labeled_unresolved":
            claims.append(c.model_copy(update={"verification": "unresolved", "verification_reason": o.reason}))
        elif o.action == "labeled_supported":
            claims.append(c.model_copy(update={"verification": "supported", "verification_reason": None}))
        else:
            claims.append(c)
    contrary = _contrary(old.contrary_evidence, draft.conflicting_evidence if draft else (),
                         draft.alternative_explanations if draft else (), record_id)
    if tuple(claims) == old.claims and not removed and contrary == old.contrary_evidence:
        return None
    return _new_version(stored, tuple(claims), tuple(removed), contrary_evidence=contrary)


class DecisionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def apply_decision(stored: store.StoredFinding, d: Decision, reason: str, record_id: str, now: datetime,
                   run: Interval) -> tuple[Finding, tuple[store.RemovedClaim, ...]]:
    """Analyst decision on one claim (active, or previously removed): accept (override, recorded with the reason),
    remove, label unresolved, or correct its text / the finding period (the corrected claim is unchecked again)."""
    old = stored.finding
    claims, removed_all = list(old.claims), list(stored.removed_claims)
    update: dict = {}
    if d.target == "removed":
        if d.claim >= len(removed_all):
            raise DecisionError("claim_not_found", "no such removed claim")
        if d.decision in ("remove", "correct"):
            raise DecisionError("invalid_decision", "a removed claim can be restored (accept or unresolved) only")
        claim = removed_all.pop(d.claim).claim
        claims.append(claim)
        index = len(claims) - 1
    else:
        if d.claim >= len(claims):
            raise DecisionError("claim_not_found", "no such claim")
        index = d.claim
    claim = claims[index]
    if d.decision == "accept":
        claims[index] = claim.model_copy(update={"verification": "analyst_accepted", "verification_reason": reason})
    elif d.decision == "unresolved":
        claims[index] = claim.model_copy(update={"verification": "unresolved", "verification_reason": reason})
    elif d.decision == "remove":
        claims.pop(index)
        removed_all.append(store.RemovedClaim(claim=claim, by="analyst", reason=reason, record_id=record_id, at=now))
    else:  # correct
        if d.text is None and d.period is None:
            raise DecisionError("correction_empty", "give corrected text and/or period")
        if d.period is not None:
            if not (run.start <= d.period.start < d.period.end <= run.end):
                raise DecisionError("period_out_of_run", "the corrected period must lie inside the run interval")
            update["period"] = d.period
        if d.text is not None:
            claims[index] = claim.model_copy(update={"text": d.text, "verification": "unchecked",
                                                     "verification_reason": "analyst_corrected"})
    finding = Finding.model_validate({**dict(old), **update, "version": stored.latest_version + 1,
                                      "claims": tuple(claims), "event_refs": refs_of(claims) or old.event_refs})
    return finding, tuple(removed_all)


# Questions and context -------------------------------------------------------------------------------------

def question(f: Finding, interval: Interval) -> str:
    """ARGUS-authored challenge question (dates only; claim texts follow as data in their own prompt part)."""
    return (f"Challenge the claims below about period [{f.period.start.isoformat()}, {f.period.end.isoformat()}) "
            f"for the subject under review. You may read events in [{interval.start.isoformat()}, "
            f"{interval.end.isoformat()}). Find contrary evidence, alternative explanations and claims the records "
            "do not support. Give one verdict per claim.")


def challenge_interval(period: Interval, run: Interval, before_days: int, after_days: int) -> tuple[Interval, bool]:
    """Period extended by the given days on each side, cut at the run interval (the scope is never widened).
    Returns the interval and whether it was cut."""
    want = Interval(start=period.start - timedelta(days=before_days), end=period.end + timedelta(days=after_days))
    got = Interval(start=max(want.start, run.start), end=min(want.end, run.end))
    return got, got != want


def context(windows: Iterable[WindowCount], interval: Interval) -> tuple[WindowContext, ...]:
    """Committed windows overlapping the interval, with their measured counts (None: unknown)."""
    return tuple(WindowContext(source_id=w.source_id, interval=w.interval, events=w.events, complete=w.complete)
                 for w in sorted(windows, key=lambda w: (w.source_id, w.interval.start))
                 if w.interval.start < interval.end and interval.start < w.interval.end)


# Storage ---------------------------------------------------------------------------------------------------

def new_record_id() -> str:
    return "chl-" + uuid.uuid4().hex[:20]


def save(conn: sqlite3.Connection, r: ChallengeRecord, user_id: str) -> None:
    seq = conn.execute("SELECT coalesce(max(seq), 0) + 1 FROM finding_challenges WHERE finding_id = ?",
                       (r.finding_id,)).fetchone()[0]
    conn.execute("INSERT INTO finding_challenges (id, finding_id, seq, kind, base_version, result_version, "
                 "record_json, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (r.record_id, r.finding_id, seq, r.kind, r.base_version, r.result_version, r.model_dump_json(),
                  user_id, ts(r.at)))


def records(conn: sqlite3.Connection, fid: str) -> list[ChallengeRecord]:
    return [ChallengeRecord.model_validate_json(raw) for (raw,) in conn.execute(
        "SELECT record_json FROM finding_challenges WHERE finding_id = ? ORDER BY seq", (fid,))]


def deepen_used(conn: sqlite3.Connection, fid: str) -> int:
    row = conn.execute("SELECT used FROM finding_deepen_slots WHERE finding_id = ?", (fid,)).fetchone()
    return row[0] if row else 0


def reserve_deepen(conn: sqlite3.Connection, fid: str, limit: int) -> bool:
    """Take one deeper-context slot of the finding in a single conditional increment; False when none remain. The
    caller commits before the model call so concurrent requests see the slot taken. A taken slot is spent whatever
    the call's outcome."""
    if limit <= 0:
        return False
    return conn.execute("INSERT INTO finding_deepen_slots (finding_id, used) VALUES (?, 1) ON CONFLICT (finding_id) "
                        "DO UPDATE SET used = used + 1 WHERE used < ?", (fid, limit)).rowcount == 1


def count(conn: sqlite3.Connection, fid: str, kind: str) -> int:
    return conn.execute("SELECT count(*) FROM finding_challenges WHERE finding_id = ? AND kind = ?",
                        (fid, kind)).fetchone()[0]
