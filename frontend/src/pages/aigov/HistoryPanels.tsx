// AI governance history (12C): exceptions over time, catalog provenance changes, agent tool activity and the AI
// activity timeline of one subject x model. Context beside the evidence only: nothing here changes a state cell.
// Tool names and other record text render as plain text.

import { useCallback, useId, useState, type FormEvent } from "react";
import {
  aigov, type AgentActivityView, type AgentRollup, type AigovException, type ExceptionStatus, type HistoryView,
  type ProvenanceChange, type Stage, type SummaryRow, type TimelineEntry, type TimelineView, type ToolActivity,
} from "../../api/aigov";
import { describeError } from "../../api/client";
import { DataTable, type Column } from "../../components/DataTable";
import { Result, useLoad } from "../../components/Load";
import { Chip, ErrorText } from "../../components/ui";
import { formatUtc } from "../investigationForm";
import { basisText, modelText, STATE_LABEL, VALUE_LABEL } from "./model";

const NOT_AVAILABLE: Record<string, string> = {
  not_run: "No AI governance review has been run for this investigation yet.",
  expired: "The run's data has expired; only durable records (exceptions, explanations) remain.",
  config_unset: "AI governance is not configured on this server.",
  not_computed: "This review was stored before agent activity was recorded. Re-run the review to see it.",
};

function Unavailable({ state }: { state: string }) {
  return <p className="notice notice-muted" role="status">{NOT_AVAILABLE[state] ?? state} <code>{state}</code></p>;
}

// ---- exceptions -------------------------------------------------------------------------------------------------

export const STATUS_TEXT: Record<ExceptionStatus, string> = {
  requested: "Awaiting approval",
  refused: "Refused",
  withdrawn: "Withdrawn",
  not_yet_effective: "Approved, not yet effective",
  in_effect: "Approved, in effect",
  expired: "Approved, expired",
};
const STATUS_TONE: Record<ExceptionStatus, "ok" | "warn" | "off" | "danger"> = {
  requested: "warn", refused: "off", withdrawn: "off", not_yet_effective: "off", in_effect: "ok", expired: "warn",
};

function ExceptionForm({ job, rows, onSaved }: { job: string; rows: SummaryRow[]; onSaved: (x: AigovException) => void }) {
  const id = useId();
  const [pair, setPair] = useState(rows[0] ? `${rows[0].summary.subject_id}|${rows[0].model_key}` : "");
  const [reference, setReference] = useState("");
  const [reason, setReason] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [touched, setTouched] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ReturnType<typeof describeError> | null>(null);
  const missing = !pair || !reference.trim() || !reason.trim() || !from;

  async function submit(e: FormEvent) {
    e.preventDefault();
    setTouched(true);
    if (missing) return;
    const [subject_id, model_key] = pair.split(/\|(.*)/s, 2) as [string, string];
    setBusy(true);
    setError(null);
    try {
      onSaved(await aigov.requestException(job, {
        subject_id, model_key, reference: reference.trim(), reason: reason.trim(),
        effective_from: new Date(`${from}T00:00:00Z`).toISOString(),
        effective_to: to ? new Date(`${to}T00:00:00Z`).toISOString() : null,
      }));
      setReference(""); setReason(""); setFrom(""); setTo(""); setTouched(false);
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="form panel" onSubmit={submit} aria-labelledby={`${id}-t`}>
      <h3 id={`${id}-t`}>Request an exception</h3>
      <p className="hint">An approver (a different person) decides. Exceptions sit beside the evidence and never change a state.</p>
      <div className="form-grid">
        <div className="field">
          <label htmlFor={`${id}-p`}>Subject and model</label>
          <select id={`${id}-p`} value={pair} onChange={(e) => setPair(e.target.value)}>
            {rows.map((r) => (
              <option key={`${r.summary.subject_id}|${r.model_key}`} value={`${r.summary.subject_id}|${r.model_key}`}>
                {r.summary.subject_id} · {modelText(r.summary.model)}
              </option>
            ))}
          </select>
        </div>
        <div className="field">
          <label htmlFor={`${id}-r`}>Exception reference</label>
          <input id={`${id}-r`} value={reference} maxLength={200} onChange={(e) => setReference(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor={`${id}-f`}>Effective from (UTC date)</label>
          <input id={`${id}-f`} type="date" value={from} onChange={(e) => setFrom(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor={`${id}-u`}>Effective until (UTC date, optional)</label>
          <input id={`${id}-u`} type="date" value={to} onChange={(e) => setTo(e.target.value)} />
        </div>
        <div className="field field-wide">
          <label htmlFor={`${id}-n`}>Reason</label>
          <textarea id={`${id}-n`} rows={2} maxLength={2000} value={reason} onChange={(e) => setReason(e.target.value)} />
        </div>
      </div>
      {touched && missing && <p className="field-error" role="alert">Give the subject and model, reference, reason and start date.</p>}
      {error && <p className="error-text" role="alert"><ErrorText error={error} /></p>}
      <div className="form-actions">
        <button type="submit" className="button button-primary" disabled={busy || rows.length === 0}>
          {busy ? "Saving…" : "Request exception"}
        </button>
      </div>
    </form>
  );
}

function ExceptionTable({ items }: { items: AigovException[] }) {
  const columns: Column<AigovException>[] = [
    { key: "subject", header: "Subject", value: (x) => x.subject_id },
    { key: "model", header: "Model", value: (x) => modelText(x.model) },
    { key: "reference", header: "Reference", value: (x) => x.reference, render: (x) => <code>{x.reference}</code> },
    { key: "from", header: "Effective from (UTC)", value: (x) => x.effective_from, render: (x) => formatUtc(x.effective_from) },
    { key: "to", header: "Effective until (UTC)", value: (x) => x.effective_to,
      render: (x) => x.effective_to ? formatUtc(x.effective_to) : <span className="muted">no end stated</span> },
    { key: "status", header: "Status", value: (x) => x.status,
      render: (x) => <span data-status={x.status}><Chip tone={STATUS_TONE[x.status]}>{STATUS_TEXT[x.status]}</Chip></span> },
    { key: "run", header: "Overlaps this run", value: (x) => (x.overlaps_run === null ? null : x.overlaps_run ? "yes" : "no") },
    { key: "reason", header: "Reason", value: (x) => x.reason },
    { key: "who", header: "Requested / decided", value: (x) => x.requested_by,
      render: (x) => <>{x.requested_by}{x.decided_by && <> / {x.decided_by}</>}{x.decision_note && <span className="chip-note"> {x.decision_note}</span>}</> },
  ];
  return <DataTable caption="Exceptions" columns={columns} rows={items} rowKey={(x) => x.exception_id}
                    initialSort={{ key: "from", dir: "ascending" }} filterLabel="Filter exceptions"
                    empty={<p>No exception has been requested in this case.</p>} />;
}

export function ExceptionsPanel({ job, rows }: { job: string; rows: SummaryRow[] }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => aigov.history(job, s), [job]));
  const [added, setAdded] = useState<AigovException[]>([]);
  return (
    <Result load={load} retry={retry}>
      {(h: HistoryView) => {
        const items = [...h.exceptions, ...added.filter((a) => !h.exceptions.some((x) => x.exception_id === a.exception_id))];
        return (
          <>
            <p className="hint">{h.statement}</p>
            <ExceptionTable items={items} />
            {h.state === "available" && <ExceptionForm job={job} rows={rows} onSaved={(x) => setAdded((a) => [...a, x])} />}
          </>
        );
      }}
    </Result>
  );
}

// ---- provenance changes -----------------------------------------------------------------------------------------

const FIELD_TEXT: Record<ProvenanceChange["field"], string> = {
  entry: "Catalog entry", sha256: "Artifact hashes", repository: "Source repository", license: "License",
  approval_status: "Approval status", model: "Model name", version: "Version", routes: "Gateway routes", authority: "Authority",
};

export function ProvenancePanel({ job }: { job: string }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => aigov.history(job, s), [job]));
  const columns: Column<ProvenanceChange>[] = [
    { key: "when", header: "First loaded (UTC)", value: (c) => c.to_loaded_at, render: (c) => formatUtc(c.to_loaded_at) },
    { key: "id", header: "Catalog id", value: (c) => c.catalog_id, render: (c) => <code>{c.catalog_id}</code> },
    { key: "field", header: "Changed", value: (c) => FIELD_TEXT[c.field] },
    { key: "before", header: "Before", value: (c) => c.before, render: (c) => c.before ?? <span className="muted">none</span> },
    { key: "after", header: "After", value: (c) => c.after, render: (c) => c.after ?? <span className="muted">none</span> },
    { key: "versions", header: "Catalog versions", value: (c) => `${c.from_version} → ${c.to_version}` },
  ];
  return (
    <Result load={load} retry={retry}>
      {(h: HistoryView) => h.provenance.state === "no_review" ? <Unavailable state={h.state} /> :
        h.provenance.state === "not_recorded" ? (
          <p className="notice notice-muted" role="status">This review was stored before catalog snapshots were recorded. Re-run the review. <code>not_recorded</code></p>
        ) : (
          <>
            <p className="hint">Changes to the catalog entries this review matched, between catalog contents ARGUS loaded. Dates are when ARGUS first loaded each content, not when the operator changed it. Evidence states are not affected.</p>
            <DataTable caption="Provenance changes" columns={columns} rows={h.provenance.changes}
                       rowKey={(c) => `${c.to_digest}|${c.catalog_id}|${c.field}`} initialSort={{ key: "when", dir: "ascending" }}
                       empty={<p>No change between the {h.provenance.snapshots.length} catalog snapshot(s) loaded for these models.</p>} />
          </>
        )}
    </Result>
  );
}

// ---- agent tool activity ----------------------------------------------------------------------------------------

const KIND_TEXT: Record<string, string> = { user: "User", service: "Service account", delegated_agent: "Delegated agent", unresolved: "Unresolved" };

export function AgentActivityPanel({ job }: { job: string }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => aigov.agentActivity(job, s), [job]));
  const agentCols: Column<AgentRollup>[] = [
    { key: "subject", header: "Identity", value: (a) => a.subject_id, render: (a) => a.subject_id ?? <Chip tone="warn">Unresolved</Chip> },
    { key: "kind", header: "Kind", value: (a) => KIND_TEXT[a.identity_kind] ?? a.identity_kind },
    { key: "for", header: "Acting for", value: (a) => a.on_behalf_of.join(", ") || null },
    { key: "cats", header: "Tool categories (records)", value: (a) => a.categories.map((c) => c.tool_category).join(" "),
      render: (a) => <span className="chip-row">{a.categories.map((c) => <Chip key={c.tool_category} tone="off">{c.tool_category}: {c.record_count}</Chip>)}</span> },
    { key: "n", header: "Records", numeric: true, value: (a) => a.record_count },
    { key: "first", header: "First (UTC)", value: (a) => a.first_seen, render: (a) => formatUtc(a.first_seen) },
    { key: "last", header: "Last (UTC)", value: (a) => a.last_seen, render: (a) => formatUtc(a.last_seen) },
  ];
  const itemCols: Column<ToolActivity>[] = [
    { key: "subject", header: "Identity", value: (i) => i.subject_id },
    { key: "cat", header: "Tool category", value: (i) => i.tool_category },
    { key: "tool", header: "Tool (as recorded)", value: (i) => i.tool,
      render: (i) => i.tool === null ? <span className="muted">not named</span> : <code>{i.tool}{i.tool_truncated && "…"}</code> },
    { key: "n", header: "Records", numeric: true, value: (i) => i.record_count },
    { key: "first", header: "First (UTC)", value: (i) => i.first_seen, render: (i) => formatUtc(i.first_seen) },
    { key: "last", header: "Last (UTC)", value: (i) => i.last_seen, render: (i) => formatUtc(i.last_seen) },
    { key: "refs", header: "References", numeric: true, value: (i) => i.provenance.refs.length,
      render: (i) => <>{i.provenance.refs.length}{i.provenance.refs_truncated && " (more not kept)"}</> },
  ];
  return (
    <Result load={load} retry={retry}>
      {(v: AgentActivityView) => v.state !== "available" || !v.activity ? <Unavailable state={v.state} /> : (
        <>
          <p className="hint">{v.statement}</p>
          {!v.activity.rules_configured && <p className="notice notice-muted" role="status">No tool rules are configured in the observation mapping.</p>}
          <p className="tabular">
            Sources: {v.reads.length === 0 ? <span className="muted">no agent-session source of this run was read</span> :
              v.reads.map((r) => <Chip key={r.source_id} tone={r.state === "complete" ? "ok" : "warn"}>{r.source_id}: {r.state}</Chip>)}
            {" "}· {v.activity.tool_rows} of {v.activity.rows_in_scope} agent-session records matched a tool rule
          </p>
          <DataTable caption="Agent tool activity by identity" columns={agentCols} rows={v.activity.agents}
                     rowKey={(a) => `${a.subject_id}|${a.identity_kind}`} initialSort={{ key: "subject", dir: "ascending" }}
                     empty={<p>No tool invocation in the agent-session records read.</p>} />
          <h3 className="section-title">Tool invocations</h3>
          <DataTable caption="Tool invocations" columns={itemCols} rows={v.activity.items}
                     rowKey={(i) => JSON.stringify([i.subject_id, i.identity_kind, i.on_behalf_of, i.tool_category, i.tool, i.provenance.source_id, i.provenance.rule_id])}
                     empty={<p>No tool invocation in the agent-session records read.</p>} />
        </>
      )}
    </Result>
  );
}

// ---- AI timeline ------------------------------------------------------------------------------------------------

const STAGES: Stage[] = ["transferred", "present", "executed", "remotely_invoked"];
const ORDER_TEXT: Record<string, string> = {
  listed_order: "The first records of each observed stage appear in the listed order.",
  differs_from_listed_order: "The first records of the observed stages appear in a different order from the list.",
  one_stage: "Only one stage has records.",
  no_stage_observed: "No stage has records.",
};

function TimelineBody({ v }: { v: TimelineView }) {
  if (v.state !== "available" || !v.timeline) return <Unavailable state={v.state} />;
  const t = v.timeline;
  const cols: Column<TimelineEntry>[] = [
    { key: "at", header: "From (UTC)", value: (e) => e.at, render: (e) => formatUtc(e.at) },
    { key: "until", header: "Until (UTC)", value: (e) => e.until, render: (e) => formatUtc(e.until) },
    { key: "stage", header: "Stage", value: (e) => STATE_LABEL[e.stage] },
    { key: "source", header: "Source and rule", value: (e) => e.source_id,
      render: (e) => <span className="chip-row"><code>{e.source_id}</code><code>{e.rule_id}</code></span> },
    { key: "n", header: "Records", numeric: true, value: (e) => e.record_count },
    { key: "refs", header: "References", numeric: true, value: (e) => e.refs.length },
  ];
  return (
    <>
      <p className="hint">{t.statement}</p>
      <ol className="plain-list" aria-label="Stages in listed order">
        {t.stages.map((s) => (
          <li key={s.stage} data-stage={s.stage} data-value={s.value}>
            <strong>{STATE_LABEL[s.stage]}</strong>: {VALUE_LABEL[s.value]}
            {s.first_seen ? <> · {formatUtc(s.first_seen)}{s.last_seen && s.last_seen !== s.first_seen && <> to {formatUtc(s.last_seen)}</>}</>
              : <span className="chip-note"> {basisText(s.basis)}</span>}
          </li>
        ))}
      </ol>
      <p role="status">{ORDER_TEXT[t.order_note]}{t.order.length > 1 && <> Record order: {t.order.map((s) => STATE_LABEL[s]).join(", ")}.</>}</p>
      {t.gaps.length > 0 && (
        <p className="notice notice-muted">Gaps: {t.gaps.map((g) => `${STATE_LABEL[g.stage]} ${VALUE_LABEL[g.value].toLowerCase()}`).join("; ")}.</p>
      )}
      <DataTable caption="AI activity timeline" columns={cols} rows={t.entries} initialSort={{ key: "at", dir: "ascending" }}
                 rowKey={(e) => JSON.stringify([e.stage, e.at, e.until, e.source_id, e.rule_id, e.identity_kind, e.device_ref, e.runtime])}
                 empty={<p>No records for this subject and model in the run.</p>} />
      <dl className="facts">
        <dt>Authorized</dt><dd>{VALUE_LABEL[t.authorized]}{t.grants.length > 0 && <> · {t.grants.map((g) => `${formatUtc(g.effective.start)} to ${formatUtc(g.effective.end)}`).join("; ")}</>}</dd>
        <dt>Exceptions</dt><dd>{v.exceptions.length === 0 ? "none" : v.exceptions.map((x) => `${x.reference} (${STATUS_TEXT[x.status]})`).join("; ")}</dd>
        <dt>Correlation links</dt>
        <dd>{v.correlation?.state !== "available" ? "correlation module unavailable" :
          v.correlation.links.length === 0 ? "none stored for these records" :
          `${v.correlation.links.length} stored link(s): ` + v.correlation.links.map((l) => `${formatUtc(l.earlier.at)} → ${formatUtc(l.later.at)} (${l.link.order})`).join("; ")}</dd>
        <dt>Daily summaries</dt>
        <dd>{v.summaries?.state !== "available" ? "correlation module unavailable" :
          v.summaries.items.length === 0 ? "none stored for these days" :
          v.summaries.items.map((s) => `${formatUtc(s.period.start)}: ${s.complete ? `${s.events ?? "unknown"} events` : "incomplete"}`).join("; ")}</dd>
      </dl>
    </>
  );
}

function TimelineLoad({ job, row }: { job: string; row: SummaryRow }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => aigov.timeline(job, row.summary.subject_id, row.model_key, s),
                                            [job, row.summary.subject_id, row.model_key]));
  return <Result load={load} retry={retry}>{(v: TimelineView) => <TimelineBody v={v} />}</Result>;
}

export function TimelinePanel({ job, rows }: { job: string; rows: SummaryRow[] }) {
  const id = useId();
  const [pick, setPick] = useState(0);
  if (rows.length === 0) return <p>No subject and model appear in this review.</p>;
  const row = rows[Math.min(pick, rows.length - 1)]!;
  return (
    <>
      <div className="field run-picker">
        <label htmlFor={id}>Subject and model</label>
        <select id={id} value={pick} onChange={(e) => setPick(Number(e.target.value))}>
          {rows.map((r, i) => <option key={`${r.summary.subject_id}|${r.model_key}`} value={i}>{r.summary.subject_id} · {modelText(r.summary.model)}</option>)}
        </select>
      </div>
      <p className="hint">Stages listed: {STAGES.map((s) => STATE_LABEL[s]).join(", ")}.</p>
      <TimelineLoad key={`${row.summary.subject_id}|${row.model_key}`} job={job} row={row} />
    </>
  );
}
