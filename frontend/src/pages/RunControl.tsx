// Run control (05C): pause, resume and end with honest pending states; per-subject progress with measured
// counts (unknown totals stay unknown, no percentages); per-subject coverage gaps by day; budget revisions.
import { useCallback, useEffect, useState, type FormEvent } from "react";
import {
  api,
  describeError,
  type BudgetsView,
  type JobState,
  type RunControl,
  type SubjectProgress,
  type SubjectWindow,
} from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Result, useLoad } from "../components/Load";
import { Chip, ErrorText } from "../components/ui";
import { formatUtc } from "./investigationForm";
import {
  CANCELLABLE,
  REVISABLE,
  RESUMABLE,
  SUBJECT_STATE_TEXT,
  emptyRevision,
  gapCount,
  phase,
  spentFor,
  validateRevision,
  windowsText,
  type RevErrors,
  type RevValues,
} from "./runControlModel";

type Failure = ReturnType<typeof describeError>;
const POLL_MS = 5000;
const ACTIVE: JobState[] = ["queued", "running"];
const NUM = new Intl.NumberFormat(undefined);

function Measured({ value }: { value: number | null | undefined }) {
  return value === null || value === undefined ? <span className="unknown">unknown</span> : <span className="tabular">{NUM.format(value)}</span>;
}

/** Poll `reload` while the run is active or a request is pending. */
function usePoll(active: boolean, reload: () => void) {
  useEffect(() => {
    if (!active) return;
    const t = setInterval(reload, POLL_MS);
    return () => clearInterval(t);
  }, [active, reload]);
}

// Actions ----------------------------------------------------------------------------------------------------

/** Pause, resume and end. `fallback` is the state known from the run record when control cannot be read. */
export function RunActions({ jobId, fallback, onChanged }: { jobId: string; fallback: JobState; onChanged: () => void }) {
  const fetchControl = useCallback((s: AbortSignal) => api.control(jobId, s), [jobId]);
  const [load, reload] = useLoad(fetchControl);
  const [latest, setLatest] = useState<RunControl | null>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<Failure | null>(null);
  const c: RunControl | null = latest ?? (load.state === "ok" ? load.value : null);
  const state = c?.state ?? fallback;
  const p = c ? phase(c) : "idle";
  usePoll(ACTIVE.includes(state) || p !== "idle", useCallback(() => { setLatest(null); reload(); }, [reload]));

  async function act(fn: () => Promise<RunControl | unknown>) {
    setBusy(true);
    setFailure(null);
    try {
      const out = await fn();
      if (out && typeof out === "object" && "pause_requested" in out) setLatest(out as RunControl);
      else { setLatest(null); reload(); }
      onChanged();
    } catch (err) {
      setFailure(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  const canPause = c ? c.can_pause && p === "idle" : false;
  return (
    <>
      <div className="form-actions" aria-label="Run actions">
        {canPause && (
          <button type="button" className="button" disabled={busy} onClick={() => act(() => api.pause(jobId))}>Pause</button>
        )}
        {RESUMABLE.includes(state) && (
          <button type="button" className="button" disabled={busy} onClick={() => act(() => api.resume(jobId))}>Resume</button>
        )}
        {CANCELLABLE.includes(state) && (
          <button type="button" className="button" disabled={busy || p === "cancel_pending"} onClick={() => act(() => api.cancel(jobId))}>
            End run
          </button>
        )}
        {(state === "complete" || state === "partial" || state === "cancelled") && (
          <span className="chip-note">Run ended ({state}); nothing left to stop.</span>
        )}
        <button type="button" className="link-button" onClick={() => { setLatest(null); reload(); onChanged(); }}>Refresh</button>
      </div>
      {p === "pause_pending" && (
        <p className="notice notice-muted" role="status">
          <Chip tone="warn">Pause requested</Chip> Waiting for the worker: it stops at the next window boundary and keeps
          every committed window. The run shows Paused once the worker confirms.
        </p>
      )}
      {p === "cancel_pending" && (
        <p className="notice notice-muted" role="status"><Chip tone="warn">Cancel requested</Chip> Waiting for the worker to stop the run.</p>
      )}
      {state === "paused" && c?.error_code && (
        <p className="hint">Paused ({c.error_code === "analyst_paused" ? "by an analyst" : <code>{c.error_code}</code>}). Resume skips committed windows; spent budgets carry over.</p>
      )}
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
    </>
  );
}

// Per-subject progress ---------------------------------------------------------------------------------------

const SUBJECT_TONE: Record<SubjectProgress["state"], "ok" | "warn" | "off"> = {
  waiting: "off", in_progress: "ok", finished: "ok", stopped: "warn",
};

export function SubjectProgressPanel({ jobId, active, onOpenTimeline }:
  { jobId: string; active: boolean; onOpenTimeline: (subject: string) => void }) {
  const fetchSubjects = useCallback((s: AbortSignal) => api.subjects(jobId, s), [jobId]);
  const [load, reload] = useLoad(fetchSubjects);
  const [open, setOpen] = useState<string | null>(null);
  usePoll(active, reload);

  const columns: Column<SubjectProgress>[] = [
    { key: "subject", header: "Subject", value: (s) => s.subject_ref, render: (s) => <code>{s.subject_ref}</code> },
    { key: "state", header: "State", value: (s) => SUBJECT_STATE_TEXT[s.state],
      render: (s) => <Chip tone={SUBJECT_TONE[s.state]}>{SUBJECT_STATE_TEXT[s.state]}</Chip> },
    { key: "windows", header: "Windows committed", value: (s) => s.windows_committed,
      render: (s) => <span className="tabular">{windowsText(s.windows_committed, s.windows_total)}</span> },
    { key: "examined", header: "Examined", value: (s) => s.windows_examined, numeric: true },
    { key: "gaps", header: "Gaps", value: (s) => gapCount(s), numeric: true },
    { key: "events", header: "Events (examined windows)", value: (s) => s.events, numeric: true },
    { key: "review", header: "Review", value: (s) => s.subject_ref, render: (s) => (
      <span className="chip-row">
        <button type="button" className="link-button" aria-expanded={open === s.subject_ref}
                onClick={() => setOpen(open === s.subject_ref ? null : s.subject_ref)}>
          Gaps by day<span className="sr-only"> for {s.subject_ref}</span>
        </button>
        <button type="button" className="link-button" onClick={() => onOpenTimeline(s.subject_ref)}>
          Timeline<span className="sr-only"> for {s.subject_ref}</span>
        </button>
      </span>) },
  ];

  return (
    <Result load={load} retry={reload}>
      {(v) => v.expired ? (
        <p className="notice notice-muted" role="status">The run's retained counts have expired under the retention policy.</p>
      ) : (
        <>
          <p className="hint">
            Each window covers every subject of its source, so a subject's total is the run's measured window total
            {v.windows_total === null ? ", which is not measured yet" : ""}. A gap is a window not examined for the
            subject, never zero activity. Committed windows can be reviewed while the rest of the run continues.
          </p>
          {v.windows_without_subject_detail > 0 && (
            <p className="unknowns">
              {v.windows_without_subject_detail} committed {v.windows_without_subject_detail === 1 ? "window has" : "windows have"} no
              per-subject detail; subject counts below exclude {v.windows_without_subject_detail === 1 ? "it" : "them"}.
            </p>
          )}
          <DataTable caption="Progress by subject" columns={columns} rows={v.subjects} rowKey={(s) => s.subject_ref}
                     filterLabel="Filter subjects" empty={<p>The run names no subjects.</p>} />
          {open && <SubjectGaps key={open} jobId={jobId} subject={open} active={active} />}
        </>
      )}
    </Result>
  );
}

const GAP_TEXT: Record<string, string> = {
  not_committed: "Not committed", unknown: "Unknown", truncated: "Truncated", absent: "Absent", failed: "Failed",
  unauthorized: "Unauthorized", sampled: "Sampled",
};

function SubjectGaps({ jobId, subject, active }: { jobId: string; subject: string; active: boolean }) {
  const fetchDays = useCallback((s: AbortSignal) => api.subjectDays(jobId, subject, s), [jobId, subject]);
  const [load, reload] = useLoad(fetchDays);
  usePoll(active, reload);
  const columns: Column<SubjectWindow>[] = [
    { key: "day", header: "Day (UTC)", value: (w) => w.start, render: (w) => <span className="nowrap">{formatUtc(w.start)}</span> },
    { key: "source", header: "Source", value: (w) => w.source_id, render: (w) => <code>{w.source_id}</code> },
    { key: "state", header: "Coverage", value: (w) => w.state, render: (w) => (
      <Chip tone={w.state === "not_committed" && active ? "off" : "danger"}>
        {w.state === "not_committed" && active ? "Pending" : GAP_TEXT[w.state] ?? w.state}
      </Chip>) },
    { key: "reason", header: "Reason", value: (w) => w.reason },
  ];
  return (
    <section className="panel" aria-label={`Coverage gaps for ${subject}`}>
      <h3>Coverage gaps for <code>{subject}</code></h3>
      <Result load={load} retry={reload}>
        {(d) => {
          const gaps = d.windows.filter((w) => w.state !== "examined");
          const examined = d.windows.length - gaps.length;
          return (
            <>
              <p className="hint">{examined} {examined === 1 ? "window" : "windows"} examined for this subject. Pending windows are not gaps until the run stops.</p>
              <DataTable caption={`Windows not examined for ${subject}`} columns={columns} rows={gaps}
                         rowKey={(w) => `${w.source_id}|${w.start}`} empty={<p>No gaps recorded for this subject.</p>} />
            </>
          );
        }}
      </Result>
    </section>
  );
}

// Budgets ----------------------------------------------------------------------------------------------------

export function BudgetPanel({ jobId, state }: { jobId: string; state: JobState }) {
  const fetchBudgets = useCallback((s: AbortSignal) => api.budgets(jobId, s), [jobId]);
  const [load, reload] = useLoad(fetchBudgets);
  usePoll(ACTIVE.includes(state), reload);
  // reload when the run state changes (e.g. paused after a pending request)
  useEffect(() => { reload(); }, [state, reload]);
  return (
    <section className="panel" aria-labelledby="budget-title">
      <h2 id="budget-title">Budgets</h2>
      <Result load={load} retry={reload}>{(v) => <BudgetBody view={v} onRevised={reload} />}</Result>
    </section>
  );
}

function limit(v: number | null | undefined) {
  return v === null || v === undefined ? <span className="muted">Not set</span> : <span className="tabular">{NUM.format(v)}</span>;
}

function BudgetBody({ view, onRevised }: { view: BudgetsView; onRevised: () => void }) {
  return (
    <>
      <table className="data-table">
        <caption className="sr-only">Limits and measured spend</caption>
        <thead><tr><th scope="col">Budget</th><th scope="col">In the plan</th><th scope="col">Current</th><th scope="col">Spent (measured)</th></tr></thead>
        <tbody>
          {REVISABLE.map((b) => (
            <tr key={b.key}>
              <th scope="row">{b.label}</th>
              <td>{limit(view.original[b.key])}</td>
              <td>{limit(view.current[b.key])}</td>
              <td><Measured value={spentFor(view, b.key)} /> <span className="chip-note">{b.spent}</span></td>
            </tr>
          ))}
        </tbody>
      </table>
      {view.sources.length > 0 && (
        <table className="data-table">
          <caption>Spent per source</caption>
          <thead><tr><th scope="col">Source</th><th scope="col">Queries</th><th scope="col">Transfer bytes</th></tr></thead>
          <tbody>
            {view.sources.map((s) => (
              <tr key={s.source_id}>
                <th scope="row"><code>{s.source_id}</code></th>
                <td><Measured value={s.queries} /></td>
                <td><Measured value={s.transfer_bytes} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <p className="hint">Unknown: no call to that source has been counted for this run yet. The plan's limits and hash never change; revisions apply when the run next starts.</p>
      {view.can_revise ? <RevisionForm view={view} onRevised={onRevised} /> : (
        <p className="muted">{view.state === "running" ? "Pause the run to revise its budgets." : "The run has ended; its budgets can no longer change."}</p>
      )}
      {view.revisions.length > 0 && (
        <details>
          <summary>Revisions ({view.revisions.length})</summary>
          <ol className="check-list">
            {view.revisions.map((r) => (
              <li key={r.revision}>
                Revision {r.revision} by <code>{r.actor}</code> at {formatUtc(r.created_at)}: {r.reason}
                <span className="chip-note"> ({REVISABLE.map((b) => `${b.label.toLowerCase()} ${r.budgets[b.key] ?? "not set"}`).join(", ")})</span>
              </li>
            ))}
          </ol>
        </details>
      )}
    </>
  );
}

function RevisionForm({ view, onRevised }: { view: BudgetsView; onRevised: () => void }) {
  const [values, setValues] = useState<RevValues>(emptyRevision);
  const [reason, setReason] = useState("");
  const [errors, setErrors] = useState<RevErrors>({});
  const [failure, setFailure] = useState<Failure | null>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<number | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    const { errors: errs, body } = validateRevision(view, values, reason);
    setErrors(errs);
    setFailure(null);
    if (!body) return;
    setBusy(true);
    try {
      const out = await api.reviseBudgets(view.job_id, body);
      setDone(out.revision);
      setValues(emptyRevision());
      setReason("");
      onRevised();
    } catch (err) {
      setFailure(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="form" onSubmit={submit} noValidate aria-labelledby="revise-title">
      <h3 id="revise-title">Revise budgets</h3>
      <p className="hint">Limits can only be raised, or set where none was. Spent counters are never reset.</p>
      <div className="form-grid">
        {REVISABLE.map((b) => (
          <div className="field" key={b.key}>
            <label htmlFor={`rev-${b.key}`}>New {b.label.toLowerCase()}</label>
            <input id={`rev-${b.key}`} inputMode="numeric" value={values[b.key]} placeholder="Unchanged"
                   aria-invalid={errors[b.key] ? true : undefined} aria-describedby={errors[b.key] ? `rev-${b.key}-error` : undefined}
                   onChange={(e) => setValues({ ...values, [b.key]: e.target.value })} />
            {errors[b.key] && <span id={`rev-${b.key}-error`} className="field-error">{errors[b.key]}</span>}
          </div>
        ))}
        <div className="field field-wide">
          <label htmlFor="rev-reason">Reason for the revision</label>
          <input id="rev-reason" value={reason} maxLength={500} aria-invalid={errors.reason ? true : undefined}
                 aria-describedby={errors.reason ? "rev-reason-error" : undefined} onChange={(e) => setReason(e.target.value)} />
          {errors.reason && <span id="rev-reason-error" className="field-error">{errors.reason}</span>}
        </div>
      </div>
      {errors.form && <p className="error-text" role="alert">{errors.form}</p>}
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
      {done !== null && <p className="notice" role="status">Revision {done} recorded. It applies when the run next starts.</p>}
      <div className="form-actions">
        <button type="submit" className="button" disabled={busy}>{busy ? "Recording…" : "Record revision"}</button>
      </div>
    </form>
  );
}
