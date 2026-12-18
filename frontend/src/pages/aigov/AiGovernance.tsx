// AI governance (12B): catalog inventory, and per run the access history, local model, download and inference
// panels; 12C adds exceptions, provenance changes, agent activity and the AI timeline (HistoryPanels).
// Every state cell is the server's value with its reason; the page never infers one state from another.

import { useCallback, useId, useState, type FormEvent } from "react";
import { Link, useSearchParams } from "react-router";
import {
  aigov, type AIEvidence, type AigovView, type CatalogEntry, type CatalogView, type EvidenceStateName, type Explanation,
  type ExplanationKind, type IdentityKind, type StateValue, type SummaryRow,
} from "../../api/aigov";
import { api, describeError, type Investigation } from "../../api/client";
import { DataTable, type Column } from "../../components/DataTable";
import { Result, useLoad } from "../../components/Load";
import { Chip, ErrorText, Page } from "../../components/ui";
import { formatUtc } from "../investigationForm";
import { ApproverPanel } from "./ApproverPanel";
import { AgentActivityPanel, ExceptionsPanel, ProvenancePanel, TimelinePanel } from "./HistoryPanels";
import {
  basisText, evidenceOf, KIND_LABEL, MATCH_TEXT, matchBases, modelText, onBehalfOf, STATE_LABEL, VALUE_LABEL,
} from "./model";

export const NO_INFERENCE_COPY =
  "A model artifact on disk does not show who downloaded it or whether it ran. Each state comes only from its own kind " +
  "of record: repository logs for transfers, file records for presence, process telemetry for execution, gateway " +
  "records for remote calls and grant exports for authorization. Cells show what the server returned and nothing more.";

// ---- cells and chips ------------------------------------------------------------------------------------------

const VALUE_TONE: Record<StateValue, "ok" | "off" | "warn"> = { observed: "ok", not_observed: "off", unknown: "warn" };

export function StateCell({ value, basis }: { value: StateValue; basis: string }) {
  return (
    <span className="state-cell" data-value={value}>
      <Chip tone={VALUE_TONE[value]}>{VALUE_LABEL[value]}</Chip>
      {value !== "observed" && <span className="chip-note">{basisText(basis)}</span>}
    </span>
  );
}

const KIND_TEXT: Record<IdentityKind, string> = {
  user: "User", service: "Service account", delegated_agent: "Delegated agent", unresolved: "Unresolved identity",
};

export function IdentityChips({ kinds, forWhom = [] }: { kinds: IdentityKind[]; forWhom?: string[] }) {
  if (kinds.length === 0) return <span className="muted">Not stated (grants only)</span>;
  return (
    <span className="chip-row">
      {kinds.map((k) => (
        <Chip key={k} tone={k === "unresolved" ? "warn" : "off"}>
          {k === "delegated_agent" && forWhom.length > 0 ? `Delegated agent acting for ${forWhom.join(", ")}` : KIND_TEXT[k]}
        </Chip>
      ))}
    </span>
  );
}

function MatchChips({ items }: { items: AIEvidence[] }) {
  const bases = matchBases(items);
  if (bases.length === 0) return <span className="muted">Grant only</span>;
  return (
    <span className="chip-row">
      {bases.map((b) => <Chip key={b} tone={b === "hash" || b === "route" ? "ok" : "warn"}>{MATCH_TEXT[b]}</Chip>)}
      {items.some((e) => e.hash_conflict) && <Chip tone="warn" title="Matched by name; the record's hash is not one the catalog lists">Hash not in catalog</Chip>}
    </span>
  );
}

function ModelCell({ m }: { m: SummaryRow["summary"]["model"] }) {
  return (
    <span className="chip-row">
      <span>{modelText(m)}</span>
      {m.catalog_id ? <code>{m.catalog_id}</code> : <Chip tone="warn">Not in catalog</Chip>}
    </span>
  );
}

// ---- explanations ---------------------------------------------------------------------------------------------

function ExplanationList({ items }: { items: Explanation[] }) {
  if (items.length === 0) return <span className="muted">None</span>;
  return (
    <ul className="plain-list explanation-list">
      {items.map((x) => (
        <li key={x.explanation_id}>
          <strong>{KIND_LABEL[x.kind]}</strong> <code>{x.reference}</code>
          {x.note && <> · {x.note}</>}
          <span className="chip-note"> {x.author}, {formatUtc(x.created_at)}</span>
        </li>
      ))}
    </ul>
  );
}

export function ExplanationForm({ job, row, onSaved, onCancel }: {
  job: string; row: SummaryRow; onSaved: (x: Explanation) => void; onCancel: () => void;
}) {
  const id = useId();
  const [kind, setKind] = useState<ExplanationKind>("approved_local_development");
  const [reference, setReference] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ReturnType<typeof describeError> | null>(null);
  const [touched, setTouched] = useState(false);
  const missing = reference.trim() === "";

  async function submit(e: FormEvent) {
    e.preventDefault();
    setTouched(true);
    if (missing) return;
    setBusy(true);
    setError(null);
    try {
      onSaved(await aigov.explain(job, { subject_id: row.summary.subject_id, model_key: row.model_key, kind,
                                         reference: reference.trim(), note: note.trim() || undefined }));
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="form panel" onSubmit={submit} aria-labelledby={`${id}-t`}>
      <h3 id={`${id}-t`}>Record explanation: {row.summary.subject_id}, {modelText(row.summary.model)}</h3>
      <p className="hint">Shown beside the evidence. It does not change any evidence state.</p>
      <div className="form-grid">
        <div className="field">
          <label htmlFor={`${id}-k`}>Type</label>
          <select id={`${id}-k`} value={kind} onChange={(e) => setKind(e.target.value as ExplanationKind)}>
            {(Object.keys(KIND_LABEL) as ExplanationKind[]).map((k) => <option key={k} value={k}>{KIND_LABEL[k]}</option>)}
          </select>
        </div>
        <div className="field">
          <label htmlFor={`${id}-r`}>Reference (approval or ticket id)</label>
          <input id={`${id}-r`} value={reference} maxLength={200} onChange={(e) => setReference(e.target.value)}
                 aria-invalid={touched && missing} aria-describedby={touched && missing ? `${id}-re` : undefined} />
          {touched && missing && <span id={`${id}-re`} className="field-error">Give the approval or ticket reference.</span>}
        </div>
        <div className="field field-wide">
          <label htmlFor={`${id}-n`}>Note (optional)</label>
          <textarea id={`${id}-n`} rows={2} maxLength={2000} value={note} onChange={(e) => setNote(e.target.value)} />
        </div>
      </div>
      {error && <p className="error-text" role="alert"><ErrorText error={error} /></p>}
      <div className="form-actions">
        <button type="submit" className="button button-primary" disabled={busy}>{busy ? "Saving…" : "Save explanation"}</button>
        <button type="button" className="button" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}

// ---- panels ---------------------------------------------------------------------------------------------------

interface PanelProps {
  view: AigovView & { stored: NonNullable<AigovView["stored"]> };
  explanations: Explanation[];
  onExplain: (row: SummaryRow) => void;
}

function explanationsFor(list: Explanation[], row: SummaryRow): Explanation[] {
  return list.filter((x) => x.subject_id === row.summary.subject_id && x.model_key === row.model_key);
}

function rowKey(r: SummaryRow): string {
  return `${r.summary.subject_id}|${r.model_key}`;
}

function SummaryTable({ view, explanations, onExplain, states, caption, empty }: PanelProps & {
  states: EvidenceStateName[]; caption: string; empty: string;
}) {
  const evidence = view.stored.review.evidence;
  const rows = view.summaries;
  const columns: Column<SummaryRow>[] = [
    { key: "subject", header: "Subject", value: (r) => r.summary.subject_id },
    { key: "identity", header: "Identity", value: (r) => r.summary.identity_kinds.join(" ") || null,
      render: (r) => <IdentityChips kinds={r.summary.identity_kinds} forWhom={onBehalfOf(evidenceOf(evidence, r.summary))} /> },
    { key: "model", header: "Model", value: (r) => modelText(r.summary.model), render: (r) => <ModelCell m={r.summary.model} /> },
    { key: "match", header: "Match", value: (r) => matchBases(evidenceOf(evidence, r.summary)).join(" ") || null,
      render: (r) => <MatchChips items={evidenceOf(evidence, r.summary)} /> },
    ...states.map((s): Column<SummaryRow> => ({
      key: s, header: STATE_LABEL[s], value: (r) => r.summary.states[s],
      render: (r) => <StateCell value={r.summary.states[s]} basis={r.summary.basis[s]} />,
    })),
    { key: "explanation", header: "Explanation", value: (r) => explanationsFor(explanations, r).map((x) => x.reference).join(" ") || null,
      render: (r) => (
        <span className="explanation-cell">
          <ExplanationList items={explanationsFor(explanations, r)} />
          <button type="button" className="link-button" onClick={() => onExplain(r)}
                  aria-label={`Record explanation for ${r.summary.subject_id}, ${modelText(r.summary.model)}`}>
            Record explanation
          </button>
        </span>
      ) },
  ];
  return <DataTable caption={caption} columns={columns} rows={rows} rowKey={rowKey} empty={<p>{empty}</p>}
                    filterLabel="Filter subjects and models" initialSort={{ key: "subject", dir: "ascending" }} />;
}

function EvidenceTable({ items, caption, empty }: { items: AIEvidence[]; caption: string; empty: string }) {
  const columns: Column<AIEvidence>[] = [
    { key: "state", header: "State", value: (e) => STATE_LABEL[e.state] },
    { key: "subject", header: "Subject", value: (e) => e.subject_id,
      render: (e) => e.subject_id ?? <Chip tone="warn">Unresolved: {e.resolution_status}</Chip> },
    { key: "identity", header: "Identity", value: (e) => e.identity_kind,
      render: (e) => <IdentityChips kinds={e.identity_kind ? [e.identity_kind] : []} forWhom={e.on_behalf_of} /> },
    { key: "model", header: "Model", value: (e) => modelText(e.model), render: (e) => <ModelCell m={e.model} /> },
    { key: "match", header: "Match", value: (e) => e.match_basis, render: (e) => <MatchChips items={[e]} /> },
    { key: "device", header: "Device", value: (e) => e.device_ref },
    { key: "runtime", header: "Runtime", value: (e) => e.runtime },
    { key: "first", header: "First seen (UTC)", value: (e) => e.first_seen, render: (e) => e.first_seen ? formatUtc(e.first_seen) : <span className="unknown">unknown</span> },
    { key: "last", header: "Last seen (UTC)", value: (e) => e.last_seen, render: (e) => e.last_seen ? formatUtc(e.last_seen) : <span className="unknown">unknown</span> },
    { key: "records", header: "Records", numeric: true, value: (e) => e.record_count },
    { key: "source", header: "Source and rule", value: (e) => e.provenance.source_id,
      render: (e) => <span className="chip-row"><code>{e.provenance.source_id}</code><code>{e.provenance.rule_id}</code></span> },
    { key: "refs", header: "References", numeric: true, value: (e) => e.provenance.refs.length,
      render: (e) => <>{e.provenance.refs.length}{e.provenance.refs_truncated && " (more not kept)"}</> },
  ];
  return <DataTable caption={caption} columns={columns} rows={items} empty={<p>{empty}</p>}
                    rowKey={(e) => JSON.stringify([e.state, e.subject_id, e.resolution_status, e.identity_kind, e.on_behalf_of, e.model, e.observed, e.provenance.source_id, e.provenance.rule_id, e.device_ref, e.runtime, e.first_seen, e.last_seen])} />;
}

function AccessHistory({ view }: { view: PanelProps["view"] }) {
  const grants = view.stored.review.evidence.filter((e) => e.state === "authorized");
  const columns: Column<AIEvidence>[] = [
    { key: "subject", header: "Subject", value: (e) => e.subject_id },
    { key: "model", header: "Model", value: (e) => modelText(e.model), render: (e) => <ModelCell m={e.model} /> },
    { key: "from", header: "Effective from (UTC)", value: (e) => e.effective?.start ?? null, render: (e) => e.effective ? formatUtc(e.effective.start) : null },
    { key: "to", header: "Effective until (UTC)", value: (e) => e.effective?.end ?? null, render: (e) => e.effective ? formatUtc(e.effective.end) : null },
    { key: "grant", header: "Grant", value: (e) => e.provenance.grant ? `${e.provenance.grant.target_kind} ${e.provenance.grant.target}` : null },
    { key: "via", header: "Through group", value: (e) => e.provenance.via_group },
    { key: "authority", header: "Authority", value: (e) => e.provenance.authority },
  ];
  return (
    <>
      <p className="hint">Effective grants clipped to the run period, per subject over time. A grant shows permission, not use.</p>
      <DataTable caption="Access history" columns={columns} rows={grants} initialSort={{ key: "from", dir: "ascending" }}
                 rowKey={(e) => `${e.subject_id}|${e.model.catalog_id}|${e.effective?.start}|${e.provenance.authority}|${e.provenance.via_group}`}
                 empty={<p>No grant in effect for these subjects in this period, or no grant export is configured (see the references above).</p>} />
    </>
  );
}

type HistoryTab = "exceptions" | "provenance" | "agents" | "timeline";
type Tab = "local" | "downloads" | "inference" | "access" | "all" | HistoryTab;
const TABS: { id: Tab; label: string }[] = [
  { id: "local", label: "Local models" }, { id: "downloads", label: "Downloads" }, { id: "inference", label: "Inference" },
  { id: "access", label: "Access history" }, { id: "all", label: "All states" },
  { id: "exceptions", label: "Exceptions" }, { id: "provenance", label: "Provenance changes" },
  { id: "agents", label: "Agent activity" }, { id: "timeline", label: "AI timeline" },
];
const TAB_STATES: Record<Exclude<Tab, "access" | HistoryTab>, EvidenceStateName[]> = {
  local: ["present", "executed"], downloads: ["transferred"], inference: ["remotely_invoked"],
  all: ["authorized", "transferred", "present", "executed", "remotely_invoked"],
};

function ReviewPanels(props: PanelProps) {
  const [tab, setTab] = useState<Tab>("local");
  const evidence = props.view.stored.review.evidence;
  return (
    <>
      <div className="tabs" role="tablist" aria-label="AI governance panels">
        {TABS.map(({ id, label }, i) => (
          <button key={id} type="button" role="tab" id={`aig-tab-${id}`} aria-selected={tab === id} aria-controls={`aig-panel-${id}`}
                  tabIndex={tab === id ? 0 : -1} className="tab" onClick={() => setTab(id)}
                  onKeyDown={(e) => { // 21B: arrow keys move between panels, as on the run page
                    const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
                    if (!step) return;
                    e.preventDefault();
                    const next = TABS[(i + step + TABS.length) % TABS.length]!.id;
                    setTab(next);
                    document.getElementById(`aig-tab-${next}`)?.focus();
                  }}>{label}</button>
        ))}
      </div>
      <div role="tabpanel" id={`aig-panel-${tab}`} aria-labelledby={`aig-tab-${tab}`}>
        {tab === "exceptions" ? <ExceptionsPanel job={props.view.job_id} rows={props.view.summaries} /> :
         tab === "provenance" ? <ProvenancePanel job={props.view.job_id} /> :
         tab === "agents" ? <AgentActivityPanel job={props.view.job_id} /> :
         tab === "timeline" ? <TimelinePanel job={props.view.job_id} rows={props.view.summaries} /> :
         tab === "access" ? <AccessHistory view={props.view} /> : (
          <>
            <SummaryTable {...props} states={TAB_STATES[tab]} caption={`${TABS.find((t) => t.id === tab)!.label} by subject and model`}
                          empty="No subject and model appear in this review." />
            {tab !== "all" && (
              <>
                <h3 className="section-title">Evidence</h3>
                <EvidenceTable items={evidence.filter((e) => TAB_STATES[tab].includes(e.state))}
                               caption={`${TABS.find((t) => t.id === tab)!.label} evidence`}
                               empty={`No ${TAB_STATES[tab].map((s) => STATE_LABEL[s].toLowerCase()).join(" or ")} evidence in the records read. Whether that means "not observed" or "unknown" is in the state columns above.`} />
              </>
            )}
          </>
        )}
      </div>
    </>
  );
}

// ---- run review -----------------------------------------------------------------------------------------------

const VIEW_STATE_TEXT: Record<Exclude<AigovView["state"], "available">, string> = {
  not_run: "No AI governance review has been run for this investigation yet.",
  expired: "The run's data has expired under the retention policy; the review can no longer be shown or re-run. Recorded explanations are kept.",
  config_unset: "AI governance is not configured on this server: an approved site configuration with the model catalog and observation mapping is needed.",
};

function ReviewFacts({ view }: { view: PanelProps["view"] }) {
  const r = view.stored.review;
  return (
    <dl className="facts">
      <dt>Reviewed</dt><dd>{view.computed_at ? formatUtc(view.computed_at) : "unknown"}{view.computed_by && <> by {view.computed_by}</>}</dd>
      <dt>Period (UTC)</dt><dd>{formatUtc(r.interval.start)} to {formatUtc(r.interval.end)}</dd>
      <dt>Catalog</dt><dd><code>{r.catalog_version}</code></dd>
      <dt>Observation mapping</dt><dd><code>{r.observation_mapping}</code></dd>
      <dt>Sources read</dt>
      <dd>
        {view.stored.reads.length === 0 ? <span className="muted">No source of this run is declared in the observation mapping.</span> :
          <span className="chip-row">{view.stored.reads.map((s) => (
            <Chip key={s.source_id} tone={s.state === "complete" ? "ok" : "warn"}>
              {s.source_id}: {s.state === "complete" ? `complete, ${s.rows} rows` : `${s.state}${s.reason ? ` (${s.reason})` : ""}`}
            </Chip>))}</span>}
      </dd>
      <dt>References</dt>
      <dd><span className="chip-row">{view.stored.references.map((x) => (
        <Chip key={x.record} tone={x.state === "loaded" ? "ok" : x.state === "not_configured" ? "off" : "warn"}
              title={Object.entries(x.rejected).map(([k, v]) => `${k}: ${v}`).join(", ") || undefined}>
          {x.record}: {x.state.replace("_", " ")}{x.loaded !== null && x.state === "loaded" ? `, ${x.loaded} rows` : ""}
        </Chip>))}</span></dd>
      <dt>Rows in scope</dt>
      <dd className="tabular">{r.counts.rows_in_scope} ({r.counts.classified_rows} classified, {r.counts.unclassified_rows} not AI-related by the mapping, {r.counts.unresolved_rows} with unresolved identity)</dd>
    </dl>
  );
}

function RunReview({ job }: { job: string }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => aigov.view(job, s), [job]));
  const [fresh, setFresh] = useState<AigovView | null>(null);
  const [added, setAdded] = useState<Explanation[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ReturnType<typeof describeError> | null>(null);
  const [explaining, setExplaining] = useState<SummaryRow | null>(null);

  async function runNow() {
    setBusy(true);
    setError(null);
    try {
      setFresh(await aigov.run(job));
      setAdded([]);
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Result load={load} retry={retry}>
      {(loaded) => {
        const view = fresh ?? loaded;
        const explanations = [...view.explanations, ...added.filter((a) => !view.explanations.some((x) => x.explanation_id === a.explanation_id))];
        const canRun = view.state === "available" || view.state === "not_run";
        return (
          <section className="panel" aria-labelledby="aig-review">
            <div className="page-header">
              <h2 id="aig-review">Review of this investigation</h2>
              {canRun && (
                <button type="button" className="button button-primary" onClick={runNow} disabled={busy}>
                  {busy ? "Reading sources…" : view.state === "available" ? "Re-run review" : "Run review"}
                </button>
              )}
            </div>
            {error && <p className="error-text" role="alert"><ErrorText error={error} /></p>}
            {view.state !== "available" || !view.stored ? (
              <>
                <p className="notice notice-muted" role="status">{VIEW_STATE_TEXT[view.state as Exclude<AigovView["state"], "available">]} <code>{view.state}</code></p>
                {explanations.length > 0 && (<><h3>Recorded explanations</h3><ExplanationList items={explanations} /></>)}
              </>
            ) : (
              <>
                <ReviewFacts view={view as PanelProps["view"]} />
                {explaining && (
                  <ExplanationForm job={job} row={explaining} onCancel={() => setExplaining(null)}
                                   onSaved={(x) => { setAdded((a) => [...a, x]); setExplaining(null); }} />
                )}
                <ReviewPanels view={view as PanelProps["view"]} explanations={explanations} onExplain={setExplaining} />
              </>
            )}
          </section>
        );
      }}
    </Result>
  );
}

// ---- inventory and page ---------------------------------------------------------------------------------------

function Inventory() {
  const [load, retry] = useLoad(aigov.catalog);
  const columns: Column<CatalogEntry>[] = [
    { key: "model", header: "Model", value: (e) => e.model },
    { key: "version", header: "Version", value: (e) => e.version },
    { key: "id", header: "Catalog id", value: (e) => e.catalog_id, render: (e) => <code>{e.catalog_id}</code> },
    { key: "status", header: "Approval status (as recorded)", value: (e) => e.approval_status },
    { key: "hashes", header: "Hashes", value: (e) => e.sha256.length || null,
      render: (e) => e.sha256.length === 0 ? <span className="unknown">none listed</span>
        : <span className="chip-row">{e.sha256.map((h) => <code key={h} title={h}>{h.slice(0, 12)}…</code>)}</span> },
    { key: "repo", header: "Repository", value: (e) => e.repository },
    { key: "routes", header: "Gateway routes", value: (e) => e.routes.join(", ") || null },
    { key: "license", header: "License", value: (e) => e.license },
    { key: "authority", header: "Authority", value: (e) => e.authority },
  ];
  return (
    <section className="panel" aria-labelledby="aig-inventory">
      <h2 id="aig-inventory">Model inventory</h2>
      <Result load={load} retry={retry}>
        {(c: CatalogView) => c.state !== "available" ? (
          <p className="notice notice-muted" role="status">
            {c.state === "config_unset" ? "No approved model catalog is configured on this server." : "The configured catalog export cannot be read in full."}{" "}
            <code>{c.state}</code>{c.reference?.reason && <> <code>{c.reference.reason}</code></>}
          </p>
        ) : (
          <>
            <p className="hint">Approved catalog <code>{c.catalog_version}</code>, as the operator's export states it.</p>
            <DataTable caption="Model inventory" columns={columns} rows={c.entries} rowKey={(e) => e.catalog_id}
                       filterLabel="Filter models" initialSort={{ key: "model", dir: "ascending" }}
                       empty={<p>The catalog export has no entries.</p>} />
          </>
        )}
      </Result>
    </section>
  );
}

function RunPicker({ job, onPick }: { job: string | null; onPick: (job: string) => void }) {
  const [load, retry] = useLoad(api.investigations);
  const id = useId();
  return (
    <Result load={load} retry={retry}>
      {(runs: Investigation[]) => runs.length === 0 ? (
        <p className="muted">No investigations in your cases. <Link to="/investigations/new">Start a new investigation</Link> to review AI activity in its records.</p>
      ) : (
        <div className="field run-picker">
          <label htmlFor={id}>Investigation</label>
          <select id={id} value={job ?? ""} onChange={(e) => e.target.value && onPick(e.target.value)}>
            <option value="">Choose an investigation…</option>
            {runs.map((r) => (
              <option key={r.job_id} value={r.job_id}>
                {r.plan.subject_ids.join(", ")} · {r.plan.source_ids.join(", ")} · {formatUtc(r.created_at)}
              </option>
            ))}
          </select>
        </div>
      )}
    </Result>
  );
}

export function AiGovernance() {
  const [params, setParams] = useSearchParams();
  const job = params.get("job");
  return (
    <Page title="AI governance">
      <p className="lede">{NO_INFERENCE_COPY}</p>
      <ApproverPanel />
      <Inventory />
      <section className="panel" aria-labelledby="aig-run">
        <h2 id="aig-run">Run under review</h2>
        <RunPicker job={job} onPick={(j) => setParams({ job: j })} />
      </section>
      {job && <RunReview key={job} job={job} />}
    </Page>
  );
}
