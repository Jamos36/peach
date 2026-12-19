// Alert queue (15A): manual alerts of the user's cases grouped by subject, UTC day and rule, with measured counts.
// Each group expands to its alerts; each alert expands to its evidence (re-read live), notes and review controls.
// Bulk actions apply to the selected alerts one by one and report every refusal.

import { useCan } from "../auth";
import { useCallback, useEffect, useId, useMemo, useState, type FormEvent } from "react";
import { Link, useLocation } from "react-router";
import {
  alertsApi, STATUS_LABEL, TRANSITIONS, type Alert, type AlertGroup, type AlertMode, type AlertStatus, type BulkAction,
  type BulkResult, type QueueFilters,
} from "../api/alerts";
import { api, describeError } from "../api/client";
import { Result, useLoad } from "../components/Load";
import { Chip, EmptyState, ErrorText, Page } from "../components/ui";
import { formatUtc } from "./investigationForm";
import { EvidenceStatusChip, eventSummary, SourceJump } from "./timeline/EvidenceDrawer";
import { periodText, refText } from "./timeline/RankedPeriods";
import { BookmarkButton } from "../workspace/Bookmarks";
import type { ViewFilters } from "../workspace/api";
import { SavedViews } from "../workspace/SavedViews";

/** Queue filters as a saved view (02C) and back. Only the controls on this page are kept. */
function toView(f: QueueFilters): ViewFilters {
  return { case_id: f.case_id, status: f.status?.[0], mode: f.mode,
    assignee: f.assignee === "me" || f.assignee === "unassigned" ? f.assignee : undefined };
}

function fromView(v: ViewFilters): QueueFilters {
  return {
    ...(v.case_id ? { case_id: v.case_id } : {}),
    ...(v.status && v.status in STATUS_LABEL ? { status: [v.status as AlertStatus] } : {}),
    ...(v.assignee ? { assignee: v.assignee } : {}),
    ...(v.mode ? { mode: v.mode } : {}),
  };
}

const STATUSES = Object.keys(STATUS_LABEL) as AlertStatus[];
const groupKey = (g: AlertGroup) => `${g.day}|${g.subject_ref ?? ""}|${g.rule}`;
type Failure = ReturnType<typeof describeError>;

function StatusChip({ status }: { status: AlertStatus }) {
  const tone = status === "open" || status === "in_review" ? "warn" : status === "closed_valid" ? "danger" : "off";
  return <Chip tone={tone}>{STATUS_LABEL[status]}</Chip>;
}

function ModeChip({ mode }: { mode: AlertMode }) {
  return mode === "test" ? <Chip tone="off">Test, local only</Chip> : <Chip tone="danger">Production</Chip>;
}

export function AlertsPage() {
  const [filters, setFilters] = useState<QueueFilters>({});
  const fetchQueue = useCallback((s: AbortSignal) => alertsApi.queue(filters, s), [filters]);
  const [queue, reload] = useLoad(fetchQueue);
  // The case list needs cases.read; a reviewer-only account names the cases of its queue by id instead (21B).
  const canReadCases = useCan("cases.read");
  const [cases] = useLoad(useCallback((s: AbortSignal) => (canReadCases ? api.cases(s) : Promise.resolve([])), [canReadCases]));
  const [seenCases, setSeenCases] = useState<string[]>([]);
  useEffect(() => {
    if (canReadCases || queue.state !== "ok") return;
    const ids = queue.value.groups.flatMap((g) => g.alerts.map((a) => a.case_id));
    setSeenCases((prev) => (ids.every((c) => prev.includes(c)) ? prev : [...new Set([...prev, ...ids])].sort()));
  }, [canReadCases, queue]);
  const caseOptions = canReadCases
    ? (cases.state === "ok" ? cases.value.map((c) => ({ id: c.case_id, label: c.title })) : [])
    : seenCases.map((c) => ({ id: c, label: c }));
  const [openGroups, setOpenGroups] = useState<Set<string>>(new Set());
  const [openAlert, setOpenAlert] = useState<string | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const ids = useId();
  // A bookmarked alert (02C) arrives as router state after the server confirmed access: expand it once loaded.
  const focusId = (useLocation().state as { alertId?: string } | null)?.alertId;
  const [focused, setFocused] = useState(false);
  useEffect(() => {
    if (focused || !focusId || queue.state !== "ok") return;
    setFocused(true);
    const g = queue.value.groups.find((x) => x.alerts.some((a) => a.alert_id === focusId));
    if (!g) return;
    setOpenGroups((s) => new Set(s).add(groupKey(g)));
    setOpenAlert(focusId);
  }, [focused, focusId, queue]);

  const toggle = <T,>(set: Set<T>, v: T) => {
    const next = new Set(set);
    if (next.has(v)) next.delete(v);
    else next.add(v);
    return next;
  };
  const setFilter = (patch: QueueFilters) => {
    setFilters({ ...filters, ...patch });
    setSelected(new Set());
  };

  return (
    <Page title="Alerts">
      <form className="inline-form" aria-label="Alert filters" onSubmit={(e) => e.preventDefault()}>
        <label htmlFor={`${ids}-case`}>Case</label>
        <select id={`${ids}-case`} value={filters.case_id ?? ""} onChange={(e) => setFilter({ case_id: e.target.value || undefined })}>
          <option value="">All my cases</option>
          {caseOptions.map((c) => <option key={c.id} value={c.id}>{c.label}</option>)}
        </select>
        <label htmlFor={`${ids}-status`}>Status</label>
        <select id={`${ids}-status`} value={filters.status?.[0] ?? ""}
                onChange={(e) => setFilter({ status: e.target.value ? [e.target.value as AlertStatus] : undefined })}>
          <option value="">Any</option>
          {STATUSES.map((s) => <option key={s} value={s}>{STATUS_LABEL[s]}</option>)}
        </select>
        <label htmlFor={`${ids}-assignee`}>Assignee</label>
        <select id={`${ids}-assignee`} value={filters.assignee ?? ""} onChange={(e) => setFilter({ assignee: e.target.value || undefined })}>
          <option value="">Anyone</option>
          <option value="me">Assigned to me</option>
          <option value="unassigned">Unassigned</option>
        </select>
        <label htmlFor={`${ids}-mode`}>Mode</label>
        <select id={`${ids}-mode`} value={filters.mode ?? ""} onChange={(e) => setFilter({ mode: (e.target.value || undefined) as AlertMode | undefined })}>
          <option value="">Any</option>
          <option value="test">Test (local drafts)</option>
          <option value="production">Production</option>
        </select>
      </form>
      <SavedViews list="alerts" filters={toView(filters)} onApply={(v) => { setFilters(fromView(v)); setSelected(new Set()); }} />
      <Result load={queue} retry={reload}>
        {(q) => (
          <>
            {!q.production_enabled && (
              <p className="notice notice-muted" role="status">
                Production alerts are off for this deployment until the owner authorizes them. Alerts here are local test
                drafts: nothing is published, notified or opened as an external case.
              </p>
            )}
            {q.total === 0 ? (
              <EmptyState title={Object.values(filters).some(Boolean) ? "No alerts match these filters" : "No alerts in your cases"}>
                <p>An analyst raises a manual alert, with a reason, from a retained finding or from events selected in an investigation's evidence drawer.</p>
                <p><Link to="/findings">Open the findings</Link> or <Link to="/investigations">an investigation</Link> and use "Raise alert".</p>
              </EmptyState>
            ) : (
              <>
                <BulkBar alerts={q.groups.flatMap((g) => g.alerts)} selected={selected} onDone={reload}
                         onClear={() => setSelected(new Set())} />
                <div className="table-scroll">
                  <table className="data-table alert-queue">
                    <caption className="sr-only">Alerts grouped by subject, UTC day and rule ({q.total} alerts)</caption>
                    <thead>
                      <tr>
                        <th scope="col"><span className="sr-only">Select</span></th>
                        <th scope="col">Day (UTC)</th>
                        <th scope="col">Subject</th>
                        <th scope="col">Rule</th>
                        <th scope="col" className="num">Alerts</th>
                        <th scope="col">Status</th>
                      </tr>
                    </thead>
                    {q.groups.map((g) => {
                      const key = groupKey(g);
                      const open = openGroups.has(key);
                      const allChosen = g.alerts.every((a) => selected.has(a.alert_id));
                      return (
                        <tbody key={key} className="alert-group">
                          <tr>
                            <td>
                              <input type="checkbox" aria-label={`Select all ${g.count} alerts of ${g.subject_ref ?? "no subject"} on ${g.day}`}
                                     checked={allChosen} onChange={() => {
                                       const next = new Set(selected);
                                       for (const a of g.alerts) if (allChosen) next.delete(a.alert_id); else next.add(a.alert_id);
                                       setSelected(next);
                                     }} />
                            </td>
                            <td className="nowrap">
                              <button type="button" className="link-button" aria-expanded={open}
                                      onClick={() => setOpenGroups(toggle(openGroups, key))}>
                                {open ? "Hide" : "Show"} {g.day}
                              </button>
                            </td>
                            <td>{g.subject_ref ? <code>{g.subject_ref}</code> : <span className="unknown">not recorded</span>}</td>
                            <td>{g.rule === "manual" ? "Manual" : <code>{g.rule}</code>}</td>
                            <td className="num">{g.count}</td>
                            <td>
                              <span className="chip-row">
                                {Object.entries(g.by_status).map(([s, n]) => <span key={s} className="chip-note">{STATUS_LABEL[s as AlertStatus]}: {n}</span>)}
                              </span>
                            </td>
                          </tr>
                          {open && g.alerts.map((a) => (
                            <AlertRows key={a.alert_id} alert={a} chosen={selected.has(a.alert_id)} expanded={openAlert === a.alert_id}
                                       onChoose={() => setSelected(toggle(selected, a.alert_id))}
                                       onExpand={() => setOpenAlert(openAlert === a.alert_id ? null : a.alert_id)} onChanged={reload} />
                          ))}
                        </tbody>
                      );
                    })}
                  </table>
                </div>
              </>
            )}
          </>
        )}
      </Result>
    </Page>
  );
}

function AlertRows({ alert: a, chosen, expanded, onChoose, onExpand, onChanged }: {
  alert: Alert; chosen: boolean; expanded: boolean; onChoose: () => void; onExpand: () => void; onChanged: () => void;
}) {
  return (
    <>
      <tr className="alert-row" data-alert-id={a.alert_id}>
        <td><input type="checkbox" aria-label={`Select alert ${a.alert_id}`} checked={chosen} onChange={onChoose} /></td>
        <td colSpan={5}>
          <span className="chip-row">
            <button type="button" className="link-button" aria-expanded={expanded} onClick={onExpand}>
              {expanded ? "Hide details" : "Details"}
            </button>
            <StatusChip status={a.status} />
            <ModeChip mode={a.mode} />
            <span className="chip-note">by {a.author_name}, {formatUtc(a.created_at)}</span>
            <span className="chip-note">assignee: {a.assignee_name ?? "none"}</span>
            <span className="chip-note">{a.evidence.length} reference{a.evidence.length === 1 ? "" : "s"}</span>
            {a.notes.length > 0 && <span className="chip-note">{a.notes.length} note{a.notes.length === 1 ? "" : "s"}</span>}
          </span>
          <p className="alert-reason">{a.reason}</p>
        </td>
      </tr>
      {expanded && (
        <tr className="alert-detail-row">
          <td />
          <td colSpan={5}><AlertDetail alert={a} onChanged={onChanged} /></td>
        </tr>
      )}
    </>
  );
}

function AlertDetail({ alert: a, onChanged }: { alert: Alert; onChanged: () => void }) {
  // Links only where the account can open the page (a reviewer-only account reads alerts, not case content).
  const canReadCase = useCan("cases.read");
  const canReadRun = useCan("investigations.read");
  const [evidence, retry] = useLoad(useCallback((s: AbortSignal) => alertsApi.evidence(a.alert_id, s), [a.alert_id]));
  return (
    <section className="alert-detail" aria-label={`Alert ${a.alert_id}`}>
      <BookmarkButton kind="alert" targetId={a.alert_id} label={`${a.subject_ref ?? "no subject"} · ${a.day}`} />
      <dl className="facts">
        <dt>Alert</dt><dd><code>{a.alert_id}</code></dd>
        <dt>Period</dt><dd>{periodText(a.period)}</dd>
        <dt>Basis</dt>
        <dd>
          {a.finding_id
            ? (canReadCase ? <Link to={`/findings/${encodeURIComponent(a.finding_id)}`}>Finding {a.finding_id}, version {a.finding_version}</Link>
              : <>Finding {a.finding_id}, version {a.finding_version}</>)
            : "Events selected in the investigation"}
          {canReadRun && <>{" "}(<Link to={`/investigations/${encodeURIComponent(a.job_id)}`}>open the investigation</Link>)</>}
        </dd>
        <dt>Updated</dt><dd>{formatUtc(a.updated_at)}</dd>
      </dl>
      <h3>Evidence</h3>
      <p className="hint">Each reference is looked up again at the source now; record content is not stored.</p>
      <Result load={evidence} retry={retry}>
        {(t) => (
          <>
            <ul className="evidence-list" aria-label="Alert evidence">
              {t.items.map((it) => (
                <li key={`${it.ref.source_id}|${refText(it.ref)}`}>
                  <code>{it.ref.source_id}</code> <code>{refText(it.ref)}</code>
                  <EvidenceStatusChip status={it.status} reason={it.reason} />
                  {it.event && <span className="chip-note">{eventSummary(it.event)}</span>}
                  {it.link && <SourceJump link={it.link} />}
                </li>
              ))}
            </ul>
            {t.total > t.items.length && <p className="hint">Showing {t.items.length} of {t.total} references.</p>}
          </>
        )}
      </Result>
      <Review alert={a} onChanged={onChanged} />
      <h3>Notes</h3>
      {a.notes.length === 0 ? <p className="muted">No notes.</p> : (
        <ul className="plain-list" aria-label="Notes">
          {a.notes.map((n) => <li key={n.note_id}><span className="chip-note">{n.author_name}, {formatUtc(n.created_at)}</span> {n.text}</li>)}
        </ul>
      )}
      <NoteForm alertId={a.alert_id} onChanged={onChanged} />
    </section>
  );
}

function useAction() {
  const [state, setState] = useState<{ busy: boolean; failure?: Failure }>({ busy: false });
  const run = async (fn: () => Promise<unknown>, after: () => void) => {
    setState({ busy: true });
    try {
      await fn();
      setState({ busy: false });
      after();
    } catch (err) {
      setState({ busy: false, failure: describeError(err) });
    }
  };
  return [state, run] as const;
}

/** Assignee and status: alert reviewers only (21B). Other roles see nothing here; the server enforces regardless. */
function Review(props: { alert: Alert; onChanged: () => void }) {
  return useCan("alerts.review") ? <ReviewControls {...props} /> : null;
}

function ReviewControls({ alert: a, onChanged }: { alert: Alert; onChanged: () => void }) {
  const [reviewers] = useLoad(useCallback((s: AbortSignal) => alertsApi.reviewers(a.case_id, s), [a.case_id]));
  const [state, run] = useAction();
  const ids = useId();
  return (
    <div className="inline-form" aria-label="Review">
      <label htmlFor={`${ids}-assign`}>Assignee</label>
      <select id={`${ids}-assign`} value={a.assignee ?? ""} disabled={state.busy}
              onChange={(e) => run(() => alertsApi.assign(a.alert_id, e.target.value || null), onChanged)}>
        <option value="">Unassigned</option>
        {a.assignee && !(reviewers.state === "ok" && reviewers.value.some((r) => r.user_id === a.assignee)) &&
          <option value={a.assignee}>{a.assignee_name ?? a.assignee}</option>}
        {reviewers.state === "ok" && reviewers.value.map((r) => <option key={r.user_id} value={r.user_id}>{r.username}</option>)}
      </select>
      <label htmlFor={`${ids}-status`}>Move to</label>
      <select id={`${ids}-status`} value="" disabled={state.busy}
              onChange={(e) => e.target.value && run(() => alertsApi.setStatus(a.alert_id, e.target.value as AlertStatus), onChanged)}>
        <option value="">Choose a status</option>
        {TRANSITIONS[a.status].map((s) => <option key={s} value={s}>{STATUS_LABEL[s]}</option>)}
      </select>
      {reviewers.state === "ok" && reviewers.value.length === 0 &&
        <span className="hint">No case member holds the alert reviewer role.</span>}
      {state.failure && <span className="error-text" role="alert"><ErrorText error={state.failure} /></span>}
    </div>
  );
}

function NoteForm({ alertId, onChanged }: { alertId: string; onChanged: () => void }) {
  const [text, setText] = useState("");
  const [state, run] = useAction();
  const ids = useId();
  function submit(e: FormEvent) {
    e.preventDefault();
    if (text.trim()) run(() => alertsApi.addNote(alertId, text.trim()), () => { setText(""); onChanged(); });
  }
  return (
    <form className="inline-form" onSubmit={submit}>
      <label htmlFor={`${ids}-note`}>Add note</label>
      <input id={`${ids}-note`} value={text} maxLength={2000} onChange={(e) => setText(e.target.value)} />
      <button type="submit" className="button" disabled={state.busy || !text.trim()}>Add note</button>
      {state.failure && <span className="error-text" role="alert"><ErrorText error={state.failure} /></span>}
    </form>
  );
}

function BulkBar({ alerts, selected, onDone, onClear }: {
  alerts: Alert[]; selected: Set<string>; onDone: () => void; onClear: () => void;
}) {
  const canReview = useCan("alerts.review");
  const canNote = useCan("alerts.create") || canReview;
  const actions = ([["status", "Change status"], ["assign", "Assign"], ["note", "Add note"]] as const)
    .filter(([a]) => (a === "note" ? canNote : canReview));
  const [action, setAction] = useState<BulkAction["action"]>(canReview ? "status" : "note");
  const [value, setValue] = useState("");
  const [result, setResult] = useState<BulkResult | null>(null);
  const [state, run] = useAction();
  const [reviewers, setReviewers] = useState<{ user_id: string; username: string }[]>([]);
  const ids = useId();
  const chosen = useMemo(() => alerts.filter((a) => selected.has(a.alert_id)), [alerts, selected]);
  const caseIds = useMemo(() => [...new Set(chosen.map((a) => a.case_id))].sort().join(","), [chosen]);

  useEffect(() => {
    if (action !== "assign" || !caseIds) return;
    const ctrl = new AbortController();
    Promise.all(caseIds.split(",").map((c) => alertsApi.reviewers(c, ctrl.signal))).then(
      (lists) => setReviewers([...new Map(lists.flat().map((r) => [r.user_id, r])).values()]),
      () => setReviewers([]),
    );
    return () => ctrl.abort();
  }, [action, caseIds]);

  if (actions.length === 0) return null;
  if (selected.size === 0)
    return <p className="hint">{canReview ? "Select alerts to assign, change status or add a note to several at once." : "Select alerts to add a note to several at once."}</p>;
  const body = (): BulkAction =>
    action === "assign" ? { action, assignee: value || null } : action === "status" ? { action, status: value as AlertStatus } : { action, text: value.trim() };
  const ready = action === "assign" || (action === "status" ? value !== "" : value.trim() !== "");
  return (
    <form className="inline-form bulk-bar" aria-label="Bulk actions" onSubmit={(e) => {
      e.preventDefault();
      if (!ready) return;
      setResult(null);
      run(async () => setResult(await alertsApi.bulk([...selected], body())), onDone);
    }}>
      <strong>{selected.size} selected</strong>
      <label htmlFor={`${ids}-action`}>Action</label>
      <select id={`${ids}-action`} value={action} onChange={(e) => { setAction(e.target.value as BulkAction["action"]); setValue(""); }}>
        {actions.map(([a, label]) => <option key={a} value={a}>{label}</option>)}
      </select>
      {action === "status" && (
        <select aria-label="New status" value={value} onChange={(e) => setValue(e.target.value)}>
          <option value="">Choose a status</option>
          {STATUSES.filter((s) => s !== "draft" && s !== "open").map((s) => <option key={s} value={s}>{STATUS_LABEL[s]}</option>)}
        </select>
      )}
      {action === "assign" && (
        <select aria-label="Assignee" value={value} onChange={(e) => setValue(e.target.value)}>
          <option value="">Unassigned</option>
          {reviewers.map((r) => <option key={r.user_id} value={r.user_id}>{r.username}</option>)}
        </select>
      )}
      {action === "note" && <input aria-label="Note" value={value} maxLength={2000} onChange={(e) => setValue(e.target.value)} />}
      <button type="submit" className="button button-primary" disabled={state.busy || !ready}>{state.busy ? "Applying…" : "Apply"}</button>
      <button type="button" className="button" onClick={onClear}>Clear selection</button>
      {state.failure && <span className="error-text" role="alert"><ErrorText error={state.failure} /></span>}
      {result && (
        <div role="status" className="bulk-result">
          Applied to {result.succeeded} of {result.results.length}.
          {result.failed > 0 && (
            <ul className="plain-list" aria-label="Refused alerts">
              {result.results.filter((r) => !r.ok).map((r) => <li key={r.alert_id}><code>{r.alert_id}</code> <code className="error-code">{r.code}</code></li>)}
            </ul>
          )}
        </div>
      )}
    </form>
  );
}
