import { useCallback, useEffect, useState } from "react";
import { Link, useLocation, useParams } from "react-router";
import {
  api,
  ApiError,
  type EventPage,
  type EventRow,
  type Investigation,
  type JobState,
  type Progress,
  type WindowCoverage,
} from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Result, useLoad } from "../components/Load";
import { Chip, EmptyState, Page, SetupActions } from "../components/ui";
import { investigationBlocker, isAvailable, useModules } from "../modules";
import { formatUtc } from "./investigationForm";
import { safeHttpUrl } from "../api/analysis";
import { RunCleanup } from "./timeline/RunCleanup";
import { TimelineTab } from "./timeline/TimelineTab";
import { CommandsTab } from "./commands/CommandsTab";
import { GraphTab } from "./graph/GraphTab";
import { BudgetPanel, RunActions, SubjectProgressPanel } from "./RunControl";
import { BudgetStop } from "./review/BudgetStop";
import { ListControls, matchesListFilters, useListFilters } from "../workspace/ListControls";
import { BookmarkButton, type WindowTarget } from "../workspace/Bookmarks";
import { usePublishAssistantContext } from "../assistant/context";
import { reconciliation } from "../api/reconciliation";
import { CoverageLabelFact, CoveragePolicyPanel, ExplorationPanel } from "./reconciliation/CoveragePolicy";
import { ReconciliationTab } from "./reconciliation/ReconciliationTab";
import type { CoverageReport } from "../api/reconciliation";
import type { Load } from "../components/Load";
import { linkAvailable, linkToken, onLinkChange, openLinkedWindow, postLink, setLinkToken } from "../workspace/linked";

const STATE_TONE: Record<JobState, "ok" | "warn" | "danger" | "off"> = {
  draft: "off", estimated: "off", queued: "off", running: "ok", complete: "ok", partial: "warn", paused: "warn",
  failed: "danger", cancelled: "off",
};
const ACTIVE: JobState[] = ["queued", "running"];
const ENDED: JobState[] = ["complete", "partial", "cancelled", "failed"];

type Tab = "timeline" | "subjects" | "coverage" | "reconciliation" | "events" | "commands" | "graph" | "budgets";
const TABS: { id: Tab; label: string }[] = [
  { id: "timeline", label: "Timeline" }, { id: "subjects", label: "Subjects" }, { id: "coverage", label: "Coverage by day" },
  { id: "reconciliation", label: "Reconciliation" },
  { id: "events", label: "Events" }, { id: "commands", label: "Commands" }, { id: "graph", label: "Relationships" },
  { id: "budgets", label: "Budgets" },
];

export function StateChip({ state }: { state: JobState }) {
  return <Chip tone={STATE_TONE[state]}>{state[0]!.toUpperCase() + state.slice(1)}</Chip>;
}

/** "3 of 5 UTC day windows committed" or "3 committed; total not measured". Never a percentage. */
export function progressText(committed: number, total: number | null): string {
  return total === null ? `${committed} committed; total not measured yet` : `${committed} of ${total} windows committed`;
}

// List -------------------------------------------------------------------------------------------------------

const STATE_OPTIONS = (["draft", "estimated", "queued", "running", "paused", "complete", "partial", "failed", "cancelled"] as JobState[])
  .map((s) => ({ value: s, label: s[0]!.toUpperCase() + s.slice(1) }));

export function InvestigationsList() {
  const blocker = investigationBlocker(useModules());
  const [load, retry] = useLoad(api.investigations);
  const [filters, patch, apply] = useListFilters();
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
          <>
            <ListControls list="investigations" filters={filters} onChange={patch} onApply={apply} statusKey="state" statuses={STATE_OPTIONS} />
            <DataTable caption="Investigations" columns={columns} rows={rows.filter((r) => matchesListFilters(filters, r.case_id, r.state))}
                       rowKey={(r) => r.job_id} initialSort={{ key: "created", dir: "descending" }} filterLabel="Filter investigations"
                       filter={filters.text ?? ""} onFilterChange={(t) => patch({ text: t || undefined })}
                       empty={<p>No investigations match these filters.</p>} />
          </>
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
  // A bookmarked time window (02C) arrives as router state: ids and times only, opened after the server's check.
  const win = (useLocation().state as { window?: WindowTarget } | null)?.window;
  return (
    <Page title="Investigation">
      <Result load={run} retry={reload}>{(r) => <Detail key={win ? `${win.start}|${win.end}|${win.subject}` : ""} run={r} initialWindow={win} />}</Result>
    </Page>
  );
}

/** Linked windows (02C): open a second tab that follows this investigation and the explorer's time window. */
function LinkedWindow({ jobId }: { jobId: string }) {
  const [linked, setLinked] = useState(linkToken() !== null);
  useEffect(() => onLinkChange(() => setLinked(linkToken() !== null)), []);
  useEffect(() => {
    if (linked) postLink({ type: "open", job_id: jobId });
  }, [linked, jobId]);
  if (!linkAvailable()) return null;
  const path = `/investigations/${encodeURIComponent(jobId)}`;
  return (
    <span className="chip-row">
      <button type="button" className="button" onClick={() => openLinkedWindow(path)}>Open linked window</button>
      {linked && (
        <>
          <Chip tone="ok">Linked</Chip>
          <span className="chip-note">Another tab follows this investigation and time window.</span>
          <button type="button" className="link-button" onClick={() => setLinkToken(null)}>Unlink this tab</button>
        </>
      )}
    </span>
  );
}

function Detail({ run, initialWindow }: { run: Investigation; initialWindow?: WindowTarget }) {
  // Timeline by default once the run has committed data; coverage before that.
  const [tab, setTab] = useState<Tab>(initialWindow || run.windows_committed > 0 ? "timeline" : "coverage");
  const fetchProgress = useCallback((s: AbortSignal) => api.progress(run.job_id, s), [run.job_id]);
  const [progress, reloadProgress] = useLoad(fetchProgress);
  const [timelineSubject, setTimelineSubject] = useState<string | undefined>(undefined);
  const [timelineDay, setTimelineDay] = useState<string | undefined>(undefined);
  const modules = useModules();
  const commandsOn = isAvailable(modules, "commands"); // 11B: the Commands tab needs the commands module
  const graphOn = isAvailable(modules, "graph"); // 14B: the Relationships tab needs the graph module; nothing else does
  const tabs = TABS.filter((t) => (t.id !== "commands" || commandsOn) && (t.id !== "graph" || graphOn));
  const [graphWindow, setGraphWindow] = useState<WindowTarget | undefined>(undefined);
  const state = progress.state === "ok" ? progress.value.state : run.state;
  // 08B: the server's coverage label (exhaustive or partial with reasons); needs the discovery module.
  const discoveryOn = isAvailable(modules, "discovery");
  const fetchPolicy = useCallback((s: AbortSignal) => (discoveryOn ? reconciliation.coveragePolicy(run.job_id, s)
    : Promise.reject(new ApiError(424, "module_unavailable", "the discovery module is not available"))), [discoveryOn, run.job_id]);
  const [policy, reloadPolicy] = useLoad(fetchPolicy);
  usePublishAssistantContext({ caseId: run.case_id, jobId: run.job_id });

  // Measured progress only: poll while the run is queued or running.
  useEffect(() => {
    if (!ACTIVE.includes(state)) return;
    const t = setInterval(reloadProgress, 5000);
    return () => clearInterval(t);
  }, [state, reloadProgress]);

  function openTimeline(subject: string, day?: string) {
    setTimelineSubject(subject);
    setTimelineDay(day);
    setGraphWindow(undefined);
    setTab("timeline");
  }
  function openTimelineWindow(w: WindowTarget) {
    setTimelineSubject(undefined);
    setTimelineDay(undefined);
    setGraphWindow(w);
    setTab("timeline");
  }
  const timelineWindow = graphWindow ?? initialWindow;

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
          <dd>{progress.state === "ok" ? <ProgressFacts p={progress.value} sources={plan.source_ids} /> : progressText(run.windows_committed, run.windows_total)}</dd>
          <dt>{plan.subject_ids.length === 1 ? "Subject" : `Subjects (${plan.subject_ids.length})`}</dt>
          <dd>{plan.subject_ids.length <= 10 ? plan.subject_ids.map((s) => <code key={s}>{s}</code>)
            : <>{plan.subject_ids.slice(0, 10).map((s) => <code key={s}>{s}</code>)} and {plan.subject_ids.length - 10} more (see Subjects)</>}</dd>
          <dt>Source</dt><dd>{plan.source_ids.map((s) => <code key={s}>{s}</code>)}</dd>
          <dt>Interval</dt><dd>{formatUtc(plan.interval.start)} up to {formatUtc(plan.interval.end)} (exclusive)</dd>
          <dt>Reason</dt><dd>{plan.purpose}</dd>
          <dt>Scope</dt><dd><code>{plan.scope_ref}</code></dd>
          <CoverageLabelFact load={policy} />
        </dl>
        <RunActions jobId={run.job_id} fallback={state} onChanged={reloadProgress} />
        <div className="form-actions workspace-actions">
          <BookmarkButton kind="investigation" targetId={run.job_id} label={`${plan.subject_ids.length === 1 ? plan.subject_ids[0] : `${plan.subject_ids.length} subjects`} · ${plan.source_ids.join(", ")}`} />
          <LinkedWindow jobId={run.job_id} />
        </div>
      </section>
      {progress.state === "ok" && (
        <BudgetStop key={`${progress.value.state}|${progress.value.error_code ?? ""}`} jobId={run.job_id} state={progress.value.state}
                    errorCode={progress.value.error_code} reason={progress.value.reason} windowsCommitted={progress.value.windows_committed}
                    windowsTotal={progress.value.windows_total} onChanged={reloadProgress} />
      )}

      <div className="tabs" role="tablist" aria-label="Run detail">
        {tabs.map(({ id, label }, i) => (
          <button key={id} type="button" role="tab" id={`tab-${id}`} aria-selected={tab === id} aria-controls={`panel-${id}`}
                  tabIndex={tab === id ? 0 : -1} className="tab" onClick={() => setTab(id)}
                  onKeyDown={(e) => {
                    const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
                    if (!step) return;
                    const next = tabs[(i + step + tabs.length) % tabs.length]!.id;
                    setTab(next);
                    document.getElementById(`tab-${next}`)?.focus();
                  }}>
            {label}
          </button>
        ))}
      </div>
      <div role="tabpanel" id={`panel-${tab}`} aria-labelledby={`tab-${tab}`}>
        {tab === "timeline" ? <TimelineTab key={`${state}|${timelineSubject ?? ""}|${timelineDay ?? ""}|${graphWindow ? `${graphWindow.start}|${graphWindow.end}` : ""}`} run={run}
                                         initialSubject={timelineSubject ?? timelineWindow?.subject ?? undefined}
                                         initialDay={timelineDay} initialWindow={timelineSubject || timelineDay ? undefined : timelineWindow} />
          : tab === "subjects" ? <SubjectProgressPanel jobId={run.job_id} active={ACTIVE.includes(state)} onOpenTimeline={openTimeline} />
          : tab === "coverage" ? <CoverageTab jobId={run.job_id} policy={policy} retryPolicy={reloadPolicy} discoveryOn={discoveryOn} />
          : tab === "reconciliation" ? <ReconciliationTab run={run} />
          : tab === "budgets" ? <BudgetPanel jobId={run.job_id} state={state} />
          : tab === "graph" ? <GraphTab run={run} onOpenTimeline={openTimelineWindow} />
          : tab === "commands" ? <CommandsTab run={run} onOpenDay={(day, subject) => openTimeline(subject ?? run.plan.subject_ids[0] ?? "", day)} />
          : <EventsTab run={run} />}
      </div>
      {ENDED.includes(state) && <RunCleanup key={state} jobId={run.job_id} />}
    </>
  );
}

/** Spend key as text; `source<i>_…` keys are named by the plan's i-th source. */
function usageLabel(key: string, sources: string[]): string {
  const m = /^source(\d+)_(.+)$/.exec(key);
  const src = m ? sources[Number(m[1])] : undefined;
  return (src && m ? `${src} ${m[2]}` : key).replaceAll("_", " ");
}

function ProgressFacts({ p, sources }: { p: Progress; sources: string[] }) {
  const usage = Object.entries(p.usage);
  return (
    <span className="chip-row">
      <span className="tabular">{progressText(p.windows_committed, p.windows_total)}</span>
      {usage.length > 0 && <span className="chip-note">({usage.map(([k, v]) => `${usageLabel(k, sources)}: ${v}`).join(", ")})</span>}
      {p.error_code && <Chip tone="warn">{p.error_code}</Chip>}
      {p.reason && p.reason !== progressText(p.windows_committed, p.windows_total) && <span className="chip-note">{p.reason}</span>}
    </span>
  );
}

const COVERAGE_LABEL: Record<WindowCoverage["state"], string> = {
  examined: "Examined",
  incomplete: "Incomplete",
  not_committed: "Not committed (gap)",
};

function CoverageTab({ jobId, policy, retryPolicy, discoveryOn }: {
  jobId: string; policy: Load<CoverageReport>; retryPolicy: () => void; discoveryOn: boolean;
}) {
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
          <CoveragePolicyPanel load={policy} retry={retryPolicy} />
          {discoveryOn && <ExplorationPanel jobId={jobId} />}
        </>
      )}
    </Result>
  );
}

function SourceLinkCell({ row }: { row: EventRow }) {
  const l = row.link;
  return (
    <span className="chip-row">
      {safeHttpUrl(l.url) && <a href={safeHttpUrl(l.url)!} target="_blank" rel="noopener noreferrer">Open in source</a>}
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
