// Contextual assistant panel (16B). Questions about the run in view are answered by a scoped session on the
// server (POST /assistant/ask); requests for a new run become typed plan proposals (POST /assistant/plan, 16A).
// The conversation is temporary: it lives in this component's memory only (never browser storage, never stored
// by the server), is cleared when the case in view changes and is lost on reload.

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { Link } from "react-router";
import type { EventRef } from "../api/analysis";
import { assistant, type AskView, type Citation, type PlanProposal, type PlanView, type ToolCall } from "../api/assistant";
import { describeError, type Interval } from "../api/client";
import { Chip, ErrorText } from "../components/ui";
import { formatUtc } from "../pages/investigationForm";
import { EvidenceDrawer } from "../pages/timeline/EvidenceDrawer";
import { useAssistantContext, type AssistantContextValue } from "./context";

type Failure = ReturnType<typeof describeError>;
type Mode = "ask" | "plan";
type Entry =
  | { id: number; kind: "question"; text: string; mode: Mode; context: AssistantContextValue }
  | { id: number; kind: "answer"; view: AskView }
  | { id: number; kind: "plan"; view: PlanView }
  | { id: number; kind: "cancelled" }
  | { id: number; kind: "error"; error: Failure };

type NewEntry = Entry extends infer E ? (E extends Entry ? Omit<E, "id"> : never) : never;

interface Pending {
  requestId: string;
  controller: AbortController;
  mode: Mode;
}

/** Random id; works without a secure context (plain-HTTP intranet: no crypto.randomUUID). */
function newKey(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
}

const intervalText = (iv: Interval) => `${formatUtc(iv.start)} to ${formatUtc(iv.end)}`;
const unknown = (n: number | null | undefined) => (n === null || n === undefined ? "unknown" : n.toLocaleString());

function ContextChips({ ctx }: { ctx: AssistantContextValue }) {
  return (
    <ul className="chips assistant-context" aria-label="Assistant context">
      <li>Case <code>{ctx.caseId}</code></li>
      {ctx.jobId && <li>Run <code>{ctx.jobId}</code></li>}
      {ctx.findingId && <li>Finding <code>{ctx.findingId}</code></li>}
      {ctx.window && <li>Window {intervalText(ctx.window)}</li>}
    </ul>
  );
}

// Answers ----------------------------------------------------------------------------------------------------

const STATE_TEXT: Record<Exclude<AskView["state"], "answer">, string> = {
  clarification: "Open an investigation (or one of its findings) to ask about its records, or switch to “Propose a run”.",
  unavailable: "The assistant cannot answer here.",
  failed: "The model call failed; no answer was produced.",
  refused: "The session was stopped after repeated requests outside the approved scope.",
  cancelled: "Cancelled. Nothing was kept.",
  busy: "The model is busy; try again shortly.",
};

function argsText(c: ToolCall): string {
  const a = c.arguments;
  const parts = [
    a.source_id && `source ${a.source_id}`,
    a.start && a.end && `${formatUtc(a.start)} to ${formatUtc(a.end)}`,
    a.subject && `subject ${a.subject}`,
    a.event_id && `event ${a.event_id}`,
    a.cursor && `page ${a.cursor}`,
    a.page_size !== null && `page size ${a.page_size}`,
  ];
  return parts.filter(Boolean).join(" · ") || "no arguments";
}

function ResultCell({ c }: { c: ToolCall }) {
  if (c.outcome === "refused") return <Chip tone="danger">Refused: {c.code}</Chip>;
  if (c.outcome === "error") return <Chip tone="warn">Error: {c.code}</Chip>;
  if (c.tool === "get_counts") return <span>{c.code === "measured" ? `${unknown(c.count)} events (measured)` : "count unknown"}</span>;
  if (c.tool === "get_event") return <span>{c.code}{c.event_ids.length > 0 && <> <code>{c.event_ids.join(", ")}</code></>}</span>;
  return (
    <span>
      {c.events} event{c.events === 1 ? "" : "s"}{c.event_ids.length > 0 && <> <code>{c.event_ids.join(", ")}</code></>}
      {c.next_page && " · more pages"}
      {c.truncated && " · truncated"}
      {(c.withheld ?? 0) > 0 && ` · ${c.withheld} outside the scope withheld`}
    </span>
  );
}

function Activity({ calls }: { calls: ToolCall[] }) {
  const refused = calls.filter((c) => c.outcome === "refused").length;
  return (
    <details className="assistant-activity">
      <summary>Tool activity: {calls.length} call{calls.length === 1 ? "" : "s"}{refused > 0 && `, ${refused} refused`}</summary>
      {calls.length === 0 ? <p className="muted">No tool was called.</p> : (
        <table className="data-table compact" aria-label="Tool calls">
          <thead><tr><th scope="col">#</th><th scope="col">Tool</th><th scope="col">Arguments (scope-checked)</th><th scope="col">Result</th></tr></thead>
          <tbody>
            {calls.map((c) => (
              <tr key={c.seq} data-outcome={c.outcome}>
                <td className="tabular">{c.seq}</td>
                <td><code>{c.tool}</code></td>
                <td>{argsText(c)}</td>
                <td><ResultCell c={c} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <p className="hint">Structured calls with typed arguments only; the assistant cannot send free-form queries.</p>
    </details>
  );
}

function CitationChip({ c, onOpen }: { c: Citation; onOpen: (c: Citation) => void }) {
  const tone = c.status === "found" ? "ok" : c.status === "expired" ? "off" : "warn";
  return (
    <button type="button" className="citation-chip" onClick={() => onOpen(c)} data-status={c.status}
            aria-label={`Open evidence ${c.id} (${c.status === "found" ? "found at answer time" : c.status})`}>
      <code>{c.id}</code> <Chip tone={tone}>{c.status === "found" ? "found" : c.status.replace("_", " ")}</Chip>
    </button>
  );
}

function AnswerCard({ view, onCite }: { view: AskView; onCite: (jobId: string, c: Citation) => void }) {
  if (view.state !== "answer" || !view.answer)
    return (
      <div className="assistant-answer" data-state={view.state}>
        <p className={view.state === "clarification" ? "notice" : "notice notice-muted"} role="status">
          {STATE_TEXT[view.state as Exclude<AskView["state"], "answer">]} {view.reason && <code>{view.reason}</code>}
        </p>
        {view.activity.length > 0 && <Activity calls={view.activity} />}
      </div>
    );
  const a = view.answer;
  const jobId = view.scope!.job_id;
  return (
    <div className="assistant-answer" data-state="answer">
      <p className="chip-row"><Chip tone="warn">Hypothesis</Chip><span className="chip-note">Verify against the cited events before relying on it.</span></p>
      <p className="assistant-text">{a.text}</p>
      <p className="hint">Uncertainty: {a.uncertainty}</p>
      {a.citations.length > 0 ? (
        <div className="chip-row" aria-label="Citations" role="group">
          {a.citations.map((c) => <CitationChip key={c.id} c={c} onOpen={(x) => onCite(jobId, x)} />)}
        </div>
      ) : <p className="muted">No events cited.</p>}
      <Activity calls={view.activity} />
      {view.usage && (
        <p className="hint tabular">
          {view.usage.requests} model request{view.usage.requests === 1 ? "" : "s"} · {view.usage.tool_calls} tool call{view.usage.tool_calls === 1 ? "" : "s"} ·{" "}
          {view.usage.input_tokens.toLocaleString()} input / {view.usage.output_tokens.toLocaleString()} output tokens
          {view.usage.unmeasured_requests > 0 && " (lower bound: some responses carried no token counts)"}
          {view.model_provenance && <> · {view.model_provenance.provider} / {view.model_provenance.model}</>}
        </p>
      )}
    </div>
  );
}

// Plans ------------------------------------------------------------------------------------------------------

function PlanFacts({ p }: { p: PlanProposal }) {
  const plan = p.plan;
  return (
    <dl className="facts">
      <dt>Purpose</dt><dd>{plan.purpose}</dd>
      <dt>Subjects</dt><dd>{plan.subject_ids.map((s) => <code key={s}>{s}</code>)}</dd>
      <dt>Sources</dt><dd>{plan.source_ids.map((s) => <code key={s}>{s}</code>)}</dd>
      <dt>Interval</dt><dd>{intervalText(plan.interval)}</dd>
      <dt>Modules</dt><dd>{plan.modules.join(", ")}</dd>
      <dt>Mode</dt><dd>{plan.analysis_mode}{plan.test && <> <Chip tone="off">Test run</Chip></>}</dd>
    </dl>
  );
}

function DeltaList({ p }: { p: PlanProposal }) {
  const d = p.scope_delta;
  return (
    <ul className="assistant-delta" aria-label="Scope change">
      <li>Closest approved scope: {d.base_scope_id ? <code>{d.base_scope_id}</code> : "none in this case"}{d.base_status && ` (${d.base_status})`}</li>
      {d.added_subject_ids.length > 0 && <li>Added subjects: {d.added_subject_ids.map((s) => <code key={s}>{s}</code>)}</li>}
      {d.added_source_ids.length > 0 && <li>Added sources: {d.added_source_ids.map((s) => <code key={s}>{s}</code>)}</li>}
      {d.interval_before && <li>Earlier time: {intervalText(d.interval_before)}</li>}
      {d.interval_after && <li>Later time: {intervalText(d.interval_after)}</li>}
      {d.reasons.length > 0 && <li>Checks: {d.reasons.map((r) => <code key={r}>{r}</code>)}</li>}
    </ul>
  );
}

function InScopeCard({ p }: { p: PlanProposal }) {
  const [key] = useState(newKey); // one idempotency key per proposal card
  const [confirming, setConfirming] = useState(false);
  const [state, setState] = useState<{ busy: boolean; jobId?: string; failure?: Failure }>({ busy: false });
  const cost = p.cost;
  async function launch() {
    setState({ busy: true });
    try {
      const run = await assistant.launch(p.proposal_id, p.launch_token!, p.plan, key);
      setState({ busy: false, jobId: run.job_id });
    } catch (err) {
      setState({ busy: false, failure: describeError(err) });
    }
  }
  return (
    <section className="assistant-plan" aria-label="Plan proposal">
      <p className="chip-row"><Chip tone="ok">Inside approved scope</Chip>{p.plan.scope_id && <code>{p.plan.scope_id}</code>}</p>
      <PlanFacts p={p} />
      {cost && (
        <p className="hint tabular" aria-label="Estimate">
          Estimate: {cost.windows} window{cost.windows === 1 ? "" : "s"} · rows {unknown(cost.rows)} · transfer bytes {unknown(cost.transfer_bytes)} ·
          queries {unknown(cost.queries)} · model tokens {unknown(cost.tokens)}
          {cost.unavailable_sources.length > 0 && <> · not estimated: {cost.unavailable_sources.map((s) => `${s.source_id} (${s.code})`).join(", ")}</>}
        </p>
      )}
      {p.changes.length > 0 && (
        <p className="hint">Differs from the defaults in: {p.changes.map((c) => <code key={c.field}>{c.field}</code>)}</p>
      )}
      {state.jobId ? (
        <p className="notice" role="status">Run queued. <Link to={`/investigations/${encodeURIComponent(state.jobId)}`}>Open investigation {state.jobId}</Link></p>
      ) : !p.launch_token ? (
        <p className="muted">This proposal can no longer be launched from here; ask again.</p>
      ) : confirming ? (
        <div className="assistant-confirm" role="group" aria-label="Confirm launch">
          <p>Queue this run now? It reads {p.plan.source_ids.length} source{p.plan.source_ids.length === 1 ? "" : "s"} for {p.plan.subject_ids.length} subject{p.plan.subject_ids.length === 1 ? "" : "s"} over {intervalText(p.plan.interval)}, inside the approved scope.</p>
          <div className="form-actions">
            <button type="button" className="button button-primary" disabled={state.busy} onClick={launch}>{state.busy ? "Launching…" : "Confirm launch"}</button>
            <button type="button" className="button" disabled={state.busy} onClick={() => setConfirming(false)}>Back</button>
          </div>
        </div>
      ) : (
        <div className="form-actions"><button type="button" className="button" onClick={() => setConfirming(true)}>Launch…</button></div>
      )}
      {state.failure && <p className="error-text" role="alert"><ErrorText error={state.failure} /></p>}
      <p className="hint">Proposal expires {formatUtc(p.expires_at)}.</p>
    </section>
  );
}

function ScopeChangeCard({ p }: { p: PlanProposal }) {
  const ids = useId();
  const [until, setUntil] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [state, setState] = useState<{ busy: boolean; scopeId?: string; failure?: Failure }>({ busy: false });
  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!/^\d{4}-\d{2}-\d{2}$/.test(until)) {
      setError("Give the UTC date until which the scope should stay valid.");
      return;
    }
    setError(null);
    setState({ busy: true });
    try {
      const scope = await assistant.requestScope(p.proposal_id, `${until}T00:00:00Z`);
      setState({ busy: false, scopeId: scope.scope_id });
    } catch (err) {
      setState({ busy: false, failure: describeError(err) });
    }
  }
  return (
    <section className="assistant-plan" aria-label="Scope change proposal">
      <p className="chip-row"><Chip tone="warn">Outside the approved scope</Chip></p>
      <p className="hint">Nothing can run for this plan until a scope request for exactly these subjects, sources and times is approved by a different approver.</p>
      <PlanFacts p={p} />
      <DeltaList p={p} />
      {state.scopeId ? (
        <p className="notice" role="status">Scope request <code>{state.scopeId}</code> is pending approval.</p>
      ) : (
        <form className="inline-form" onSubmit={submit} noValidate>
          <label htmlFor={`${ids}-until`}>Valid until (UTC date)</label>
          <input id={`${ids}-until`} type="date" value={until} onChange={(e) => setUntil(e.target.value)}
                 aria-invalid={error ? true : undefined} aria-describedby={error ? `${ids}-err` : undefined} />
          <button type="submit" className="button" disabled={state.busy}>{state.busy ? "Requesting…" : "Request scope change"}</button>
          {error && <span id={`${ids}-err`} className="field-error">{error}</span>}
        </form>
      )}
      {state.failure && <p className="error-text" role="alert"><ErrorText error={state.failure} /></p>}
    </section>
  );
}

function PlanCard({ view }: { view: PlanView }) {
  if (view.state === "proposal" && view.proposal)
    return view.proposal.outcome === "in_scope" ? <InScopeCard p={view.proposal} /> : <ScopeChangeCard p={view.proposal} />;
  if (view.state === "clarification")
    return <p className="notice" role="status">More detail is needed: {view.missing.map((m) => <code key={m}>{m}</code>)}. Ask again with them.</p>;
  if (view.state === "rejected")
    return (
      <p className="notice notice-muted" role="status">
        The request named ids that are unknown or not accessible: {view.rejected.map((r) => <span key={r.code}><code>{r.code}</code> {r.ids.join(", ")} </span>)}
      </p>
    );
  return <p className="notice notice-muted" role="status">{view.state === "unavailable" ? "Plan proposals are unavailable." : "The proposal failed."} {view.reason && <code>{view.reason}</code>}</p>;
}

// Panel ------------------------------------------------------------------------------------------------------

export function AssistantPanel({ id, hidden, onClose }: { id: string; hidden: boolean; onClose: () => void }) {
  const ctx = useAssistantContext();
  const ids = useId();
  const [entries, setEntries] = useState<Entry[]>([]);
  const [convCase, setConvCase] = useState<string | null>(null);
  const [cleared, setCleared] = useState<string | null>(null);
  const [text, setText] = useState("");
  const [modeChoice, setModeChoice] = useState<Mode | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [drawer, setDrawer] = useState<{ jobId: string; c: Citation } | null>(null);
  const seq = useRef(0);
  const generation = useRef(0);
  const pendingRef = useRef<Pending | null>(null);
  const mode: Mode = modeChoice ?? (ctx?.jobId ? "ask" : "plan");

  function stopPending() {
    const p = pendingRef.current;
    if (!p) return;
    if (p.mode === "ask") assistant.cancel(p.requestId).catch(() => undefined);
    p.controller.abort();
    pendingRef.current = null;
    setPending(null);
  }

  function clear(note: string | null) {
    generation.current += 1;
    stopPending();
    setEntries([]);
    setConvCase(null);
    setDrawer(null);
    setModeChoice(null);
    setCleared(note);
  }

  // Switching to another case clears the conversation, its citations and any pending request.
  const caseId = ctx?.caseId ?? null;
  useEffect(() => {
    if (caseId && convCase && caseId !== convCase) clear(`Context changed to case ${caseId}: the previous conversation was cleared.`);
  }, [caseId]); // reacts to the case only
  useEffect(() => () => stopPending(), []); // unmount: stop any pending request

  const push = (e: NewEntry) => setEntries((xs) => [...xs, { ...e, id: ++seq.current } as Entry]);

  async function send(e: FormEvent) {
    e.preventDefault();
    const q = text.trim();
    if (!ctx || !q || pendingRef.current) return;
    const gen = generation.current;
    const p: Pending = { requestId: newKey(), controller: new AbortController(), mode };
    pendingRef.current = p;
    setPending(p);
    setCleared(null);
    setConvCase(ctx.caseId);
    setText("");
    push({ kind: "question", text: q, mode, context: ctx });
    try {
      if (mode === "ask") {
        const context = { ...(ctx.window ? { window: ctx.window } : {}), ...(ctx.findingId ? { finding_id: ctx.findingId } : {}) };
        const view = await assistant.ask({ case_id: ctx.caseId, ...(ctx.jobId ? { job_id: ctx.jobId } : {}), question: q, context },
                                         p.requestId, p.controller.signal);
        if (gen === generation.current) push({ kind: "answer", view });
      } else {
        const view = await assistant.plan(ctx.caseId, q, p.controller.signal);
        if (gen === generation.current) push({ kind: "plan", view });
      }
    } catch (err) {
      if (gen !== generation.current) return;
      if (err instanceof DOMException && err.name === "AbortError") push({ kind: "cancelled" });
      else push({ kind: "error", error: describeError(err) });
    } finally {
      if (pendingRef.current === p) {
        pendingRef.current = null;
        setPending(null);
      }
    }
  }

  const refs: EventRef[] = drawer ? [drawer.c.ref] : [];
  return (
    <aside id={id} className="assistant-panel" aria-labelledby={`${ids}-h`} hidden={hidden}>
      <div className="drawer-head">
        <h2 id={`${ids}-h`}>Assistant</h2>
        <span className="chip-row">
          <button type="button" className="link-button" onClick={() => clear(null)} disabled={entries.length === 0 && !pending}>Clear</button>
          <button type="button" className="button" onClick={onClose}>Close</button>
        </span>
      </div>
      <p className="hint">Temporary: this conversation is kept in this page only. Reloading or switching case clears it; nothing is saved.</p>
      {ctx ? <ContextChips ctx={ctx} /> : <p className="muted">Open a case, investigation or finding to ask about it.</p>}
      {cleared && <p className="notice notice-muted" role="status">{cleared}</p>}

      <ol className="assistant-log" aria-label="Conversation" aria-live="polite">
        {entries.map((x) => (
          <li key={x.id} className={`assistant-entry assistant-${x.kind}`}>
            {x.kind === "question" && <p><strong>{x.mode === "ask" ? "You asked" : "You requested a run plan"}:</strong> {x.text}</p>}
            {x.kind === "answer" && <AnswerCard view={x.view} onCite={(jobId, c) => setDrawer({ jobId, c })} />}
            {x.kind === "plan" && <PlanCard view={x.view} />}
            {x.kind === "cancelled" && <p className="notice notice-muted" role="status">Cancelled. Nothing was kept.</p>}
            {x.kind === "error" && <p className="error-text" role="alert"><ErrorText error={x.error} /></p>}
          </li>
        ))}
      </ol>

      {drawer && (
        <EvidenceDrawer key={`${drawer.jobId}|${drawer.c.id}`} jobId={drawer.jobId} sources={[drawer.c.ref.source_id]}
                        target={{ kind: "citation", refs, candidate: null, label: `${drawer.c.id} cited by the assistant`, lookupOnOpen: true }}
                        onClose={() => setDrawer(null)} />
      )}

      {ctx && (
        <form className="assistant-compose" onSubmit={send} noValidate>
          <fieldset className="assistant-mode">
            <legend className="sr-only">What to do</legend>
            <label className="check"><input type="radio" name={`${ids}-mode`} checked={mode === "ask"} onChange={() => setModeChoice("ask")} disabled={!!pending} /> Ask about this run</label>
            <label className="check"><input type="radio" name={`${ids}-mode`} checked={mode === "plan"} onChange={() => setModeChoice("plan")} disabled={!!pending} /> Propose a run</label>
          </fieldset>
          <label htmlFor={`${ids}-q`} className="sr-only">{mode === "ask" ? "Question" : "Run request"}</label>
          <textarea id={`${ids}-q`} rows={3} maxLength={2000} value={text} onChange={(e) => setText(e.target.value)} disabled={!!pending}
                    placeholder={mode === "ask" ? "Ask about the records of this run" : "Describe the run: subjects, sources, time range"} />
          <p className="hint">{mode === "ask" ? "Each question is answered on its own, inside the run's approved scope." : "The proposal is checked against the case's approved scopes; nothing runs without your confirmation."}</p>
          <div className="form-actions">
            {pending ? (
              <>
                <span className="chip-note" role="status">{pending.mode === "ask" ? "Answering…" : "Drafting a plan…"}</span>
                <button type="button" className="button" onClick={stopPending}>Cancel</button>
              </>
            ) : <button type="submit" className="button button-primary" disabled={!text.trim()}>{mode === "ask" ? "Ask" : "Propose"}</button>}
          </div>
        </form>
      )}
    </aside>
  );
}
