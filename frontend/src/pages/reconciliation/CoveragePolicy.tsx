// Coverage policy of a run (08B) on the run page: the server's label (exhaustive only when the server says so,
// otherwise partial with its reasons in words and codes), the stage accounting with unknown denominators kept
// unknown, machine processing and model review counted apart, and the exploration sample outside ranked periods.

import { useCan } from "../../auth";
import { useCallback, useState } from "react";
import { ApiError, describeError } from "../../api/client";
import { reconciliation, type CoverageReport, type ExplorationView, type StageAccount } from "../../api/reconciliation";
import { DataTable, type Column } from "../../components/DataTable";
import { Result, useLoad, type Load } from "../../components/Load";
import { Chip, ErrorText } from "../../components/ui";
import { formatUtc } from "../investigationForm";
import { countsText, REVIEW_STATE_TEXT, reasonText, STAGE_STATE_TEXT, stageText } from "./model";

const NUM = new Intl.NumberFormat(undefined);
const n = (v: number | null | undefined) => (v === null || v === undefined ? <span className="unknown">unknown</span> : <span className="tabular">{NUM.format(v)}</span>);

/** Why the report cannot be shown, in words; null for other errors (shown with their code). */
function unavailableText(err: unknown, what: string): string | null {
  if (!(err instanceof ApiError)) return null;
  if (err.status === 424) return `The discovery module is not available on this server, so ${what} cannot be reported.`;
  if (err.status === 404) return `This server does not report ${what} for this run.`;
  return null;
}

/** The label as a run fact; nothing while loading or when the report is unavailable (the Coverage tab says why). */
export function CoverageLabelFact({ load }: { load: Load<CoverageReport> }) {
  if (load.state !== "ok") return null;
  const r = load.value;
  return (
    <>
      <dt>Coverage label</dt>
      <dd>
        <span className="chip-row">
          {r.label === "exhaustive" ? <Chip tone="ok">Exhaustive</Chip> : <Chip tone="warn">Partial</Chip>}
          <span className="chip-note">
            policy {r.policy.requested}{r.policy_recorded ? "" : ", not yet recorded"}
            {r.label !== "exhaustive" && `; ${r.reasons.length} ${r.reasons.length === 1 ? "reason" : "reasons"} under Coverage by day`}
          </span>
        </span>
      </dd>
    </>
  );
}

const STAGE_COLUMNS: Column<StageAccount>[] = [
  { key: "stage", header: "Stage", value: (s) => stageText(s.stage) },
  { key: "kind", header: "Counted as", value: (s) => (s.kind === "review" ? "model review" : "machine processing") },
  { key: "state", header: "State", value: (s) => STAGE_STATE_TEXT[s.state] ?? s.state,
    render: (s) => <>{STAGE_STATE_TEXT[s.state] ?? s.state}{!s.declared && s.state !== "not_declared" && <span className="chip-note"> (not declared)</span>}</> },
  { key: "unit", header: "Unit", value: (s) => s.unit.replaceAll("_", " ") },
  { key: "eligible", header: "Eligible", value: (s) => s.eligible, render: (s) => n(s.eligible) },
  { key: "processed", header: "Processed", value: (s) => s.processed, numeric: true },
  { key: "sampled", header: "Sampled", value: (s) => s.sampled,
    render: (s) => s.sampled === null ? <span className="muted">no sampling</span>
      : <>{n(s.sampled)}{s.sampling && <span className="chip-note"> ({s.sampling.method}, seed {s.sampling.seed ?? "not recorded"})</span>}</> },
  { key: "skipped", header: "Skipped by reason", value: (s) => countsText(s.skipped),
    render: (s) => <>{countsText(s.skipped)}{s.truncated && <> <Chip tone="warn">truncated</Chip></>}</> },
  { key: "reason", header: "Code", value: (s) => s.reason, render: (s) => (s.reason ? <code>{s.reason}</code> : <span className="muted">none</span>) },
];

export function CoveragePolicyPanel({ load, retry }: { load: Load<CoverageReport>; retry: () => void }) {
  if (load.state === "error") {
    const words = unavailableText(load.error, "the coverage policy");
    return (
      <section className="panel" aria-label="Coverage policy">
        <h2>Coverage policy</h2>
        {words ? <p className="notice notice-muted" role="status">{words} <code>{describeError(load.error).code}</code></p>
          : <p className="error-text" role="alert"><ErrorText error={describeError(load.error)} />{" "}
              <button type="button" className="link-button" onClick={retry}>Retry</button></p>}
      </section>
    );
  }
  return (
    <section className="panel" aria-label="Coverage policy">
      <h2>Coverage policy</h2>
      <Result load={load} retry={retry}>{(r) => <PolicyBody r={r} />}</Result>
    </section>
  );
}

function PolicyBody({ r }: { r: CoverageReport }) {
  const m = r.machine;
  return (
    <>
      <p className="chip-row">
        {r.label === "exhaustive" ? <Chip tone="ok">Exhaustive</Chip> : <Chip tone="warn">Partial</Chip>}
        <span className="chip-note">
          Requested policy <strong>{r.policy.requested}</strong> (version <code>{r.policy.version}</code>
          {r.policy_recorded ? "" : ", not yet recorded"}); run {r.job_state}.
        </span>
      </p>
      <p className="hint">
        A run is exhaustive only when it ran under the exhaustive policy, completed, and every declared machine stage
        processed all accessible units. The requested policy is not a statement about the result.
      </p>
      {r.reasons.length > 0 && (
        <>
          <h3>Why partial</h3>
          <ul className="plain-list" aria-label="Why partial">
            {r.reasons.map((x) => <li key={x}>{reasonText(x)} <code>{x}</code></li>)}
          </ul>
        </>
      )}
      <DataTable caption="Stage accounting" columns={STAGE_COLUMNS} rows={r.stages} rowKey={(s) => s.stage}
                 empty={<p>No stage is reported.</p>} />
      <h3>Machine processing</h3>
      <dl className="facts">
        <dt>Events eligible</dt><dd>{n(m.events_eligible)}</dd>
        <dt>Events processed in detail</dt><dd>{n(m.events_processed)}</dd>
        <dt>Events counted by source aggregates only</dt><dd>{n(m.events_counted_by_aggregate)} <span className="chip-note">counted by source aggregates only, never normalized</span></dd>
        <dt>Subject-days eligible</dt><dd>{n(m.subject_days_eligible)}</dd>
        <dt>Subject-days processed</dt><dd>{n(m.subject_days_processed)}</dd>
      </dl>
      <table className="data-table compact" aria-label="Model review (counted apart from machine processing)">
        <caption>Model review (counted apart from machine processing)</caption>
        <thead><tr><th scope="col">Windows</th><th scope="col" className="num">Eligible for review</th><th scope="col" className="num">Reviewed</th>
          <th scope="col">Not complete</th><th scope="col" className="num">Events shown to the model</th></tr></thead>
        <tbody>
          {r.model_review.length === 0 && <tr><td colSpan={5} className="muted">No model review is reported.</td></tr>}
          {r.model_review.map((x) => (
            <tr key={x.label}>
              <th scope="row">{x.label === "candidate" ? "Ranked periods" : "Exploration windows"}</th>
              <td className="num">{n(x.eligible)}</td><td className="num">{n(x.reviewed)}</td>
              <td>{countsText(x.not_complete, (k) => k.replaceAll("_", " "))}</td><td className="num">{n(x.events_shown_to_model)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

// Exploration ------------------------------------------------------------------------------------------------

const EXPLORATION_STATE_TEXT: Record<Exclude<ExplorationView["state"], "available">, string> = {
  not_drawn: "No exploration sample has been drawn for this run yet.",
  exploration_unset: "Exploration is not part of the site's coverage policy on this server.",
  config_unset: "Discovery is not configured on this server.",
};

type Row = ExplorationView["windows"][number];

const EXPLORATION_COLUMNS: Column<Row>[] = [
  { key: "period", header: "Period (UTC)", value: (r) => r.window.period.start, render: (r) => <span className="nowrap">{formatUtc(r.window.period.start)}</span> },
  { key: "subject", header: "Subject", value: (r) => r.window.subject_ref, render: (r) => <code>{r.window.subject_ref}</code> },
  { key: "source", header: "Source", value: (r) => r.window.source_id, render: (r) => <code>{r.window.source_id}</code> },
  { key: "stratum", header: "Stratum", value: (r) => r.window.stratum },
  { key: "events", header: "Examined events", value: (r) => r.window.events, numeric: true },
  { key: "review", header: "Model review", value: (r) => r.review.state,
    render: (r) => <>{REVIEW_STATE_TEXT[r.review.state] ?? r.review.state}{r.review.reason && <> <code>{r.review.reason}</code></>}</> },
];

export function ExplorationPanel({ jobId }: { jobId: string }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => reconciliation.exploration(jobId, s), [jobId]));
  const [drawn, setDrawn] = useState<ExplorationView | null>(null);
  const [busy, setBusy] = useState(false);
  const canDraw = useCan("investigations.write"); // 21B: drawing a sample is an analyst action
  const [failure, setFailure] = useState<ReturnType<typeof describeError> | null>(null);
  async function draw() {
    setBusy(true);
    setFailure(null);
    try {
      setDrawn(await reconciliation.drawExploration(jobId));
    } catch (err) {
      setFailure(describeError(err));
    } finally {
      setBusy(false);
    }
  }
  const words = load.state === "error" ? unavailableText(load.error, "exploration") : null;
  return (
    <section className="panel" aria-label="Exploration outside ranked periods">
      <h2>Exploration outside ranked periods</h2>
      <p className="hint">
        Ordinary-looking examined periods drawn under the recorded sampling policy, so that review is not limited to
        ranked periods. They are labelled exploration, never candidate, and expire with the run.
      </p>
      {words ? <p className="notice notice-muted" role="status">{words}</p> : (
        <Result load={load} retry={retry}>
          {(loaded) => {
            const v = drawn ?? loaded;
            if (v.state !== "available" || !v.sample)
              return (
                <>
                  <p className="notice notice-muted" role="status">{EXPLORATION_STATE_TEXT[v.state as Exclude<ExplorationView["state"], "available">]} <code>{v.state}</code></p>
                  {v.state === "not_drawn" && canDraw && (
                    <div className="form-actions">
                      <button type="button" className="button" disabled={busy} onClick={draw}>{busy ? "Drawing…" : "Draw exploration sample"}</button>
                    </div>
                  )}
                </>
              );
            const s = v.sample;
            return (
              <>
                <p>
                  {s.windows.length} of {s.eligible} eligible ordinary subject-days sampled ({s.method}, seed {s.seed}
                  {s.seed_source === "run_id" ? " derived from the run id" : " from the site configuration"}).
                </p>
                <p className="hint">
                  Not eligible: {s.excluded_candidate} inside ranked periods, {s.excluded_not_examined} not fully examined,{" "}
                  {s.excluded_below_min_events} below the minimum of {s.config.min_events} events. Strata:{" "}
                  {s.strata.map((x) => `${x.stratum} ${x.sampled} of ${x.eligible}`).join("; ") || "one stratum"}.
                  The model reviews at most {s.config.review_max} of them in the background.
                </p>
                <DataTable caption="Exploration windows" columns={EXPLORATION_COLUMNS} rows={v.windows} rowKey={(r) => r.window.window_id}
                           empty={<p>The sample is empty: no eligible ordinary subject-day.</p>} />
              </>
            );
          }}
        </Result>
      )}
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
    </section>
  );
}
