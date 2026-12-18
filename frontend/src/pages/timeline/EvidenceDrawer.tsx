// Evidence drawer (10A): events of a window read live from the source, or the events a claim cites, each with a
// source jump and an on-demand evidence lookup. Analyst-selected events and claims feed "Keep as finding".

import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from "react";
import { Link } from "react-router";
import {
  analysis, safeHttpUrl, type CandidateView, type DispositionState, type EventRef, type EvidenceStatus, type EvidenceView,
  type FindingView, type Level,
} from "../../api/analysis";
import { describeError, type EventRow, type Interval, type SourceLink } from "../../api/client";
import { useCan } from "../../auth";
import { Result, useLoad } from "../../components/Load";
import { Chip, ErrorText } from "../../components/ui";
import { isAvailable, useModules } from "../../modules";
import { RaiseAlert } from "../RaiseAlert";
import { DeepReviewToggle } from "../review/DeepReviewToggle";
import { periodText, refText } from "./RankedPeriods";

export type DrawerTarget =
  | { kind: "window"; days: string[]; candidate: CandidateView | null; label: string; subject?: string | null }
  | { kind: "citation"; refs: EventRef[]; candidate: CandidateView | null; label: string; lookupOnOpen?: boolean };

const refKey = (r: EventRef) => `${r.source_id}|${r.raw_locator ?? ""}|${r.source_event_id ?? ""}`;
const toRef = (l: SourceLink): EventRef => ({ source_id: l.source_id, source_event_id: l.source_event_id, raw_locator: l.raw_locator });

/** Deep link as provided: an anchor only for http(s), otherwise inert text. The browser never fetches it itself. */
export function SourceJump({ link }: { link: SourceLink | null }) {
  if (!link) return <span className="unknown">no link</span>;
  const href = safeHttpUrl(link.url);
  return (
    <span className="chip-row">
      {href ? <a href={href} target="_blank" rel="noopener noreferrer">Open in source</a>
        : link.url ? <span className="chip-note">link (not http): <code>{link.url}</code></span>
        : <span className="chip-note">no source link template</span>}
      <code title="Raw locator">{refText(link)}</code>
    </span>
  );
}

const STATUS_TEXT: Record<EvidenceStatus, string> = {
  found: "Found at the source",
  preserved: "Preserved excerpt",
  expired: "Expired",
  unauthorized: "Not authorized",
  not_found: "Not found at the source",
  unavailable: "Source unavailable",
};
const STATUS_TONE: Record<EvidenceStatus, "ok" | "warn" | "danger" | "off"> = {
  found: "ok", preserved: "ok", expired: "off", unauthorized: "danger", not_found: "warn", unavailable: "warn",
};

export function EvidenceStatusChip({ status, reason }: { status: EvidenceStatus; reason: string | null }) {
  return (
    <span className="chip-row" data-evidence-status={status}>
      <Chip tone={STATUS_TONE[status]}>{STATUS_TEXT[status]}</Chip>
      {reason && <code>{reason}</code>}
    </span>
  );
}

export function eventSummary(e: EventRow): string {
  return [e.timestamp.replace("T", " ").replace(/(\.\d+)?(\+00:00|Z)$/, ""), e.action, e.resource, e.outcome].filter(Boolean).join(" · ");
}

function Lookup({ jobId, refValue, auto = false }: { jobId: string; refValue: EventRef; auto?: boolean }) {
  const [state, setState] = useState<{ busy: boolean; view?: EvidenceView; failure?: ReturnType<typeof describeError> }>({ busy: auto });
  async function run() {
    setState({ busy: true });
    try {
      setState({ busy: false, view: await analysis.evidence(jobId, refValue) });
    } catch (err) {
      setState({ busy: false, failure: describeError(err) });
    }
  }
  useEffect(() => {
    if (auto) void run();
  }, []); // once, when the drawer opens for a citation
  if (state.view)
    return (
      <span className="chip-row">
        <EvidenceStatusChip status={state.view.status} reason={state.view.reason} />
        {state.view.event && <span className="chip-note">{eventSummary(state.view.event)}</span>}
      </span>
    );
  return (
    <span className="chip-row">
      <button type="button" className="link-button" disabled={state.busy} onClick={run}>{state.busy ? "Looking up…" : "Look up"}</button>
      {state.failure && <span className="error-text"><ErrorText error={state.failure} /></span>}
    </span>
  );
}

/** UTC days of a window target as one period (the server clips it to the run interval). */
export function daysPeriod(target: DrawerTarget): Interval | undefined {
  if (target.kind !== "window" || target.days.length === 0) return undefined;
  const sorted = [...target.days].sort();
  const end = new Date(`${sorted.at(-1)}T00:00:00Z`);
  end.setUTCDate(end.getUTCDate() + 1);
  return { start: `${sorted[0]}T00:00:00Z`, end: end.toISOString().replace(".000Z", "Z") };
}

export function EvidenceDrawer({ jobId, sources, target, onClose }: {
  jobId: string; sources: string[]; target: DrawerTarget; onClose: () => void;
}) {
  const headingId = useId();
  const headRef = useRef<HTMLHeadingElement>(null);
  const [chosen, setChosen] = useState<Map<string, EventRef>>(new Map());
  useEffect(() => headRef.current?.focus(), []); // on open only (the parent keys the drawer by target)
  const toggle = (r: EventRef) =>
    setChosen((m) => {
      const next = new Map(m);
      if (next.has(refKey(r))) next.delete(refKey(r));
      else next.set(refKey(r), r);
      return next;
    });
  const alertsOn = isAvailable(useModules(), "alerts");
  const canWrite = useCan("investigations.write");
  // 21B: a day without a ranked window can be kept as a finding from the events the analyst selects
  const selection = canWrite && target.kind === "window" && target.candidate === null && target.subject ? target.subject : null;
  const forFinding = (target.candidate !== null && canWrite) || selection !== null;
  const selectable = forFinding || alertsOn;

  return (
    <aside className="drawer" aria-labelledby={headingId} onKeyDown={(e) => e.key === "Escape" && onClose()}>
      <div className="drawer-head">
        <h2 id={headingId} ref={headRef} tabIndex={-1}>Evidence: {target.label}</h2>
        <button type="button" className="button" onClick={onClose}>Close</button>
      </div>
      <p className="hint">Read live from the source within the run's approved scope; events are not stored. Links open the record in its own system.</p>
      {target.kind === "window"
        ? <WindowEvents jobId={jobId} sources={sources} days={target.days} chosen={chosen} onToggle={selectable ? toggle : null}
                        forFinding={forFinding} />
        : (
          <ul className="evidence-list" aria-label="Cited events">
            {target.refs.map((r) => (
              <li key={refKey(r)}>
                <code>{r.source_id}</code> <code>{refText(r)}</code> <Lookup jobId={jobId} refValue={r} auto={target.lookupOnOpen} />
              </li>
            ))}
          </ul>
        )}
      {target.candidate && canWrite && <KeepFinding jobId={jobId} cv={target.candidate} chosen={[...chosen.values()]} />}
      {selection && target.kind === "window" && (
        <KeepFinding jobId={jobId} cv={null} chosen={[...chosen.values()]}
                     selection={{ subject: selection, period: daysPeriod(target)!, label: periodText(daysPeriod(target)!) }} />
      )}
      {target.candidate && <DeepReviewToggle jobId={jobId} cv={target.candidate} cited={target.kind === "citation" ? target.refs : []} />}
      <RaiseAlert basis={{ kind: "run", jobId, period: target.candidate?.candidate.period ?? daysPeriod(target) }}
                  refs={target.kind === "citation" ? target.refs : [...chosen.values()]} label={target.label} />
    </aside>
  );
}

function WindowEvents({ jobId, sources, days, chosen, onToggle, forFinding }: {
  jobId: string; sources: string[]; days: string[]; chosen: Map<string, EventRef>; onToggle: ((r: EventRef) => void) | null;
  forFinding: boolean;
}) {
  const [source, setSource] = useState(sources[0] ?? "");
  const [day, setDay] = useState(days[0] ?? "");
  const [cursors, setCursors] = useState<string[]>([]);
  const cursor = cursors.at(-1);
  const fetchPage = useCallback((s: AbortSignal) => analysis.events(jobId, { source, window: day, cursor, limit: 50 }, s),
                                [jobId, source, day, cursor]);
  const [load, retry] = useLoad(fetchPage);
  return (
    <>
      <div className="inline-form">
        {sources.length > 1 && (
          <label>Source{" "}
            <select value={source} onChange={(e) => { setSource(e.target.value); setCursors([]); }}>
              {sources.map((s) => <option key={s}>{s}</option>)}
            </select>
          </label>
        )}
        {days.length > 1 ? (
          <label>UTC day{" "}
            <select value={day} onChange={(e) => { setDay(e.target.value); setCursors([]); }}>
              {days.map((d) => <option key={d}>{d}</option>)}
            </select>
          </label>
        ) : <span className="chip-note">UTC day {day}</span>}
      </div>
      <Result load={load} retry={retry}>
        {(page) => page.state === "expired" ? (
          <p className="notice notice-muted" role="status" data-evidence-status="expired">
            {page.reason === "scope_expired" ? "The approved scope has expired; events can no longer be read for this run."
              : "This run's data has expired; events can no longer be read for it."} <code>{page.reason}</code>
          </p>
        ) : (
          <>
            {page.events.length === 0 ? <p className="muted">No events from {page.source_id} for the subject on this day.</p> : (
              <ul className="evidence-list" aria-label="Events">
                {page.events.map((e) => {
                  const r = toRef(e.link);
                  const k = refKey(r);
                  return (
                    <li key={k}>
                      {onToggle && (
                        <input type="checkbox" aria-label={`Use ${refText(r)} as ${forFinding ? "finding" : "alert"} evidence`} checked={chosen.has(k)}
                               onChange={() => onToggle(r)} />
                      )}
                      <span className="tabular">{eventSummary(e)}</span>
                      <SourceJump link={e.link} />
                      <Lookup jobId={jobId} refValue={r} />
                    </li>
                  );
                })}
              </ul>
            )}
            <div className="form-actions">
              {cursors.length > 0 && <button type="button" className="button" onClick={() => setCursors(cursors.slice(0, -1))}>Previous page</button>}
              {page.next_cursor && <button type="button" className="button" onClick={() => setCursors([...cursors, page.next_cursor!])}>Next page</button>}
              {page.truncated && <Chip tone="warn">Truncated by the source</Chip>}
              {page.withheld > 0 && <Chip tone="off">{page.withheld} outside the scope withheld</Chip>}
            </div>
          </>
        )}
      </Result>
    </>
  );
}

/** Random idempotency key; works without a secure context (plain-HTTP intranet: no crypto.randomUUID). */
function newKey(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
}

const DISPOSITIONS: DispositionState[] = ["pending", "confirmed", "rejected", "needs_context", "benign_explained"];
const LEVELS: Level[] = ["low", "medium", "high"];

/** Keep a finding for a ranked window (`cv`), or (21B) for a day or period without one (`selection`): then the
 *  analyst-selected events are its only basis and no statistic or review is attached. */
export function KeepFinding({ jobId, cv, chosen, selection }: {
  jobId: string; cv: CandidateView | null; chosen: EventRef[]; selection?: { subject: string; period: Interval; label: string };
}) {
  const [key] = useState(newKey); // one idempotency key per form instance
  const [reason, setReason] = useState("");
  const [claims, setClaims] = useState<number[]>([]);
  const [disposition, setDisposition] = useState<DispositionState>("pending");
  const [uncertainty, setUncertainty] = useState("");
  const [levels, setLevels] = useState<{ severity: string; evidence_confidence: string; novelty: string }>({ severity: "", evidence_confidence: "", novelty: "" });
  const [errors, setErrors] = useState<{ reason?: string; evidence?: string }>({});
  const [state, setState] = useState<{ busy: boolean; saved?: FindingView; failure?: ReturnType<typeof describeError> }>({ busy: false });
  const draft = cv && cv.review.state === "complete" ? cv.review.draft : null;
  const ids = useId();

  async function submit(e: FormEvent) {
    e.preventDefault();
    const errs: typeof errors = {};
    if (!reason.trim()) errs.reason = "Give the reason for keeping this finding.";
    if (claims.length === 0 && chosen.length === 0) errs.evidence = "Select at least one event above or one review claim with citations.";
    setErrors(errs);
    if (Object.keys(errs).length) return;
    setState({ busy: true });
    try {
      const common = {
        reason: reason.trim(), evidence: chosen, disposition,
        ...(uncertainty.trim() ? { uncertainty: uncertainty.trim() } : {}),
        ...Object.fromEntries(Object.entries(levels).filter(([, v]) => v)),
      };
      const saved = cv
        ? await analysis.keepFinding(jobId, { candidate_id: cv.candidate.candidate_id, claims, ...common }, key)
        : await analysis.keepSelectionFinding(jobId, { subject_ref: selection!.subject, period: selection!.period, ...common }, key);
      setState({ busy: false, saved });
    } catch (err) {
      setState({ busy: false, failure: describeError(err) });
    }
  }

  if (state.saved)
    return (
      <p className="notice" role="status">
        Finding kept (version {state.saved.finding.version}).{" "}
        <Link to={`/findings/${encodeURIComponent(state.saved.finding.finding_id)}`}>Open finding {state.saved.finding.finding_id}</Link>
      </p>
    );
  return (
    <form className="form keep-form" onSubmit={submit} noValidate aria-labelledby={`${ids}-h`}>
      <h3 id={`${ids}-h`}>
        Keep as finding: {cv ? <>window #{cv.candidate.rank}, {periodText(cv.candidate.period)}</> : <>{selection!.subject}, {selection!.label}</>}
      </h3>
      {!cv && (
        <p className="hint">
          No ranked window covers this day. The finding rests only on the events you select and your reason: no
          statistical ranking or model review is attached, and it can never publish.
        </p>
      )}
      <div className="field">
        <label htmlFor={`${ids}-reason`}>Reason (required)</label>
        <textarea id={`${ids}-reason`} rows={3} value={reason} onChange={(e) => setReason(e.target.value)} maxLength={2000}
                  aria-invalid={errors.reason ? true : undefined} aria-describedby={errors.reason ? `${ids}-reason-err` : undefined} />
        {errors.reason && <span id={`${ids}-reason-err`} className="field-error">{errors.reason}</span>}
      </div>
      {draft && draft.claims.length > 0 && (
        <fieldset className="field">
          <legend>Review claims to keep</legend>
          {draft.claims.map((c, i) => (
            <label key={i} className="check">
              <input type="checkbox" checked={claims.includes(i)}
                     onChange={() => setClaims(claims.includes(i) ? claims.filter((x) => x !== i) : [...claims, i])} />
              {c.claim.text} ({c.claim.event_refs.length} citation{c.claim.event_refs.length === 1 ? "" : "s"})
            </label>
          ))}
        </fieldset>
      )}
      <p className="hint">
        Selected events: {chosen.length === 0 ? "none" : chosen.map(refText).join(", ")}.
        {errors.evidence && <span className="field-error" role="alert"> {errors.evidence}</span>}
      </p>
      <div className="form-grid">
        <div className="field">
          <label htmlFor={`${ids}-disp`}>Disposition</label>
          <select id={`${ids}-disp`} value={disposition} onChange={(e) => setDisposition(e.target.value as DispositionState)}>
            {DISPOSITIONS.map((d) => <option key={d} value={d}>{d.replace("_", " ")}</option>)}
          </select>
        </div>
        {(["severity", "evidence_confidence", "novelty"] as const).map((k) => (
          <div className="field" key={k}>
            <label htmlFor={`${ids}-${k}`}>{k === "evidence_confidence" ? "Evidence confidence" : k[0]!.toUpperCase() + k.slice(1)} (optional)</label>
            <select id={`${ids}-${k}`} value={levels[k]} onChange={(e) => setLevels({ ...levels, [k]: e.target.value })}>
              <option value="">Not set</option>
              {LEVELS.map((l) => <option key={l} value={l}>{l}</option>)}
            </select>
          </div>
        ))}
        <div className="field field-wide">
          <label htmlFor={`${ids}-unc`}>Uncertainty (optional; otherwise the review's or the statistical-basis note)</label>
          <textarea id={`${ids}-unc`} rows={2} value={uncertainty} onChange={(e) => setUncertainty(e.target.value)} maxLength={2000} />
        </div>
      </div>
      <div className="form-actions">
        <button type="submit" className="button button-primary" disabled={state.busy}>{state.busy ? "Saving…" : "Keep as finding"}</button>
      </div>
      {state.failure && <p className="error-text" role="alert"><ErrorText error={state.failure} /></p>}
    </form>
  );
}
