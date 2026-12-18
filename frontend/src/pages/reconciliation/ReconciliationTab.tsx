// Reconciliation tab (09C) of the run page: per source, examined and omitted subject-days by cause, spend against
// limits, omitted periods and complete gaps, overlaps, unresolved identities and aggregate-versus-detailed
// differences; and a comparison with another run of the same case over an identical scope. Read-only: no source is
// contacted. Unknown stays unknown; a cause is never guessed.

import { useCallback, useState, type FormEvent } from "react";
import { api, describeError, type Investigation } from "../../api/client";
import {
  CompareRefused, reconciliation, type Comparison, type Difference, type OmittedPeriod, type RunReconciliation, type SourceSummary,
  type UnresolvedIdentities,
} from "../../api/reconciliation";
import { DataTable, type Column } from "../../components/DataTable";
import { Result, useLoad } from "../../components/Load";
import { Chip, ErrorText } from "../../components/ui";
import { formatUtc } from "../investigationForm";
import { causeText, countsText, KIND_TEXT } from "./model";

const NUM = new Intl.NumberFormat(undefined);
const n = (v: number | null | undefined, unknown = "unknown") =>
  v === null || v === undefined ? <span className="unknown">{unknown}</span> : <span className="tabular">{NUM.format(v)}</span>;
const known = (v: number | null) => (v === null ? "unknown" : NUM.format(v));
const word = (k: string) => k.replaceAll("_", " ");

function spend(spent: number | null, limit: number | null): string {
  return `${spent === null ? "unknown" : NUM.format(spent)} of ${limit === null ? "not set" : NUM.format(limit)}`;
}

const SOURCE_COLUMNS: Column<SourceSummary>[] = [
  { key: "source", header: "Source", value: (s) => s.source_id, render: (s) => <code>{s.source_id}</code> },
  { key: "days", header: "Subject-days", value: (s) => s.subject_days, numeric: true },
  { key: "examined", header: "Examined", value: (s) => s.examined, numeric: true },
  { key: "aggregate", header: "Examined by aggregate only", value: (s) => s.examined_by_aggregate, numeric: true },
  { key: "omitted", header: "Omitted", value: (s) => s.omitted, numeric: true },
  { key: "causes", header: "Omitted by cause", value: (s) => countsText(s.omitted_by_cause, causeText) },
  { key: "events", header: "Events (examined subject-days)", value: (s) => s.events_examined, numeric: true },
  { key: "rejected", header: "Rows rejected by the source", value: (s) => s.rows_rejected, render: (s) => n(s.rows_rejected, "not reported") },
  { key: "invalid", header: "Invalid rows", value: (s) => s.invalid_rows, numeric: true },
  { key: "queries", header: "Queries spent of limit", value: (s) => spend(s.queries_spent, s.queries_limit) },
  { key: "bytes", header: "Transfer bytes spent of limit", value: (s) => spend(s.transfer_bytes_spent, s.transfer_bytes_limit) },
];

function causeCell(p: OmittedPeriod) {
  const bySource = Object.entries(p.causes_by_source);
  return (
    <>
      {causeText(p.cause)}{p.code && <> <code>{p.code}</code></>}
      {p.source_id === null && bySource.length > 0 && p.cause === "mixed" && (
        <span className="chip-note"> ({bySource.map(([s, c]) => `${s}: ${causeText(c)}`).join("; ")})</span>
      )}
    </>
  );
}

const PERIOD_COLUMNS: Column<OmittedPeriod>[] = [
  { key: "source", header: "Source", value: (p) => p.source_id ?? "", render: (p) => (p.source_id ? <code>{p.source_id}</code> : "All sources (complete gap)") },
  { key: "from", header: "From (UTC)", value: (p) => p.start, render: (p) => <span className="nowrap">{formatUtc(p.start)}</span> },
  { key: "to", header: "To (UTC, exclusive)", value: (p) => p.end, render: (p) => <span className="nowrap">{formatUtc(p.end)}</span> },
  { key: "cause", header: "Cause", value: (p) => causeText(p.cause), render: causeCell },
  { key: "subjects", header: "Subjects", value: (p) => p.subject_refs.length,
    render: (p) => <span className="chip-row">{p.subject_refs.map((s) => <code key={s}>{s}</code>)}</span> },
];

function Identities({ u }: { u: UnresolvedIdentities }) {
  return (
    <>
      <p>
        Unresolved identities: {u.state === "not_applicable" ? "not applicable (the sources name subjects directly)"
          : u.state === "unknown" ? "unknown" : u.total === null ? "unknown" : NUM.format(u.total)}
        {Object.keys(u.by_reason).length > 0 && <> ({countsText(u.by_reason, word)})</>}
        {u.subjects_affected !== null && <>; subjects affected {NUM.format(u.subjects_affected)}</>}.
      </p>
      {u.sources.length > 0 && (
        <ul className="plain-list" aria-label="Identity resolution by source">
          {u.sources.map((s) => (
            <li key={s.source_id}>
              <code>{s.source_id}</code> {s.resolution === "direct" ? "names subjects directly" : s.resolution === "directory" ? "resolved through the identity directory" : "resolution unknown"}
              {": "}{s.state === "available" ? "checked" : s.state === "unknown" ? "unknown" : "not applicable"}
              {s.reason && <> <code>{s.reason}</code></>}
              {Object.keys(s.excluded_aliases).length > 0 && <>; aliases excluded: {countsText(s.excluded_aliases, word)}</>}
              {Object.keys(s.subject_shortages).length > 0 && <>; subject periods without a usable alias: {countsText(s.subject_shortages, word)}</>}
            </li>
          ))}
        </ul>
      )}
      {Object.keys(u.row_attribution).length > 0 && (
        <p className="hint">Subject-days marked by rows without a subject or outside the approved subjects: {countsText(u.row_attribution, word)}.</p>
      )}
    </>
  );
}

function RunBody({ r }: { r: RunReconciliation }) {
  if (r.coverage_state === "expired")
    return (
      <>
        <p className="notice notice-muted" role="status">The run's coverage records have expired; omitted periods are unknown.</p>
        <Identities u={r.unresolved_identities} />
      </>
    );
  return (
    <>
      <p>
        {`${known(r.omitted_subject_days)} of ${NUM.format(r.subject_days)} subject-days omitted; ${known(r.complete_gap_subject_days)} examined `
          + `by no source. Analysis mode ${r.analysis_mode}, run ${r.state}.`}
      </p>
      {r.needs_acknowledgement && (
        <p className="notice" role="status">
          Omitted periods, unresolved identities or unknown coverage: report sign-off asks you to acknowledge them.
        </p>
      )}
      <DataTable caption="Reconciliation by source" columns={SOURCE_COLUMNS} rows={r.sources} rowKey={(s) => s.source_id}
                 empty={<p>No source is reported.</p>} />
      <h3>Omitted periods</h3>
      <DataTable caption="Omitted periods" columns={PERIOD_COLUMNS} rows={r.omitted_periods}
                 rowKey={(p) => `${p.source_id ?? "*"}|${p.start}|${p.cause}`} empty={<p>No period was omitted.</p>} />
      <h3>Overlaps and identities</h3>
      <p>
        Subject-days examined by two or more sources: {NUM.format(r.overlaps.subject_days_multi_source)}
        {Object.keys(r.overlaps.by_sources).length > 0 && <> ({countsText(r.overlaps.by_sources)})</>}.
      </p>
      <Identities u={r.unresolved_identities} />
      <h3>Aggregate counts against detailed scans</h3>
      <p className="hint">{NUM.format(r.aggregate_vs_detailed_compared)} windows had both an aggregate count and a detailed scan in this run.</p>
      {r.aggregate_vs_detailed.length > 0 && (
        <table className="data-table compact" aria-label="Aggregate against detailed differences">
          <thead><tr><th scope="col">Source</th><th scope="col">From (UTC)</th><th scope="col" className="num">Aggregate rows</th>
            <th scope="col" className="num">Detailed events</th><th scope="col">Cause</th></tr></thead>
          <tbody>
            {r.aggregate_vs_detailed.map((d) => (
              <tr key={`${d.source_id}|${d.start}`}>
                <td><code>{d.source_id}</code></td><td className="nowrap">{formatUtc(d.start)}</td>
                <td className="num tabular">{NUM.format(d.aggregate_rows)}</td>
                <td className="num">{d.detailed_events === null ? <span className="unknown">unknown</span> : <>{d.detailed_complete ? "" : "at least "}{NUM.format(d.detailed_events)}</>}</td>
                <td>{causeText(d.cause)}{d.code && <> <code>{d.code}</code></>}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  );
}

// Comparison -------------------------------------------------------------------------------------------------

function cell(c: Difference["a"]): string {
  if (c.state === "examined") return `${c.events === null || c.events === undefined ? "unknown" : c.events} events${c.examined_by ? ` (${c.examined_by})` : ""}`;
  return `${word(c.state)}${c.cause ? `: ${causeText(c.cause)}` : ""}`;
}

const DIFF_COLUMNS: Column<Difference>[] = [
  { key: "source", header: "Source", value: (d) => d.source_id, render: (d) => <code>{d.source_id}</code> },
  { key: "subject", header: "Subject", value: (d) => d.subject_ref, render: (d) => <code>{d.subject_ref}</code> },
  { key: "day", header: "Day (UTC)", value: (d) => d.start, render: (d) => <span className="nowrap">{d.start.slice(0, 10)}</span> },
  { key: "kind", header: "Difference", value: (d) => KIND_TEXT[d.kind] ?? d.kind },
  { key: "cause", header: "Cause", value: (d) => causeText(d.cause) },
  { key: "a", header: "This run", value: (d) => cell(d.a) },
  { key: "b", header: "Other run", value: (d) => cell(d.b) },
  { key: "delta", header: "Events, other minus this", value: (d) => d.delta ?? null, render: (d) => n(d.delta, "not comparable") },
];

function refusalText(e: CompareRefused): string[] {
  const head = e.code === "scope_mismatch" ? "These runs cannot be compared: their approved scope differs."
    : e.code === "different_cases" ? "These runs cannot be compared: they belong to different cases."
    : e.code === "run_data_expired" ? "These runs cannot be compared: the data of one of them has expired."
    : `These runs cannot be compared (${e.code}).`;
  const lines = e.differences.map((d) => {
    if (d.field === "subject_ids") return `Subjects differ: ${d.only_in_a} only in this run, ${d.only_in_b} only in the other run.`;
    if (d.field === "source_ids") return `Sources differ: ${(d.a as string[]).join(", ")} here, ${(d.b as string[]).join(", ")} in the other run.`;
    if (d.field === "interval") {
      const a = d.a as { start: string; end: string }, b = d.b as { start: string; end: string };
      return `Intervals differ: ${formatUtc(a.start)} to ${formatUtc(a.end)} here, ${formatUtc(b.start)} to ${formatUtc(b.end)} in the other run.`;
    }
    if (d.field === "coverage") return `Expired: this run ${d.a_expired ? "yes" : "no"}, other run ${d.b_expired ? "yes" : "no"}.`;
    return `Differs: ${String(d.field)}.`;
  });
  return [head, ...lines];
}

function CompareBody({ c }: { c: Comparison }) {
  return (
    <>
      <p>
        {NUM.format(c.compared)} subject-days compared, {NUM.format(c.matched)} matched. This run {c.a.analysis_mode} ({c.a.state}),
        other run {c.b.analysis_mode} ({c.b.state}).
      </p>
      <p className="hint">
        By kind: {countsText(c.by_kind, (k) => KIND_TEXT[k] ?? k)}. By cause: {countsText(c.by_cause, causeText)}.
        Omitted periods: this run {c.omitted_periods_a.length}, other run {c.omitted_periods_b.length}.
      </p>
      <table className="data-table compact" aria-label="Comparison by source">
        <thead><tr><th scope="col">Source</th><th scope="col" className="num">Compared</th><th scope="col" className="num">Matched</th>
          <th scope="col" className="num">Differences</th><th scope="col">By cause</th>
          <th scope="col" className="num">Events here (both examined)</th><th scope="col" className="num">Events there (both examined)</th></tr></thead>
        <tbody>
          {c.sources.map((s) => (
            <tr key={s.source_id}>
              <td><code>{s.source_id}</code></td><td className="num">{s.compared}</td><td className="num">{s.matched}</td>
              <td className="num">{s.differences}</td><td>{countsText(s.by_cause, causeText)}</td>
              <td className="num">{s.events_a}</td><td className="num">{s.events_b}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <DataTable caption="Differences" columns={DIFF_COLUMNS} rows={c.differences}
                 rowKey={(d) => `${d.source_id}|${d.subject_ref}|${d.start}`} empty={<p>No difference between the two runs.</p>} />
      {c.truncated && <p className="hint">Showing the first {c.differences.length} of {c.differences_total} differences.</p>}
    </>
  );
}

function CompareRuns({ run }: { run: Investigation }) {
  const [runs, retryRuns] = useLoad(api.investigations);
  const [other, setOther] = useState("");
  const [state, setState] = useState<{ busy: boolean; result?: Comparison; refused?: CompareRefused; failure?: ReturnType<typeof describeError> }>({ busy: false });
  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!other) return;
    setState({ busy: true });
    try {
      setState({ busy: false, result: await reconciliation.compare(run.job_id, other, 500) });
    } catch (err) {
      if (err instanceof CompareRefused && err.status === 409) setState({ busy: false, refused: err });
      else setState({ busy: false, failure: describeError(err) });
    }
  }
  return (
    <section className="panel" aria-labelledby="rc-compare">
      <h2 id="rc-compare">Compare with another run</h2>
      <p className="hint">
        Another run of this case over the same subjects, sources and interval (for example survey against exhaustive).
        Budgets and analysis depth may differ.
      </p>
      <Result load={runs} retry={retryRuns}>
        {(all) => {
          const others = all.filter((r) => r.case_id === run.case_id && r.job_id !== run.job_id);
          if (others.length === 0) return <p className="muted">No other run in this case to compare with.</p>;
          return (
            <form className="inline-form" onSubmit={submit}>
              <label htmlFor="rc-other">Run to compare</label>
              <select id="rc-other" value={other} onChange={(e) => { setOther(e.target.value); setState({ busy: false }); }}>
                <option value="">Choose a run…</option>
                {others.map((r) => (
                  <option key={r.job_id} value={r.job_id}>
                    {r.plan.purpose} · {r.plan.analysis_mode} · {r.state} · {formatUtc(r.created_at)}
                  </option>
                ))}
              </select>
              <button type="submit" className="button" disabled={!other || state.busy}>{state.busy ? "Comparing…" : "Compare"}</button>
            </form>
          );
        }}
      </Result>
      {state.refused && (
        <div className="notice notice-muted" role="status">
          {refusalText(state.refused).map((l) => <p key={l}>{l}</p>)}
          <p><Chip tone="off">{state.refused.code}</Chip></p>
        </div>
      )}
      {state.failure && <p className="error-text" role="alert"><ErrorText error={state.failure} /></p>}
      {state.result && <CompareBody c={state.result} />}
    </section>
  );
}

export function ReconciliationTab({ run }: { run: Investigation }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => reconciliation.run(run.job_id, s), [run.job_id]));
  return (
    <>
      <section className="panel" aria-labelledby="rc-run">
        <h2 id="rc-run">Reconciliation of this run</h2>
        <p className="hint">
          From the run's stored counts; no source is contacted. A subject-day is examined only when committed windows cover
          the whole day for that subject; otherwise it is omitted with a cause. "Unknown" means the record does not
          determine one. Method: docs/validation/reconciliation.md.
        </p>
        <Result load={load} retry={retry}>{(r) => <RunBody r={r} />}</Result>
      </section>
      <CompareRuns run={run} />
    </>
  );
}
