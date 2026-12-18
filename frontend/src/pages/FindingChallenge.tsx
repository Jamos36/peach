// 08C: challenge and verification of a kept finding. Deterministic checks always run; the independent model
// challenge runs only when configured and reachable (otherwise the reason is stated). Analyst decisions, rejection
// and deeper-context requests each write a new finding version with the analyst's reason.

import { useCallback, useId, useState, type FormEvent } from "react";
import type { Claim, FindingView } from "../api/analysis";
import { challengeApi, type ChallengeRecord, type ChallengeResult, type Decision } from "../api/challenge";
import { describeError } from "../api/client";
import { Result, useLoad } from "../components/Load";
import { Chip, ErrorText } from "../components/ui";
import { formatUtc } from "./investigationForm";
import { periodText, refText } from "./timeline/RankedPeriods";

type Failure = ReturnType<typeof describeError>;
const VERDICT_TONE = { supported: "ok", passed: "off", unresolved: "warn", unsupported: "warn", contradicted: "danger" } as const;
const text = (s: string) => s.replaceAll("_", " ");

/** Verification label of one claim (unchecked claims show nothing: they were never verified). */
export function VerificationChip({ claim }: { claim: Claim }) {
  const v = claim.verification ?? "unchecked";
  if (v === "unchecked") return claim.verification_reason ? <span className="chip-note">{text(claim.verification_reason)}</span> : null;
  const tone = v === "supported" ? "ok" : v === "unresolved" ? "warn" : "off";
  return <Chip tone={tone} title={claim.verification_reason ?? undefined}>{v === "analyst_accepted" ? "accepted by analyst" : v}</Chip>;
}

export function FindingChallenge({ view, onChanged }: { view: FindingView; onChanged: () => void }) {
  const fid = view.finding.finding_id;
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => challengeApi.list(fid, s), [fid]));
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [last, setLast] = useState<ChallengeRecord | null>(null);
  const ids = useId();

  async function run(action: () => Promise<ChallengeResult>) {
    setBusy(true);
    setFailure(null);
    try {
      setLast((await action()).record);
      retry();
      onChanged();
    } catch (err) {
      setFailure(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  const base = view.latest_version;
  return (
    <section className="panel" aria-labelledby={`${ids}-h`}>
      <h3 id={`${ids}-h`}>Challenge and verification</h3>
      <Result load={load} retry={retry}>
        {(c) => {
          const shown = last ?? [...c.records].reverse().find((r) => r.kind === "challenge" || r.kind === "deepen") ?? null;
          return (
            <>
              {c.consequential.length > 0 && <p><Chip tone="warn">Challenge recommended</Chip> <span className="chip-note">{c.consequential.map(text).join(", ")}</span></p>}
              <p className="hint">
                Checks counts, dates, sources and citations against the run without a model.{" "}
                {c.model.available ? "An independent model session then looks for contrary evidence." : `Model challenge unavailable (${text(c.model.reason ?? "unknown")}); only the checks run.`}
              </p>
              <div className="form-actions">
                <button type="button" className="button" disabled={busy} onClick={() => run(() => challengeApi.challenge(fid, base))}>
                  {busy ? "Working…" : "Challenge"}
                </button>
              </div>
              {shown && <ChallengeOutcome record={shown} />}
              <ClaimDecisions view={view} busy={busy} run={run} />
              {c.deepen && <DeepenForm fid={fid} base={base} bound={c.deepen} busy={busy} run={run} />}
              <RejectForm fid={fid} base={base} busy={busy} run={run} />
            </>
          );
        }}
      </Result>
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
    </section>
  );
}

function ChallengeOutcome({ record }: { record: ChallengeRecord }) {
  const conflicts = record.model?.draft?.conflicting_evidence ?? [];
  return (
    <div aria-label="Challenge result">
      <p className="hint">
        {record.kind === "deepen" ? "Deeper context" : "Challenge"} by {record.analyst}, {formatUtc(record.at)}
        {record.interval && `, evidence ${periodText(record.interval)}`}{record.clipped && " (cut at the run interval)"}.{" "}
        Model: {text(record.model?.state ?? "not_configured")}{record.model?.reason && ` (${text(record.model.reason)})`}.{" "}
        {record.result_version ? `Wrote version ${record.result_version}.` : "Nothing changed."}
      </p>
      {record.outcomes.length === 0 ? <p className="muted">No active claims to check.</p> : (
        <table className="data-table compact">
          <thead><tr><th scope="col">Claim</th><th scope="col">Verdict</th><th scope="col">Checks</th><th scope="col">Applied</th></tr></thead>
          <tbody>
            {record.outcomes.map((o) => (
              <tr key={o.claim}>
                <td>{o.text}</td>
                <td><Chip tone={VERDICT_TONE[o.final]}>{o.final === "passed" ? "checks passed" : o.final}</Chip></td>
                <td>{[...o.deterministic.reasons, ...o.deterministic.notes, ...(o.model?.reason ? [o.model.reason] : [])].map(text).join(", ") || "none"}</td>
                <td>{text(o.action)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {(conflicts.length > 0 || record.context.length > 0) && (
        <div aria-label="Conflicting evidence">
          {conflicts.length > 0 && <h4>Conflicting evidence</h4>}
          <ul className="plain-list">
            {conflicts.map((x, i) => <li key={i}>{x.text} <span className="chip-note">cites {x.event_refs.map(refText).join(", ")}</span></li>)}
          </ul>
          {record.context.length > 0 && (
            <ul className="plain-list" aria-label="Committed windows of the wider context">
              {record.context.map((w, i) => <li key={i}><code>{w.source_id}</code> {periodText(w.interval)}: {w.events ?? "unknown"} events{w.complete ? "" : " (incomplete)"}</li>)}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

type Run = (action: () => Promise<ChallengeResult>) => Promise<void>;

function ClaimDecisions({ view, busy, run }: { view: FindingView; busy: boolean; run: Run }) {
  const removed = view.removed_claims ?? [];
  return (
    <>
      <h4>Analyst decisions</h4>
      {view.finding.claims.length === 0 && <p className="muted">No active claims. A finding without claims is a valid result.</p>}
      {view.finding.claims.map((c, i) => <DecisionForm key={`a${i}`} view={view} index={i} label={c.text} target="active" busy={busy} run={run} />)}
      {removed.length > 0 && (
        <>
          <h4>Removed claims</h4>
          {removed.map((r, i) => (
            <DecisionForm key={`r${i}`} view={view} index={i} label={`${r.claim.text} (removed by ${r.by}: ${text(r.reason)})`} target="removed" busy={busy} run={run} />
          ))}
        </>
      )}
    </>
  );
}

function DecisionForm({ view, index, label, target, busy, run }: { view: FindingView; index: number; label: string; target: "active" | "removed"; busy: boolean; run: Run }) {
  const options: Decision[] = target === "active" ? ["accept", "unresolved", "remove", "correct"] : ["accept", "unresolved"];
  const [decision, setDecision] = useState<Decision>("accept");
  const [reason, setReason] = useState("");
  const [corrected, setCorrected] = useState("");
  const [error, setError] = useState<string | null>(null);
  const ids = useId();

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!reason.trim()) return setError("Give the reason for this decision.");
    if (decision === "correct" && !corrected.trim()) return setError("Give the corrected claim text.");
    setError(null);
    void run(() => challengeApi.decide(view.finding.finding_id, index, {
      base_version: view.latest_version, decision, reason: reason.trim(), target,
      ...(decision === "correct" ? { text: corrected.trim() } : {}),
    }));
  }

  return (
    <form className="form inline-form" onSubmit={submit} noValidate aria-label={`Decision on claim: ${label}`}>
      <p>{label}</p>
      <label htmlFor={`${ids}-d`}>Decision</label>
      <select id={`${ids}-d`} value={decision} onChange={(e) => setDecision(e.target.value as Decision)}>
        {options.map((o) => <option key={o} value={o}>{target === "removed" && o === "accept" ? "restore and accept" : o}</option>)}
      </select>
      {decision === "correct" && (<><label htmlFor={`${ids}-t`}>Corrected text</label>
        <input id={`${ids}-t`} value={corrected} maxLength={1000} onChange={(e) => setCorrected(e.target.value)} /></>)}
      <label htmlFor={`${ids}-r`}>Reason (required)</label>
      <input id={`${ids}-r`} value={reason} maxLength={2000} onChange={(e) => setReason(e.target.value)} aria-invalid={error ? true : undefined} />
      <button type="submit" className="button" disabled={busy}>Apply</button>
      {error && <p className="field-error" role="alert">{error}</p>}
    </form>
  );
}

function DeepenForm({ fid, base, bound, busy, run }: { fid: string; base: number; bound: { max_days: number; remaining: number }; busy: boolean; run: Run }) {
  const [before, setBefore] = useState(Math.min(1, bound.max_days));
  const [after, setAfter] = useState(Math.min(1, bound.max_days));
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const ids = useId();
  const off = bound.remaining === 0 || bound.max_days === 0;

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!reason.trim()) return setError("Give the reason for asking for deeper context.");
    setError(null);
    void run(() => challengeApi.deepen(fid, { base_version: base, before, after, reason: reason.trim() }));
  }

  return (
    <form className="form inline-form" onSubmit={submit} noValidate aria-label="Request deeper context">
      <h4>Deeper context</h4>
      <p className="hint">Widens the evidence window by up to {bound.max_days} day(s) on each side, never past the run. {bound.remaining} request(s) left.</p>
      <label htmlFor={`${ids}-b`}>Days before</label>
      <input id={`${ids}-b`} className="input-days" type="number" min={0} max={bound.max_days} value={before} disabled={off} onChange={(e) => setBefore(Number(e.target.value))} />
      <label htmlFor={`${ids}-a`}>Days after</label>
      <input id={`${ids}-a`} className="input-days" type="number" min={0} max={bound.max_days} value={after} disabled={off} onChange={(e) => setAfter(Number(e.target.value))} />
      <label htmlFor={`${ids}-r`}>Reason (required)</label>
      <input id={`${ids}-r`} value={reason} maxLength={2000} disabled={off} onChange={(e) => setReason(e.target.value)} />
      <button type="submit" className="button" disabled={busy || off}>Request deeper context</button>
      {error && <p className="field-error" role="alert">{error}</p>}
    </form>
  );
}

function RejectForm({ fid, base, busy, run }: { fid: string; base: number; busy: boolean; run: Run }) {
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const ids = useId();

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!reason.trim()) return setError("Give the reason for rejecting this finding.");
    setError(null);
    void run(() => challengeApi.reject(fid, base, reason.trim()));
  }

  return (
    <form className="form inline-form" onSubmit={submit} noValidate aria-label="Reject finding">
      <h4>Reject finding</h4>
      <label htmlFor={`${ids}-r`}>Reason (required)</label>
      <input id={`${ids}-r`} value={reason} maxLength={2000} onChange={(e) => setReason(e.target.value)} />
      <button type="submit" className="button" disabled={busy}>Reject</button>
      {error && <p className="field-error" role="alert">{error}</p>}
    </form>
  );
}
