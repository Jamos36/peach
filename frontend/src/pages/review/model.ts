// Pure logic for 10C: evidence refresh memory, finding version diffs, summary snapshot comparison, budget stops and
// selection keyed by stable ids. No record content is kept here: fingerprints are server-side keyed digests.

import type { Claim, ClaimVerification, EventRef, FindingView, Summary } from "../../api/analysis";
import type { BudgetsView, RunControl } from "../../api/client";
import type { RefreshItem, RefreshState, UsageView } from "../../api/review";

export const refKey = (r: EventRef) => `${r.source_id}|${r.raw_locator ?? ""}|${r.source_event_id ?? ""}`;
export const refLabel = (r: EventRef) => r.raw_locator ?? r.source_event_id ?? "no locator";

/** Stable claim identity across versions and reloads: kind and text, never the array position. */
export const claimKey = (c: Pick<Claim, "kind" | "text">) => `${c.kind}|${c.text}`;

// Evidence refresh ------------------------------------------------------------------------------------------

/** Fingerprints last seen per job, for this page session only (memory; digests, never content). */
const SEEN = new Map<string, Map<string, string>>();

export function previousFor(job: string, refs: EventRef[]): { ref: EventRef; fingerprint: string }[] {
  const seen = SEEN.get(job);
  if (!seen) return [];
  return refs.flatMap((ref) => {
    const fingerprint = seen.get(refKey(ref));
    return fingerprint ? [{ ref, fingerprint }] : [];
  });
}

/** Remember the latest digest of found records. A record that is gone keeps its last digest, so a later
 * retrieval still compares against what the analyst actually saw. */
export function remember(job: string, items: RefreshItem[]): void {
  const seen = SEEN.get(job) ?? new Map<string, string>();
  for (const it of items) if (it.fingerprint) seen.set(refKey(it.ref), it.fingerprint);
  SEEN.set(job, seen);
}

export function forgetAll(): void {
  SEEN.clear();
}

export const REFRESH_TEXT: Record<RefreshState, string> = {
  recorded: "Retrieved (first look; nothing to compare yet)",
  unchanged: "Unchanged since last retrieval",
  changed: "Changed at the source since last retrieval",
  expired: "Expired",
  missing: "No longer found at the source",
  unauthorized: "Outside the approved scope",
  unavailable: "Source unavailable",
};

export const REFRESH_TONE: Record<RefreshState, "ok" | "warn" | "danger" | "off"> = {
  recorded: "off", unchanged: "ok", changed: "warn", expired: "off", missing: "warn", unauthorized: "danger",
  unavailable: "warn",
};

export function refreshCounts(items: RefreshItem[]): [RefreshState, number][] {
  const counts = new Map<RefreshState, number>();
  for (const it of items) counts.set(it.state, (counts.get(it.state) ?? 0) + 1);
  return (Object.keys(REFRESH_TEXT) as RefreshState[]).filter((s) => counts.has(s)).map((s) => [s, counts.get(s)!]);
}

// Finding version diff --------------------------------------------------------------------------------------

export interface FieldChange { label: string; from: string; to: string }
export interface LabelChange { claim: Claim; from: ClaimVerification; to: ClaimVerification }

export interface VersionDiff {
  from: number;
  to: number;
  claimsAdded: Claim[];
  claimsRemoved: Claim[];
  labels: LabelChange[];
  refsAdded: EventRef[];
  refsRemoved: EventRef[];
  fields: FieldChange[];
  removedRecorded: { claim: Claim; by: string; reason: string }[]; // removals recorded between the versions
}

const show = (v: string | null | undefined) => (v === null || v === undefined || v === "" ? "not set" : v);
const verification = (c: Claim): ClaimVerification => c.verification ?? "unchecked";

function refsOf(v: FindingView): Map<string, EventRef> {
  const all = new Map<string, EventRef>();
  for (const r of v.finding.event_refs) all.set(refKey(r), r);
  for (const c of v.finding.claims) for (const r of c.event_refs) all.set(refKey(r), r);
  return all;
}

export function diffVersions(a: FindingView, b: FindingView): VersionDiff {
  const fa = a.finding, fb = b.finding;
  const before = new Map(fa.claims.map((c) => [claimKey(c), c]));
  const after = new Map(fb.claims.map((c) => [claimKey(c), c]));
  const labels: LabelChange[] = [];
  for (const [k, c] of after) {
    const old = before.get(k);
    if (old && verification(old) !== verification(c)) labels.push({ claim: c, from: verification(old), to: verification(c) });
  }
  const ra = refsOf(a), rb = refsOf(b);
  const fields: FieldChange[] = [];
  const field = (label: string, x: string | null | undefined, y: string | null | undefined) => {
    if (show(x) !== show(y)) fields.push({ label, from: show(x), to: show(y) });
  };
  field("Disposition", fa.disposition.state, fb.disposition.state);
  field("Disposition reason", fa.disposition.reason, fb.disposition.reason);
  field("Period start", fa.period.start, fb.period.start);
  field("Period end", fa.period.end, fb.period.end);
  field("Uncertainty", fa.uncertainty, fb.uncertainty);
  field("Severity", fa.severity, fb.severity);
  field("Evidence confidence", fa.evidence_confidence, fb.evidence_confidence);
  field("Novelty", fa.novelty, fb.novelty);
  field("Missing evidence", fa.missing_evidence.join("; "), fb.missing_evidence.join("; "));
  const knownRemoved = new Set((a.removed_claims ?? []).map((r) => r.record_id + claimKey(r.claim)));
  return {
    from: fa.version, to: fb.version,
    claimsAdded: [...after].filter(([k]) => !before.has(k)).map(([, c]) => c),
    claimsRemoved: [...before].filter(([k]) => !after.has(k)).map(([, c]) => c),
    labels,
    refsAdded: [...rb].filter(([k]) => !ra.has(k)).map(([, r]) => r),
    refsRemoved: [...ra].filter(([k]) => !rb.has(k)).map(([, r]) => r),
    fields,
    removedRecorded: (b.removed_claims ?? []).filter((r) => !knownRemoved.has(r.record_id + claimKey(r.claim)))
      .map((r) => ({ claim: r.claim, by: r.by, reason: r.reason })),
  };
}

export function isEmptyDiff(d: VersionDiff): boolean {
  return !d.claimsAdded.length && !d.claimsRemoved.length && !d.labels.length && !d.refsAdded.length
    && !d.refsRemoved.length && !d.fields.length && !d.removedRecorded.length;
}

// Summary snapshots -----------------------------------------------------------------------------------------

export type WindowChange = "new" | "changed" | "unchanged";

/** Window identity within a summary: source and start. Compared on counts and coverage state only. */
const windowKey = (s: Summary, w: Summary["windows"][number]) => `${s.summary_id}|${w.source_id}|${w.start}`;

/** Label each window of `next` against the previous snapshot (null: first load, nothing labeled). */
export function compareSnapshots(prev: Summary[] | null, next: Summary[]): Map<string, WindowChange> {
  const out = new Map<string, WindowChange>();
  if (!prev) return out;
  const old = new Map<string, Summary["windows"][number]>();
  for (const s of prev) for (const w of s.windows) old.set(windowKey(s, w), w);
  for (const s of next) for (const w of s.windows) {
    const o = old.get(windowKey(s, w));
    out.set(windowKey(s, w), !o ? "new" : o.events !== w.events || o.state !== w.state || o.available !== w.available ? "changed" : "unchanged");
  }
  return out;
}
export { windowKey };

// Budget stops ----------------------------------------------------------------------------------------------

export type StopKind = "source_budget" | "inference_budget" | "server_limit";

export const STOP_CODES: Record<string, StopKind> = {
  budget_exhausted: "source_budget",
  inference_budget_exhausted: "inference_budget",
  scratch_quota_exceeded: "server_limit",
  memory_limit: "server_limit",
};

export function budgetStop(c: Pick<RunControl, "state" | "error_code"> | null): StopKind | null {
  if (!c || (c.state !== "partial" && c.state !== "paused") || !c.error_code) return null;
  return STOP_CODES[c.error_code] ?? null;
}

export interface SpendRow { label: string; spent: number | null; limit: number | null }

/** Measured spend beside its limit. Null spent: not measured for this run kind. Null limit: none set. */
export function spendRows(b: BudgetsView | null, u: UsageView | null): SpendRow[] {
  const rows: SpendRow[] = [];
  if (b) {
    rows.push({ label: "Rows read (run)", spent: b.rows_spent, limit: b.current.max_rows ?? null });
    for (const s of b.sources) {
      rows.push({ label: `Queries, ${s.source_id}`, spent: s.queries, limit: b.current.max_queries_per_source ?? null });
      rows.push({ label: `Transfer bytes, ${s.source_id}`, spent: s.transfer_bytes, limit: b.current.max_transfer_bytes_per_source ?? null });
    }
  }
  if (u) {
    rows.push({ label: "Model tokens", spent: u.totals.input_tokens + u.totals.output_tokens, limit: u.budget.tokens });
    rows.push({ label: "Model requests", spent: u.totals.requests, limit: u.budget.requests });
  }
  return rows;
}

// Selection -------------------------------------------------------------------------------------------------

/** Toggle an entry in a map keyed by a stable id; returns a new map (results may be replaced underneath). */
export function toggled<T>(m: ReadonlyMap<string, T>, key: string, value: T): Map<string, T> {
  const next = new Map(m);
  if (next.has(key)) next.delete(key);
  else next.set(key, value);
  return next;
}
