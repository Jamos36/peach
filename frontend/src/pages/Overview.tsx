// Overview dashboard (02C). Every widget is backed by a real API list of the user's cases; counts are measured over
// what the server returned and absent states are not drawn as zero. Layout (which widgets, in what order) is a
// per-user server-side preference. With no source available the setup steps come first.

import { useCallback, useId, useState, type ReactNode } from "react";
import { Link } from "react-router";
import { alertsApi, STATUS_LABEL as ALERT_STATUS, type AlertStatus } from "../api/alerts";
import { analysis, type FindingView } from "../api/analysis";
import { api, describeError, type Investigation, type JobState, type SourceStatus } from "../api/client";
import { CountChart, countBy } from "../components/CountChart";
import { Result, useLoad, type Load } from "../components/Load";
import { Chip, EmptyState, ErrorText, Page, SetupActions } from "../components/ui";
import { permissionsOf, useUser } from "../auth";
import { investigationBlocker, isAvailable, useModules } from "../modules";
import { BookmarkList } from "../workspace/Bookmarks";
import type { WidgetId } from "../workspace/api";
import { useWorkspace } from "../workspace/WorkspaceContext";
import { StateChip } from "./Investigation";
import { formatUtc } from "./investigationForm";
import { periodText } from "./timeline/RankedPeriods";

// `permission`: the widget's data needs it (server-enforced); without it the widget is not offered (21B role-aware UI).
export const WIDGETS: Record<WidgetId, { title: string; module?: string; permission?: string }> = {
  my_investigations: { title: "My open investigations", permission: "investigations.read" },
  runs_attention: { title: "Runs needing attention", permission: "investigations.read" },
  alerts_queue: { title: "Alert queue", module: "alerts", permission: "alerts.read" },
  findings_review: { title: "Findings awaiting a decision", permission: "cases.read" },
  source_status: { title: "Source status", permission: "sources.read" },
  bookmarks: { title: "Bookmarks" },
};
export const DEFAULT_LAYOUT = Object.keys(WIDGETS) as WidgetId[];

const OPEN: JobState[] = ["draft", "estimated", "queued", "running", "paused"];
const ATTENTION: JobState[] = ["paused", "partial"];
const AWAITING = new Set(["pending", "needs_context"]);
const SHOWN = 8;
const STATE_TEXT = (s: string) => s[0]!.toUpperCase() + s.slice(1).replaceAll("_", " ");
const runPath = (id: string) => `/investigations/${encodeURIComponent(id)}`;
const byUpdated = (a: Investigation, b: Investigation) => b.updated_at.localeCompare(a.updated_at);

function More({ shown, total, to, what }: { shown: number; total: number; to: string; what: string }) {
  return total > shown ? <p className="hint">Showing {shown} of {total} {what}. <Link to={to}>See all</Link></p> : <p className="hint"><Link to={to}>Open the list</Link></p>;
}

function RunList({ runs }: { runs: Investigation[] }) {
  return (
    <ul className="plain-list widget-list">
      {runs.map((r) => (
        <li key={r.job_id}>
          <Link to={runPath(r.job_id)}>{r.plan.subject_ids.length === 1 ? r.plan.subject_ids[0] : `${r.plan.subject_ids.length} subjects`} · {r.plan.source_ids.join(", ")}</Link>{" "}
          <StateChip state={r.state} />
          {r.error_code && <Chip tone="warn">{r.error_code}</Chip>}
          {r.reason && <span className="chip-note">{r.reason}</span>}
          <span className="chip-note">updated {formatUtc(r.updated_at)}</span>
        </li>
      ))}
    </ul>
  );
}

function MyInvestigations({ load, retry }: { load: Load<Investigation[]>; retry: () => void }) {
  return (
    <Result load={load} retry={retry}>
      {(all) => {
        const open = all.filter((r) => OPEN.includes(r.state)).sort(byUpdated);
        if (open.length === 0) return <p className="muted">No open investigations in your cases.</p>;
        return (
          <>
            <CountChart title="Open runs by state" unit="runs" rows={countBy(open, (r) => r.state, STATE_TEXT)} />
            <RunList runs={open.slice(0, SHOWN)} />
            <More shown={Math.min(SHOWN, open.length)} total={open.length} to="/investigations" what="open runs" />
          </>
        );
      }}
    </Result>
  );
}

function RunsAttention({ load, retry }: { load: Load<Investigation[]>; retry: () => void }) {
  return (
    <Result load={load} retry={retry}>
      {(all) => {
        const runs = all.filter((r) => ATTENTION.includes(r.state)).sort(byUpdated);
        if (runs.length === 0) return <p className="muted">No paused or partially completed runs.</p>;
        return (
          <>
            <p className="hint">Paused runs and runs that stopped early (for example at a budget limit) keep their committed data.</p>
            <RunList runs={runs.slice(0, SHOWN)} />
            <More shown={Math.min(SHOWN, runs.length)} total={runs.length} to="/investigations" what="runs" />
          </>
        );
      }}
    </Result>
  );
}

function AlertsWidget() {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => alertsApi.queue({}, s), []));
  return (
    <Result load={load} retry={retry}>
      {(q) => {
        if (q.total === 0) return <p className="muted">No alerts in your cases.</p>;
        const byStatus = new Map<string, number>();
        for (const g of q.groups) for (const [s, n] of Object.entries(g.by_status)) byStatus.set(s, (byStatus.get(s) ?? 0) + (n ?? 0));
        const groups = q.groups.slice(0, SHOWN);
        return (
          <>
            {!q.production_enabled && <p className="hint">Production alerts are off; these are local test drafts.</p>}
            <CountChart title="Alerts by status" unit="alerts"
                        rows={[...byStatus].map(([k, count]) => ({ key: k, label: ALERT_STATUS[k as AlertStatus] ?? k, count }))} />
            <ul className="plain-list widget-list" aria-label="Alert groups">
              {groups.map((g) => (
                <li key={`${g.day}|${g.subject_ref ?? ""}|${g.rule}`}>
                  <span className="nowrap">{g.day}</span> · {g.subject_ref ? <code>{g.subject_ref}</code> : <span className="unknown">no subject</span>} · {g.rule === "manual" ? "Manual" : <code>{g.rule}</code>}: {g.count}
                </li>
              ))}
            </ul>
            <More shown={groups.length} total={q.groups.length} to="/alerts" what="groups" />
          </>
        );
      }}
    </Result>
  );
}

async function awaitingFindings(signal: AbortSignal): Promise<FindingView[]> {
  const cases = await api.cases(signal);
  const lists = await Promise.all(cases.map((c) => analysis.caseFindings(c.case_id, signal)));
  return lists.flat().filter((f) => AWAITING.has(f.finding.disposition.state)).sort((a, b) => b.created_at.localeCompare(a.created_at));
}

function FindingsWidget() {
  const [load, retry] = useLoad(awaitingFindings);
  return (
    <Result load={load} retry={retry}>
      {(rows) => rows.length === 0 ? <p className="muted">No retained findings awaiting a decision.</p> : (
        <>
          <CountChart title="Awaiting a decision by disposition" unit="findings" rows={countBy(rows, (f) => f.finding.disposition.state, STATE_TEXT)} />
          <ul className="plain-list widget-list">
            {rows.slice(0, SHOWN).map((f) => (
              <li key={f.finding.finding_id}>
                <Link to={`/findings/${encodeURIComponent(f.finding.finding_id)}`}>{f.finding.subject_ref ?? "no subject"} · {periodText(f.finding.period)}</Link>{" "}
                <Chip tone="off">{STATE_TEXT(f.finding.disposition.state)}</Chip>
              </li>
            ))}
          </ul>
          <More shown={Math.min(SHOWN, rows.length)} total={rows.length} to="/findings" what="findings" />
        </>
      )}
    </Result>
  );
}

const SOURCE_TONE: Record<SourceStatus["state"], "ok" | "warn" | "danger" | "off"> = {
  connected: "ok", disconnected: "danger", unavailable: "warn", not_contacted: "off",
};

function SourcesWidget() {
  const [load, retry] = useLoad(api.sourceStatus);
  return (
    <Result load={load} retry={retry}>
      {(rows) => rows.length === 0 ? <p className="muted">No source is configured. <Link to="/setup/sources">Set up sources</Link></p> : (
        <ul className="plain-list widget-list" aria-label="Sources">
          {rows.map((s) => (
            <li key={s.id}>
              <strong>{s.name}</strong> <span className="chip-note">{s.kind}</span>{" "}
              <Chip tone={SOURCE_TONE[s.state]}>{STATE_TEXT(s.state)}</Chip>
              <span className="chip-note">
                {s.last_success_at ? `last answered ${formatUtc(s.last_success_at)}` : "never answered"}
                {s.last_failure_code && `; last failure ${s.last_failure_code}`}
              </span>
            </li>
          ))}
        </ul>
      )}
    </Result>
  );
}

function Widget({ id, children }: { id: WidgetId; children: ReactNode }) {
  return (
    <section className="widget panel" aria-labelledby={`w-${id}`} data-widget={id}>
      <h2 id={`w-${id}`}>{WIDGETS[id].title}</h2>
      {children}
    </section>
  );
}

function LayoutEditor({ layout, available, onSave }: { layout: WidgetId[]; available: WidgetId[]; onSave: (l: WidgetId[]) => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ReturnType<typeof describeError> | null>(null);
  const [adding, setAdding] = useState<WidgetId | "">("");
  const id = useId();
  const missing = available.filter((w) => !layout.includes(w));
  async function save(next: WidgetId[]) {
    setBusy(true);
    setError(null);
    try {
      await onSave(next);
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  }
  const move = (i: number, d: number) => {
    const next = [...layout];
    [next[i], next[i + d]] = [next[i + d]!, next[i]!];
    void save(next);
  };
  return (
    <section className="panel layout-editor" aria-label="Dashboard layout">
      <p className="hint">Saved to your account. Each widget shows live data from your cases.</p>
      {layout.length === 0 ? <p className="muted">No widgets. Add one below.</p> : (
        <ol className="layout-list">
          {layout.map((w, i) => (
            <li key={w}>
              <span>{WIDGETS[w].title}</span>
              <button type="button" className="button" disabled={busy || i === 0} onClick={() => move(i, -1)} aria-label={`Move ${WIDGETS[w].title} up`}>Up</button>
              <button type="button" className="button" disabled={busy || i === layout.length - 1} onClick={() => move(i, 1)} aria-label={`Move ${WIDGETS[w].title} down`}>Down</button>
              <button type="button" className="button" disabled={busy} onClick={() => void save(layout.filter((x) => x !== w))} aria-label={`Remove ${WIDGETS[w].title}`}>Remove</button>
            </li>
          ))}
        </ol>
      )}
      {missing.length > 0 && (
        <div className="inline-form">
          <label htmlFor={id}>Add widget</label>
          <select id={id} value={adding} onChange={(e) => setAdding(e.target.value as WidgetId)}>
            <option value="">Choose…</option>
            {missing.map((w) => <option key={w} value={w}>{WIDGETS[w].title}</option>)}
          </select>
          <button type="button" className="button" disabled={!adding || busy} onClick={() => { void save([...layout, adding as WidgetId]); setAdding(""); }}>Add</button>
        </div>
      )}
      {error && <p className="error-text" role="alert"><ErrorText error={error} /></p>}
    </section>
  );
}

export function Overview() {
  const data = useModules();
  const ws = useWorkspace();
  const blocker = investigationBlocker(data);
  const [customizing, setCustomizing] = useState(false);
  const user = useUser();
  const perms = user ? permissionsOf(user) : null;
  const available = DEFAULT_LAYOUT.filter((w) => (!WIDGETS[w].module || isAvailable(data, WIDGETS[w].module!))
    && (!WIDGETS[w].permission || !perms || perms.has(WIDGETS[w].permission!)));
  const layout = (ws.load.state === "ok" ? ws.load.value.layout : DEFAULT_LAYOUT).filter((w) => available.includes(w));
  const needRuns = layout.includes("my_investigations") || layout.includes("runs_attention");
  const [runs, retryRuns] = useLoad(useCallback((s: AbortSignal) => (needRuns ? api.investigations(s) : Promise.resolve([])), [needRuns]));

  const body: Record<WidgetId, () => ReactNode> = {
    my_investigations: () => <MyInvestigations load={runs} retry={retryRuns} />,
    runs_attention: () => <RunsAttention load={runs} retry={retryRuns} />,
    alerts_queue: () => <AlertsWidget />,
    findings_review: () => <FindingsWidget />,
    source_status: () => <SourcesWidget />,
    bookmarks: () => <BookmarkList />,
  };

  return (
    <Page title="Overview" actions={ws.load.state === "ok" && (
      <button type="button" className="button" aria-pressed={customizing} onClick={() => setCustomizing((c) => !c)}>Customize dashboard</button>
    )}>
      {blocker && (
        <EmptyState title="Prepare this deployment">
          <p>
            ARGUS reviews existing, authorized monitoring records where they already live. Connect a source and
            enable the analyses you need, then start an investigation from the top bar.
          </p>
          <SetupActions />
        </EmptyState>
      )}
      {customizing && ws.load.state === "ok" && (
        <LayoutEditor layout={layout} available={available} onSave={(l) => ws.savePreferences({ layout: l })} />
      )}
      {ws.load.state === "error" && (
        <p className="hint" role="status">Your saved dashboard could not be loaded, so the default widgets are shown. <ErrorText error={describeError(ws.load.error)} /></p>
      )}
      {layout.length === 0 && !customizing ? (
        <p className="muted">Your dashboard has no widgets. Use “Customize dashboard” to add some.</p>
      ) : (
        <div className="dashboard">
          {layout.map((w) => <Widget key={w} id={w}>{body[w]()}</Widget>)}
        </div>
      )}
    </Page>
  );
}
