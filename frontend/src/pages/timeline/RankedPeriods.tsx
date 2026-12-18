// Ranked candidate windows in server order (10A). Components are shown separately; there is no combined score.
// Model review is bounded by the server (top K) and its unavailable state is shown with its code, never text.

import { useState } from "react";
import { analysis, type CandidateView, type CandidatesView, type EventRef, type ReviewView } from "../../api/analysis";
import { describeError } from "../../api/client";
import { Chip, ErrorText } from "../../components/ui";
import { fmt, utcDay } from "./model";

export function periodText(p: { start: string; end: string }): string {
  const a = utcDay(p.start), b = utcDay(new Date(Date.parse(p.end) - 1).toISOString());
  return a === b ? `${a} UTC` : `${a} to ${b} UTC`;
}

const REVIEW_TEXT: Record<ReviewView["state"], string> = {
  not_requested: "Not reviewed",
  outside_review_bound: "Outside review bound",
  unavailable: "Review unavailable",
  failed: "Review failed",
  complete: "Model review complete",
};

const BASIS_TEXT = { isolated_deviation: "isolated deviation", single_source: "single source", corroborated: "corroborated" };

export function refText(r: EventRef): string {
  return r.raw_locator ?? r.source_event_id ?? "no locator";
}

interface Props {
  jobId: string;
  view: CandidatesView;
  selected: string | null;
  onShow: (c: CandidateView) => void;
  onEvidence: (c: CandidateView) => void;
  onCitation: (c: CandidateView, refs: EventRef[], label: string) => void;
  onReviewed: (cid: string, r: ReviewView) => void;
}

export function RankedPeriods({ jobId, view, selected, onShow, onEvidence, onCitation, onReviewed }: Props) {
  if (view.candidates.length === 0)
    return (
      <p className="muted">
        No window met the site's discovery thresholds in this run. A review with no candidate periods is a valid result;
        the daily counts and coverage remain on the timeline.
      </p>
    );
  return (
    <ol className="ranked" aria-label="Ranked periods">
      {view.candidates.map((cv) => (
        <Period key={cv.candidate.candidate_id} jobId={jobId} cv={cv} topK={view.review?.top_k ?? null}
                selected={selected === cv.candidate.candidate_id} onShow={onShow} onEvidence={onEvidence}
                onCitation={onCitation} onReviewed={onReviewed} />
      ))}
    </ol>
  );
}

function Period({ jobId, cv, topK, selected, onShow, onEvidence, onCitation, onReviewed }: {
  jobId: string; cv: CandidateView; topK: number | null; selected: boolean;
} & Omit<Props, "jobId" | "view" | "selected">) {
  const c = cv.candidate;
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<ReturnType<typeof describeError> | null>(null);
  const r = cv.review;
  const canReview = r.state === "not_requested" || r.state === "failed";

  async function review() {
    setBusy(true);
    setFailure(null);
    try {
      onReviewed(c.candidate_id, await analysis.review(jobId, c.candidate_id));
    } catch (err) {
      setFailure(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  const mag = c.magnitude;
  return (
    <li className="ranked-item" data-selected={selected} aria-current={selected || undefined}>
      <div className="ranked-head">
        <strong>#{c.rank}</strong>
        <span className="tabular">{periodText(c.period)}</span>
        <Chip tone="off">{BASIS_TEXT[c.basis]}</Chip>
      </div>
      <dl className="components">
        <dt>Magnitude</dt>
        <dd>
          {mag.robust_z !== null ? <>largest |z| <span className="tabular">{fmt(mag.robust_z)}</span>{mag.z_signal && <> ({mag.z_signal.feature}{mag.z_signal.key ? `:${mag.z_signal.key}` : ""}, {mag.z_signal.day})</>}</> : <span className="unknown">no robust z</span>}
          {mag.abs_signal && mag.abs_signal.abs_change !== null && <>; unscored change {fmt(mag.abs_signal.abs_change)} ({mag.abs_signal.feature}, {mag.abs_signal.label.replace("_", " ")})</>}
        </dd>
        <dt>Persistence</dt>
        <dd>{c.persistence.deviating_days} deviating of {c.persistence.span_days} day{c.persistence.span_days === 1 ? "" : "s"}; longest run {c.persistence.longest_run_days} day{c.persistence.longest_run_days === 1 ? "" : "s"}</dd>
        <dt>Corroboration</dt>
        <dd>
          {c.corroboration.independent_sources} independent source lineage{c.corroboration.independent_sources === 1 ? "" : "s"};
          {" "}features {c.corroboration.features.join(", ") || "none"}; change points {c.corroboration.change_points}
        </dd>
        <dt>Coverage</dt>
        <dd>
          {c.coverage.state === "complete" ? "no gap days in the window" : (
            <>gap days: {c.coverage.gap_days.map((g) => `${g.day} ${g.source_id} (${g.reason ?? "reason unknown"})`).join("; ")}</>
          )}
        </dd>
      </dl>
      <div className="chip-row">
        <Chip tone={r.state === "complete" ? "ok" : r.state === "failed" ? "danger" : r.state === "unavailable" ? "warn" : "off"}>{REVIEW_TEXT[r.state]}</Chip>
        {r.reason && <code>{r.reason}</code>}
        {r.state === "outside_review_bound" && topK !== null && <span className="chip-note">model review covers ranks 1 to {topK}</span>}
        <Chip tone="off" title="Discovery has no publication path">Not publishable: {cv.publication_block.replace("_", " ")}</Chip>
      </div>
      <div className="form-actions ranked-actions">
        <button type="button" className="button" onClick={() => onShow(cv)}>Show on timeline</button>
        <button type="button" className="button" onClick={() => onEvidence(cv)}>Open evidence</button>
        {canReview && (
          <button type="button" className="button" disabled={busy} onClick={review}>
            {busy ? "Reviewing…" : "Review with model"}
          </button>
        )}
      </div>
      {busy && <p className="hint" role="status">Bounded model review running; claims are checked against the source before they are shown.</p>}
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
      {r.state === "complete" && r.draft && <ReviewResult cv={cv} onCitation={onCitation} />}
    </li>
  );
}

function ReviewResult({ cv, onCitation }: { cv: CandidateView; onCitation: Props["onCitation"] }) {
  const d = cv.review.draft!;
  return (
    <section className="review" aria-label={`Model review of window ${cv.candidate.rank}`}>
      <h4>Claims (checked against the source)</h4>
      {d.claims.length === 0 ? <p className="muted">The model made no claim that passed verification.</p> : (
        <ol className="claims">
          {d.claims.map((c, i) => (
            <li key={i}>
              <Chip tone="off">{c.claim.kind}</Chip> {c.claim.text}{" "}
              {c.count_check === "matched" && <Chip tone="ok">count matched</Chip>}
              {c.claim.event_refs.length > 0 ? (
                <button type="button" className="link-button" onClick={() => onCitation(cv, c.claim.event_refs, `Claim ${i + 1}`)}>
                  {c.claim.event_refs.length} citation{c.claim.event_refs.length === 1 ? "" : "s"}
                </button>
              ) : <span className="chip-note">no citation</span>}
            </li>
          ))}
        </ol>
      )}
      {d.unverified.length > 0 && (
        <>
          <h4>Rejected claims</h4>
          <ul className="plain-list">{d.unverified.map((u, i) => <li key={i}><code>{u.reason}</code> {u.claim.text}</li>)}</ul>
        </>
      )}
      <h4>Alternative explanations</h4>
      {d.alternative_explanations.length ? <ul className="plain-list">{d.alternative_explanations.map((a, i) => <li key={i}>{a}</li>)}</ul> : <p className="muted">None offered.</p>}
      <h4>Missing evidence</h4>
      {d.missing_evidence.length ? <ul className="plain-list">{d.missing_evidence.map((a, i) => <li key={i}>{a}</li>)}</ul> : <p className="muted">None listed.</p>}
      <h4>Uncertainty</h4>
      <p>{d.uncertainty}</p>
      <p className="hint">
        {d.model_provenance.provider} / {d.model_provenance.model}; {d.events_retrieved} events retrieved
        {d.scope_violations.length > 0 && <>; refused out-of-scope requests: {d.scope_violations.map((v) => v.code).join(", ")}</>}
      </p>
    </section>
  );
}
