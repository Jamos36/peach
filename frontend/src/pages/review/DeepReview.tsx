// Contextual deep review (10C) of one window or finding: stored summaries with change-point drill, rare sequences,
// correlation chains around a chosen event, model review results, analyst notes and an evidence refresh. Each
// section loads on its own and results arrive progressively; the analyst's selection (events, claims) and a note in
// progress are held here, keyed by stable ids, so a section that reloads or arrives late never resets them.
// Observed facts, model hypotheses and analyst notes stay in separate, labeled sections.

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { analysis, type CandidateView, type Claim, type EventRef, type Summary } from "../../api/analysis";
import { ApiError, describeError, type Interval } from "../../api/client";
import { challengeApi } from "../../api/challenge";
import { review, type DrillView } from "../../api/review";
import { Result, useLoad, type Load } from "../../components/Load";
import { Chip, ErrorText } from "../../components/ui";
import { formatUtc } from "../investigationForm";
import { EvidenceRefresh } from "./EvidenceRefresh";
import { claimKey, compareSnapshots, refKey, refLabel, toggled, windowKey, type WindowChange } from "./model";

const POLL_MS = 10_000;
const CORRELATION_SECONDS = 900;
const NUM = new Intl.NumberFormat(undefined);
const count = (v: number | null) => (v === null ? <span className="unknown">unknown</span> : <span className="tabular">{NUM.format(v)}</span>);

export interface DeepReviewProps {
  jobId: string;
  subject: string;
  period: Interval;
  cited?: EventRef[];
  claims?: Claim[];
  candidate?: CandidateView | null;
  findingId?: string;
  /** Poll the sections while the run still commits windows (partial results arrive). */
  active?: boolean;
}

interface Selection {
  events: ReadonlyMap<string, EventRef>;
  claims: ReadonlyMap<string, Claim>;
  toggleEvent: (r: EventRef) => void;
  toggleClaim: (c: Claim) => void;
}

/** Load in the background: the previous value stays on screen while a reload is in flight. */
function useSection<T>(fn: (signal: AbortSignal) => Promise<T>, token: number): [Load<T>, () => void] {
  const keyed = useCallback((s: AbortSignal) => fn(s), [fn, token]); // token: reload on demand
  return useLoad(keyed);
}

function Section({ title, layer, children, actions }: { title: string; layer: "observed" | "hypothesis" | "note"; children: ReactNode; actions?: ReactNode }) {
  const id = `dr-${title.toLowerCase().replace(/[^a-z]+/g, "-")}`;
  return (
    <section className={`ex-panel ex-layer-${layer}`} aria-labelledby={id} data-layer={layer}>
      <div className="page-header"><h3 id={id}>{title}</h3>{actions}</div>
      {children}
    </section>
  );
}

function EventPick({ r, sel, label }: { r: EventRef; sel: Selection; label?: string }) {
  const k = refKey(r);
  return (
    <label className="check">
      <input type="checkbox" checked={sel.events.has(k)} onChange={() => sel.toggleEvent(r)} />
      <code>{r.source_id}</code> <code>{refLabel(r)}</code>{label && <span className="chip-note">{label}</span>}
    </label>
  );
}

export function DeepReview({ jobId, subject, period, cited = [], claims = [], candidate = null, findingId, active = false }: DeepReviewProps) {
  const [events, setEvents] = useState<ReadonlyMap<string, EventRef>>(new Map());
  const [chosenClaims, setChosenClaims] = useState<ReadonlyMap<string, Claim>>(new Map());
  const [note, setNote] = useState("");
  const [token, setToken] = useState(0);
  const sel: Selection = {
    events, claims: chosenClaims,
    toggleEvent: (r) => setEvents((m) => toggled(m, refKey(r), r)),
    toggleClaim: (c) => setChosenClaims((m) => toggled(m, claimKey(c), c)),
  };

  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => setToken((n) => n + 1), POLL_MS);
    return () => clearInterval(t);
  }, [active]);

  const refreshRefs = new Map<string, EventRef>(events);
  for (const c of chosenClaims.values()) for (const r of c.event_refs) refreshRefs.set(refKey(r), r);

  return (
    <div className="deep-review" aria-label="Deep review" role="region">
      <div className="page-header">
        <p className="hint">
          {subject} · {formatUtc(period.start)} up to {formatUtc(period.end)}. Sections load independently; your selection
          stays while results arrive.
        </p>
        <button type="button" className="link-button" onClick={() => setToken((n) => n + 1)}>Reload sections</button>
      </div>
      <p className="chip-row" role="status" aria-label="Selection">
        <strong>Selected:</strong> {events.size} event{events.size === 1 ? "" : "s"}, {chosenClaims.size} claim{chosenClaims.size === 1 ? "" : "s"}
        {(events.size > 0 || chosenClaims.size > 0) && (
          <button type="button" className="link-button" onClick={() => { setEvents(new Map()); setChosenClaims(new Map()); }}>Clear selection</button>
        )}
      </p>
      <div className="ex-panels">
        <Summaries jobId={jobId} subject={subject} period={period} token={token} />
        {cited.length > 0 && (
          <Section title="Cited events" layer="observed">
            <ul className="evidence-list" aria-label="Cited events">{cited.map((r) => <li key={refKey(r)}><EventPick r={r} sel={sel} /></li>)}</ul>
          </Section>
        )}
        <Sequences jobId={jobId} subject={subject} period={period} token={token} sel={sel} />
        <Correlation jobId={jobId} anchors={[...new Map([...events, ...cited.map((r) => [refKey(r), r] as const)]).values()]} sel={sel} />
        <ModelReview claims={claims} candidate={candidate} findingId={findingId} token={token} sel={sel} />
        <Notes jobId={jobId} subject={subject} period={period} note={note} setNote={setNote} />
        <Section title="Evidence refresh" layer="observed">
          <p className="hint">Looks the selected events (and those cited by selected claims) up again and states which records changed or expired since you last retrieved them.</p>
          <EvidenceRefresh jobId={jobId} refs={[...(refreshRefs.size ? refreshRefs.values() : cited)]} />
        </Section>
      </div>
    </div>
  );
}

// Observed: stored summaries and drill -----------------------------------------------------------------------

const CHANGE_TEXT: Record<WindowChange, string> = { new: "new since last load", changed: "changed since last load", unchanged: "" };

function Summaries({ jobId, subject, period, token }: { jobId: string; subject: string; period: Interval; token: number }) {
  const fetch = useCallback((s: AbortSignal) => analysis.summaries(jobId, { level: "daily", subject, from: period.start, to: period.end }, s),
                            [jobId, subject, period.start, period.end]);
  const [load, retry] = useSection(fetch, token);
  const prev = useRef<Summary[] | null>(null);
  const [labels, setLabels] = useState<Map<string, WindowChange>>(new Map());
  const [drill, setDrill] = useState<string | null>(null);
  useEffect(() => {
    if (load.state !== "ok" || load.value.state !== "available") return;
    setLabels(compareSnapshots(prev.current, load.value.summaries));
    prev.current = load.value.summaries;
  }, [load]);
  return (
    <Section title="Stored summaries" layer="observed">
      <Result load={load} retry={retry}>
        {(v) => v.state !== "available" ? <p className="muted">Summaries {v.state === "expired" ? "expired under the retention policy" : "are not configured on this server"}.</p>
          : v.summaries.length === 0 ? <p className="muted">No stored daily summary for this subject in this period.</p>
          : (
            <>
              <ul className="plain-list" aria-label="Daily summaries">
                {v.summaries.map((s) => (
                  <li key={s.summary_id}>
                    <strong>{s.period.start.slice(0, 10)}</strong> {count(s.events)} events{!s.complete && <Chip tone="warn">incomplete</Chip>}
                    {s.windows.map((w) => {
                      const change = labels.get(windowKey(s, w));
                      return change && change !== "unchanged"
                        ? <Chip key={windowKey(s, w)} tone="warn">{w.source_id} {CHANGE_TEXT[change]}</Chip> : null;
                    })}
                    {s.flags.filter((f) => f.kind === "change_point" && f.ref).map((f) => (
                      <button key={f.ref} type="button" className="link-button" onClick={() => setDrill(f.ref)}>Drill into change {f.feature ?? ""}</button>
                    ))}
                  </li>
                ))}
              </ul>
              <p className="hint">{v.statement}</p>
            </>
          )}
      </Result>
      {drill && <Drill jobId={jobId} changeId={drill} onClose={() => setDrill(null)} />}
    </Section>
  );
}

function Drill({ jobId, changeId, onClose }: { jobId: string; changeId: string; onClose: () => void }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => review.drill(jobId, changeId, s), [jobId, changeId]));
  const side = (label: string, w: DrillView["before"]) => w && (
    <li>{label}: {count(w.rollup.events)} events over {w.days.length} day{w.days.length === 1 ? "" : "s"}{!w.rollup.complete && <Chip tone="warn">incomplete</Chip>}</li>
  );
  return (
    <div className="drill" aria-label="Change drill">
      <Result load={load} retry={retry}>
        {(d) => d.state !== "available" ? <p className="muted">Drill {d.state}{d.reason ? ` (${d.reason})` : ""}.</p> : (
          <ul className="plain-list">
            {side("Before", d.before)}
            {side("After", d.after)}
            {d.change_day && <li>Change day {d.change_day.period.start.slice(0, 10)}: {count(d.change_day.events)} events</li>}
          </ul>
        )}
      </Result>
      <button type="button" className="link-button" onClick={onClose}>Close drill</button>
    </div>
  );
}

// Observed: rare sequences ------------------------------------------------------------------------------------

function Sequences({ jobId, subject, period, token, sel }: { jobId: string; subject: string; period: Interval; token: number; sel: Selection }) {
  const [load, retry] = useSection(useCallback((s: AbortSignal) => review.sequences(jobId, s), [jobId]), token);
  const lo = period.start.slice(0, 10), hi = period.end.slice(0, 10);
  if (load.state === "error" && load.error instanceof ApiError && (load.error.status === 404 || load.error.status === 424)) return null;
  return (
    <Section title="Rare sequences" layer="observed">
      <Result load={load} retry={retry}>
        {(v) => {
          if (v.state !== "available" || !v.run) return <p className="muted">Sequence mining {v.state === "not_run" ? "has not run for this job" : "is not configured"}.</p>;
          const mine = v.run.subjects.find((x) => x.subject_ref === subject);
          const rare = (mine?.rare ?? []).filter((r) => r.days.some((d) => d >= lo && d < hi));
          if (!mine) return <p className="muted">No mined days for this subject.</p>;
          if (mine.status === "limited_history") return <p className="muted">Limited history ({mine.days} mined days): nothing is called rare.</p>;
          return rare.length === 0 ? <p className="muted">No rare sequence on these days.</p> : (
            <ul className="plain-list" aria-label="Rare sequences">
              {rare.map((r) => (
                <li key={r.tokens.join(">")}>
                  <code>{r.tokens.join(" → ")}</code> <span className="chip-note">seen on {r.support_days} day{r.support_days === 1 ? "" : "s"}, {r.occurrences} times</span>
                  {r.refs.map((ref) => <EventPick key={refKey(ref)} r={ref} sel={sel} />)}
                </li>
              ))}
            </ul>
          );
        }}
      </Result>
    </Section>
  );
}

// Correlation chains around an anchor (on demand: reads the source) --------------------------------------------

function Correlation({ jobId, anchors, sel }: { jobId: string; anchors: EventRef[]; sel: Selection }) {
  const [anchor, setAnchor] = useState<string>("");
  const [state, setState] = useState<{ busy: boolean; failure?: ReturnType<typeof describeError>; view?: Awaited<ReturnType<typeof analysis.correlation>> }>({ busy: false });
  const chosen = anchors.find((r) => refKey(r) === anchor) ?? anchors[0];
  async function run() {
    if (!chosen) return;
    setState({ busy: true });
    try {
      setState({ busy: false, view: await analysis.correlation(jobId, chosen, CORRELATION_SECONDS, CORRELATION_SECONDS) });
    } catch (err) {
      setState({ busy: false, failure: describeError(err) });
    }
  }
  const c = state.view?.correlation;
  return (
    <Section title="Correlation chains" layer="observed">
      {anchors.length === 0 ? <p className="hint">Select an event to correlate around it.</p> : (
        <div className="inline-form">
          <label htmlFor="dr-anchor">Anchor event</label>
          <select id="dr-anchor" value={chosen ? refKey(chosen) : ""} onChange={(e) => setAnchor(e.target.value)}>
            {anchors.map((r) => <option key={refKey(r)} value={refKey(r)}>{r.source_id} {refLabel(r)}</option>)}
          </select>
          <button type="button" className="button" disabled={state.busy} onClick={run}>{state.busy ? "Correlating…" : "Find chains (±15 min)"}</button>
        </div>
      )}
      {state.failure && <p className="error-text" role="alert"><ErrorText error={state.failure} /></p>}
      {state.view && state.view.state !== "available" && <p className="muted">Correlation {state.view.state}{state.view.reason ? ` (${state.view.reason})` : ""}.</p>}
      {c && (c.chains.length === 0 ? <p className="muted">No chain around this event.</p> : (
        <ul className="plain-list" aria-label="Chains">
          {c.chains.map((ch) => (
            <li key={ch.chain_id}>
              <span className="chip-note">{ch.observations.length} observations, {ch.independent_lineages} independent lineage{ch.independent_lineages === 1 ? "" : "s"}</span>
              {ch.observations.flatMap((o) => o.refs).map((r) => <EventPick key={refKey(r)} r={r} sel={sel} />)}
            </li>
          ))}
        </ul>
      ))}
      {c && <p className="hint">{c.statement}</p>}
    </Section>
  );
}

// Hypotheses: claims and model review ------------------------------------------------------------------------

const KIND: Record<Claim["kind"], { text: string; layer: string }> = {
  observed: { text: "Observed", layer: "observed" }, hypothesis: { text: "Hypothesis", layer: "hypothesis" }, analyst_note: { text: "Analyst note", layer: "note" },
};

function ClaimPick({ c, sel }: { c: Claim; sel: Selection }) {
  return (
    <label className="check">
      <input type="checkbox" checked={sel.claims.has(claimKey(c))} onChange={() => sel.toggleClaim(c)} />
      <Chip tone="off">{KIND[c.kind].text}</Chip>
      <span className={`ex-layer-key ex-layer-${KIND[c.kind].layer}`}>{c.text}</span>
      {c.verification && c.verification !== "unchecked" && <span className="chip-note">{c.verification.replace("_", " ")}</span>}
    </label>
  );
}

function ModelReview({ claims, candidate, findingId, token, sel }: { claims: Claim[]; candidate: CandidateView | null; findingId?: string; token: number; sel: Selection }) {
  const draft = candidate?.review.draft ?? null;
  const all = new Map<string, Claim>();
  for (const c of claims) all.set(claimKey(c), c);
  for (const d of draft?.claims ?? []) all.set(claimKey(d.claim), d.claim);
  return (
    <Section title="Claims and model review" layer="hypothesis">
      {all.size === 0 ? <p className="muted">No claims for this window yet.</p> : (
        <ul className="plain-list" aria-label="Claims">{[...all].map(([k, c]) => <li key={k}><ClaimPick c={c} sel={sel} /></li>)}</ul>
      )}
      {candidate && <p className="hint">Model review: {candidate.review.state.replaceAll("_", " ")}{candidate.review.reason ? ` (${candidate.review.reason})` : ""}. Model statements are hypotheses until checked against evidence.</p>}
      {findingId && <LatestChallenge fid={findingId} token={token} />}
    </Section>
  );
}

function LatestChallenge({ fid, token }: { fid: string; token: number }) {
  const [load] = useSection(useCallback((s: AbortSignal) => challengeApi.list(fid, s), [fid]), token);
  if (load.state === "loading") return <p className="muted" aria-busy="true">Checking challenge history…</p>;
  if (load.state === "error")
    return <p className="hint">{load.error instanceof ApiError && load.error.status === 404 ? "Challenge history is not available on this server." : "Challenge history could not be read."}</p>;
  const last = load.value.records.filter((r) => r.kind === "challenge" || r.kind === "deepen").at(-1);
  if (!last) return <p className="hint">This finding has not been challenged yet.</p>;
  return (
    <p className="hint">
      Last {last.kind} {formatUtc(last.at)}: {last.outcomes.map((o) => `claim ${o.claim + 1} ${o.final}`).join(", ") || "no claim outcomes"}
      {last.model && `; model ${last.model.state}`}.
    </p>
  );
}

// Analyst notes ----------------------------------------------------------------------------------------------

function Notes({ jobId, subject, period, note, setNote }: { jobId: string; subject: string; period: Interval; note: string; setNote: (s: string) => void }) {
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState<string | null>(null);
  const [failure, setFailure] = useState<ReturnType<typeof describeError> | null>(null);
  async function save() {
    setBusy(true);
    setFailure(null);
    try {
      const a = await analysis.addAnnotation(jobId, { text: note.trim(), start: period.start, end: period.end, subject_ref: subject });
      setSaved(a.created_at);
      setNote("");
    } catch (err) {
      setFailure(describeError(err));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Section title="Analyst note" layer="note">
      <label htmlFor="dr-note">Note on this period (yours; not a finding claim)</label>
      <textarea id="dr-note" rows={3} value={note} onChange={(e) => setNote(e.target.value)} />
      <div className="form-actions">
        <button type="button" className="button" disabled={busy || !note.trim()} onClick={save}>Save note</button>
        {saved && <span className="chip-note" role="status">Saved {formatUtc(saved)}</span>}
      </div>
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
    </Section>
  );
}
