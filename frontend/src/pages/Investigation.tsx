import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router";
import {
  api,
  describeError,
  type EventPage,
  type EventRow,
  type Investigation,
  type JobState,
  type Progress,
  type WindowCoverage,
} from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Result, useLoad } from "../components/Load";
import { Chip, EmptyState, ErrorText, Page, SetupActions } from "../components/ui";
import { investigationBlocker, useModules } from "../modules";
import { formatUtc } from "./investigationForm";

const STATE_TONE: Record<JobState, "ok" | "warn" | "danger" | "off"> = {
  draft: "off", estimated: "off", queued: "off", running: "ok", complete: "ok", partial: "warn", paused: "warn",
  failed: "danger", cancelled: "off",
};
const ACTIVE: JobState[] = ["queued", "running"];
const CANCELLABLE: JobState[] = ["draft", "estimated", "queued", "running", "paused", "failed"];
const RESUMABLE: JobState[] = ["paused", "partial", "failed"];

export function StateChip({ state }: { state: JobState }) {
  return <Chip tone={STATE_TONE[state]}>{state[0]!.toUpperCase() + state.slice(1)}</Chip>;
}

/** "3 of 5 UTC day windows committed" or "3 committed; total not measured". Never a percentage. */
export function progressText(committed: number, total: number | null): string {
  return total === null ? `${committed} committed; total not measured yet` : `${committed} of ${total} windows committed`;
}

// List -------------------------------------------------------------------------------------------------------

export function InvestigationsList() {
  const blocker = investigationBlocker(useModules());
  const [load, retry] = useLoad(api.investigations);
  const columns: Column<Investigation>[] = [
    { key: "created", header: "Created (UTC)", value: (r) => r.created_at, render: (r) => <span className="nowrap">{formatUtc(r.created_at)}</span> },
    { key: "subject", header: "Subject", value: (r) => r.plan.subject_ids.join(", ") || null },
    { key: "source", header: "Source", value: (r) => r.plan.source_ids.join(", ") },
    { key: "state", header: "State", value: (r) => r.state, render: (r) => <span className="chip-row"><StateChip state={r.state} />{r.plan.test && <Chip tone="off">Test</Chip>}</span> },
    { key: "progress", header: "Progress", value: (r) => r.windows_committed, render: (r) => progressText(r.windows_committed, r.windows_total) },
    { key: "open", header: "Run", value: (r) => r.job_id, render: (r) => <Link to={`/investigations/${encodeURIComponent(r.job_id)}`}>Open</Link> },
  ];
  return (
    <Page title="Investigations">
      <Result load={load} retry={retry}>
        {(rows) => rows.length === 0 ? (
          <EmptyState title="No investigations in your cases">
            <p>Scoped reviews of authorized records: subject, time range, source, budgets and run status.</p>
            {blocker ? <SetupActions /> : <p><Link to="/investigations/new">Start a new investigation</Link></p>}
          </EmptyState>
        ) : (
          <DataTable caption="Investigations" columns={columns} rows={rows} rowKey={(r) => r.job_id}
                     initialSort={{ key: "created", dir: "descending" }} filterLabel="Filter investigations"
                     empty={<p>No investigations.</p>} />
        )}
      </Result>
    </Page>
  );
}

// Detail -----------------------------------------------------------------------------------------------------

export function InvestigationDetail() {
  const { jobId = "" } = useParams();
  const fetchRun = useCallback((s: AbortSignal) => api.investigation(jobId, s), [jobId]);
  const [run, reload] = useLoad(fetchRun);
  return (
    <Page title="Investigation">
      <Result load={run} retry={reload}>{(r) => <Detail run={r} />}</Result>
    </Page>
  );
}

function Detail({ run }: { run: Investigation }) {
  const [tab, setTab] = useState<"coverage" | "events">("coverage");
  const fetchProgress = useCallback((s: AbortSignal) => api.progress(run.job_id, s), [run.job_id]);
  const [progress, reloadProgress] = useLoad(fetchProgress);
  const [action, setAction] = useState<{ busy: boolean; failure?: ReturnType<typeof describeError> }>({ busy: false });
  const state = progress.state === "ok" ? progress.value.state : run.state;

  // Measured progress only: poll while the run is queued or running.
  useEffect(() => {
    if (!ACTIVE.includes(state)) return;
    const t = setInterval(reloadProgress, 5000);
    return () => clearInterval(t);
  }, [state, reloadProgress]);

  async function act(fn: () => Promise<unknown>) {
    setAction({ busy: true });
    try {
      await fn();
      setAction({ busy: false });
      reloadProgress();
    } catch (err) {
      setAction({ busy: false, failure: describeError(err) });
    }
  }

  const plan = run.plan;
  return (
    <>
      <section className="panel" aria-label="Run">
        <dl className="facts">
          <dt>State</dt>
          <dd>
            <StateChip state={state} />
            {plan.test && <Chip tone="off">Test run</Chip>}
            {progress.state === "ok" && progress.value.cancel_requested && state === "running" && <Chip tone="warn">Cancel requested</Chip>}
          </dd>
          <dt>Progress</dt>
          <dd>{progress.state === "ok" ? <ProgressFacts p={progress.value} /> : progressText(run.windows_committed, run.windows_total)}</dd>
          <dt>Subject</dt><dd>{plan.subject_ids.map((s) => <code key={s}>{s}</code>)}</dd>
          <dt>Source</dt><dd>{plan.source_ids.map((s) => <code key={s}>{s}</code>)}</dd>
          <dt>Interval</dt><dd>{formatUtc(plan.interval.start)} up to {formatUtc(plan.interval.end)} (exclusive)</dd>
          <dt>Reason</dt><dd>{plan.purpose}</dd>
          <dt>Scope</dt><dd><code>{plan.scope_ref}</code></dd>
        </dl>
        <div className="form-actions">
          {RESUMABLE.includes(state) && (
            <button type="button" className="button" disabled={action.busy} onClick={() => act(() => api.resume(run.job_id))}>
              Resume
            </button>
          )}
          {CANCELLABLE.includes(state) && (
            <button type="button" className="button" disabled={action.busy} onClick={() => act(() => api.cancel(run.job_id))}>
              Cancel run
            </button>
          )}
          <button type="button" className="link-button" onClick={reloadProgress}>Refresh</button>
        </div>
        {action.failure && <p className="error-text" role="alert"><ErrorText error={action.failure} /></p>}
      </section>

      <div className="tabs" role="tablist" aria-label="Run detail">
        {(["coverage", "events"] as const).map((t) => (
          <button key={t} type="button" role="tab" id={`tab-${t}`} aria-selected={tab === t} aria-controls={`panel-${t}`}
                  tabIndex={tab === t ? 0 : -1} className="tab" onClick={() => setTab(t)}
                  onKeyDown={(e) => {
                    if (e.key === "ArrowRight" || e.key === "ArrowLeft") setTab(tab === "coverage" ? "events" : "coverage");
                  }}>
            {t === "coverage" ? "Coverage by day" : "Events"}
          </button>
        ))}
      </div>
      <div role="tabpanel" id={`panel-${tab}`} aria-labelledby={`tab-${tab}`}>
        {tab === "coverage" ? <CoverageTab jobId={run.job_id} /> : <EventsTab run={run} />}
      </div>
    </>
  );
}

function ProgressFacts({ p }: { p: Progress }) {
  const usage = Object.entries(p.usage);
  return (
    <span className="chip-row">
      <span className="tabular">{progressText(p.windows_committed, p.windows_total)}</span>
      {usage.length > 0 && <span className="chip-note">({usage.map(([k, v]) => `${k.replaceAll("_", " ")}: ${v}`).join(", ")})</span>}
      {p.error_code && <Chip tone="warn">{p.error_code}</Chip>}
      {p.reason && <span className="chip-note">{p.reason}</span>}
    </span>
  );
}

const COVERAGE_LABEL: Record<WindowCoverage["state"], string> = {
  examined: "Examined",
  incomplete: "Incomplete",
  not_committed: "Not committed (gap)",
};

function CoverageTab({ jobId }: { jobId: string }) {
  const fetchCoverage = useCallback((s: AbortSignal) => api.coverage(jobId, s), [jobId]);
  const [load, retry] = useLoad(fetchCoverage);
  const columns: Column<WindowCoverage>[] = [
    { key: "day", header: "Day (UTC)", value: (w) => w.start, render: (w) => <span className="nowrap">{w.start.slice(0, 10)}</span> },
    { key: "state", header: "Coverage", value: (w) => w.state,
      render: (w) => <Chip tone={w.state === "examined" ? "ok" : w.state === "incomplete" ? "warn" : "danger"}>{COVERAGE_LABEL[w.state]}</Chip> },
    { key: "events", header: "Events", value: (w) => w.events, numeric: true },
    { key: "invalid", header: "Invalid rows", value: (w) => w.invalid_rows, numeric: true },
    { key: "incomplete", header: "Subjects incomplete", value: (w) => w.subjects_incomplete, numeric: true },
    { key: "truncated", header: "Truncated", value: (w) => (w.truncated === null ? null : w.truncated ? "yes" : "no") },
  ];
  return (
    <Result load={load} retry={retry}>
      {(cov) => cov.state === "expired" ? (
        <p className="notice notice-muted" role="status">The run's retained counts have expired under the retention policy.</p>
      ) : (
        <>
          <p className="hint">Counts are measured per committed UTC day. A day not committed yet (or whose query failed) is a gap, not zero activity.</p>
          <DataTable caption="Coverage by UTC day" columns={columns} rows={cov.windows} rowKey={(w) => `${w.source_id}|${w.start}`}
                     empty={<p>The run has no day windows.</p>} />
        </>
      )}
    </Result>
  );
}

function SourceLinkCell({ row }: { row: EventRow }) {
  const l = row.link;
  return (
    <span className="chip-row">
      {l.url && <a href={l.url} target="_blank" rel="noopener noreferrer">Open in source</a>}
      <code title="Raw locator">{l.raw_locator ?? l.source_event_id ?? "no locator"}</code>
    </span>
  );
}

const EVENT_COLUMNS: Column<EventRow>[] = [
  { key: "time", header: "Time (UTC)", value: (e) => e.timestamp, render: (e) => <span className="nowrap tabular">{e.timestamp.replace("T", " ").replace(/(\+00:00|Z)$/, "")}</span> },
  { key: "subject", header: "Subject", value: (e) => e.subject_ref },
  { key: "action", header: "Action", value: (e) => e.action },
  { key: "resource", header: "Resource", value: (e) => e.resource },
  { key: "outcome", header: "Outcome", value: (e) => e.outcome },
  { key: "device", header: "Device", value: (e) => e.device_ref },
  { key: "link", header: "Source link", value: (e) => e.link.raw_locator, render: (e) => <SourceLinkCell row={e} /> },
];

export function EventsTable({ page }: { page: EventPage }) {
  return (
    <DataTable caption="Events" columns={EVENT_COLUMNS} rows={page.events}
               rowKey={(e) => `${e.link.source_id}|${e.link.raw_locator ?? e.link.source_event_id ?? e.timestamp}`}
               empty={<p>No events from this source for the subject in this range.</p>} />
  );
}

function EventsTab({ run }: { run: Investigation }) {
  const [day, setDay] = useState("");
  const [cursors, setCursors] = useState<string[]>([]); // cursors of the pages before the current one
  const cursor = cursors.at(-1);
  const fetchPage = useCallback((s: AbortSignal) => api.events(run.job_id, { window: day || undefined, cursor, limit: 50 }, s),
                                [run.job_id, day, cursor]);
  const [load, retry] = useLoad(fetchPage);
  return (
    <>
      <div className="inline-form events-toolbar">
        <label htmlFor="ev-day">UTC day</label>
        <input id="ev-day" type="date" value={day} min={run.plan.interval.start.slice(0, 10)}
               onChange={(e) => { setDay(e.target.value); setCursors([]); }} />
        {day && <button type="button" className="link-button" onClick={() => { setDay(""); setCursors([]); }}>Whole run interval</button>}
      </div>
      <p className="hint">Read live from the source within the run's approved scope; events are not stored. Links open the record in its own system.</p>
      <Result load={load} retry={retry}>
        {(page) => page.state === "expired" ? (
          <p className="notice notice-muted" role="status">
            {page.reason === "scope_expired" ? "The approved scope has expired; events can no longer be read for this run." : "This run's data has expired."}
          </p>
        ) : (
          <>
            <EventsTable page={page} />
            <div className="form-actions">
              {cursors.length > 0 && <button type="button" className="button" onClick={() => setCursors(cursors.slice(0, -1))}>Previous page</button>}
              {page.next_cursor && <button type="button" className="button" onClick={() => setCursors([...cursors, page.next_cursor!])}>Next page</button>}
              {page.truncated && <Chip tone="warn">Truncated by the source</Chip>}
            </div>
          </>
        )}
      </Result>
    </>
  );
}
