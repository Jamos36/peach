// Budget stop (10C): when a run stopped on a budget or a server limit, show what was measured against which limit,
// which windows remain, and offer a resume scoped to those windows (committed windows are skipped; spent counters
// carry over). Source or model budgets can be raised first (05C revision; the model budgets of 07C for a model budget stop). Nothing resumes on its own.

import { useCallback, useState, type FormEvent } from "react";
import { api, describeError, type BudgetsView, type JobState, type WindowCoverage } from "../../api/client";
import { review } from "../../api/review";
import { useLoad, type Load } from "../../components/Load";
import { Chip, ErrorText } from "../../components/ui";
import { REVISABLE, emptyRevision, spentFor, validateRevision, windowsText, type RevErrors, type RevValues } from "../runControlModel";
import { budgetStop, spendRows, type StopKind } from "./model";

const NUM = new Intl.NumberFormat(undefined);
const n = (v: number | null) => (v === null ? <span className="unknown">unknown</span> : <span className="tabular">{NUM.format(v)}</span>);

const TITLE: Record<StopKind, string> = {
  source_budget: "Stopped at a source budget",
  inference_budget: "Stopped at the model budget",
  server_limit: "Paused at a server limit",
};

const value = <T,>(l: Load<T>): T | null => (l.state === "ok" ? l.value : null);

export function BudgetStop({ jobId, state, errorCode, reason, windowsCommitted, windowsTotal, onChanged }: {
  jobId: string; state: JobState; errorCode: string | null; reason: string | null;
  windowsCommitted: number; windowsTotal: number | null; onChanged: () => void;
}) {
  const kind = budgetStop({ state, error_code: errorCode });
  if (!kind) return null;
  return <Banner jobId={jobId} kind={kind} code={errorCode!} note={reason} committed={windowsCommitted} total={windowsTotal} onChanged={onChanged} />;
}

function Banner({ jobId, kind, code, note, committed, total, onChanged }: {
  jobId: string; kind: StopKind; code: string; note: string | null; committed: number; total: number | null; onChanged: () => void;
}) {
  const [budgets, reloadBudgets] = useLoad(useCallback((s: AbortSignal) => api.budgets(jobId, s), [jobId]));
  const [usage] = useLoad(useCallback((s: AbortSignal) => review.usage(jobId, s), [jobId]));
  const [coverage] = useLoad(useCallback((s: AbortSignal) => api.coverage(jobId, s), [jobId]));
  const [open, setOpen] = useState(false);
  const b = value(budgets);
  const remaining: WindowCoverage[] = value(coverage)?.windows.filter((w) => w.state === "not_committed") ?? [];
  const rows = spendRows(b, kind === "inference_budget" || value(usage)?.budget.tokens != null ? value(usage) : null);
  const left = total === null ? null : Math.max(total - committed, 0);

  return (
    <section className="callout budget-stop" aria-labelledby="bs-h">
      <h2 id="bs-h">{TITLE[kind]}</h2>
      <p>
        <Chip tone="warn">{code}</Chip> {windowsText(committed, total)} windows committed and kept.{" "}
        {left === null ? "The number of remaining windows is not measured." : `${left} window${left === 1 ? "" : "s"} not committed.`}
        {note && <> <span className="chip-note">{note}</span></>}
      </p>
      {rows.length > 0 && (
        <table className="data-table compact" aria-label="Measured spend and limits">
          <thead><tr><th scope="col">Budget</th><th scope="col" className="num">Spent (measured)</th><th scope="col" className="num">Limit</th></tr></thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.label} data-at-limit={r.limit !== null && r.spent !== null && r.spent >= r.limit || undefined}>
                <td>{r.label}</td><td className="num">{n(r.spent)}</td>
                <td className="num">{r.limit === null ? <span className="unknown">none set</span> : n(r.limit)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {remaining.length > 0 && (
        <p className="hint">
          Remaining UTC days: {remaining.slice(0, 14).map((w) => <code key={`${w.source_id}|${w.start}`}>{w.start.slice(0, 10)}{remaining.some((x) => x.source_id !== w.source_id) ? ` ${w.source_id}` : ""}</code>)}
          {remaining.length > 14 && <> and {remaining.length - 14} more</>}
        </p>
      )}
      {(kind === "source_budget" || kind === "inference_budget") && !open && (
        <div className="form-actions">
          <button type="button" className="button button-primary" disabled={!b?.can_revise} onClick={() => setOpen(true)}>Resume with revised budget…</button>
          {b && !b.can_revise && <span className="chip-note">Budgets cannot be revised in state {b.state}.</span>}
        </div>
      )}
      {(kind === "source_budget" || kind === "inference_budget") && open && b && (
        <ReviseAndResume jobId={jobId} view={b} remaining={left} model={kind === "inference_budget"} onCancel={() => setOpen(false)}
                         onDone={() => { setOpen(false); reloadBudgets(); onChanged(); }} />
      )}
      {kind === "server_limit" && <ResumeOnly jobId={jobId} remaining={left} onDone={onChanged} />}
    </section>
  );
}

function ResumeOnly({ jobId, remaining, onDone }: { jobId: string; remaining: number | null; onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<ReturnType<typeof describeError> | null>(null);
  return (
    <>
      <p className="hint">This limit is a server setting (operator). Resume once it has been raised; the run continues with the windows not yet committed.</p>
      <div className="form-actions">
        <button type="button" className="button" disabled={busy} onClick={async () => {
          setBusy(true); setFailure(null);
          try { await api.resume(jobId); onDone(); } catch (err) { setFailure(describeError(err)); } finally { setBusy(false); }
        }}>{remaining === null ? "Resume remaining windows" : `Resume the ${remaining} remaining windows`}</button>
      </div>
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
    </>
  );
}

const MODEL_KEYS = new Set(["max_tokens", "max_model_requests"]);

/** `model`: a model budget stop offers only the model budgets (07C), which revisions may raise like the others. */
function ReviseAndResume({ jobId, view, remaining, model = false, onCancel, onDone }: {
  jobId: string; view: BudgetsView; remaining: number | null; model?: boolean; onCancel: () => void; onDone: () => void;
}) {
  const fields = REVISABLE.filter((b) => MODEL_KEYS.has(b.key) === model);
  const [values, setValues] = useState<RevValues>(emptyRevision());
  const [reason, setReason] = useState("");
  const [errors, setErrors] = useState<RevErrors>({});
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<{ step: "revise" | "resume"; error: ReturnType<typeof describeError> } | null>(null);
  const [revised, setRevised] = useState(false); // revision saved, resume failed: retry resume only

  async function submit(e: FormEvent) {
    e.preventDefault();
    setFailure(null);
    if (!revised) {
      const { errors: errs, body } = validateRevision(view, values, reason);
      setErrors(errs);
      if (!body) return;
      setBusy(true);
      try {
        await api.reviseBudgets(jobId, body);
        setRevised(true);
      } catch (err) {
        setFailure({ step: "revise", error: describeError(err) });
        setBusy(false);
        return;
      }
    }
    setBusy(true);
    try {
      await api.resume(jobId);
      onDone();
    } catch (err) {
      setFailure({ step: "resume", error: describeError(err) });
    } finally {
      setBusy(false);
    }
  }

  const scope = remaining === null ? "the windows not yet committed" : `the ${remaining} windows not yet committed`;
  return (
    <form className="form" onSubmit={submit} aria-label="Revise budget and resume" noValidate>
      <p className="hint">Raise only the limits that stopped the run. The run then resumes {scope}; committed windows are skipped and spent counters carry over.</p>
      {!revised && (
        <div className="form-grid">
          {fields.map(({ key, label, spent }) => (
            <div className="field" key={key}>
              <label htmlFor={`bs-${key}`}>{label}</label>
              <input id={`bs-${key}`} inputMode="numeric" value={values[key]} aria-invalid={!!errors[key] || undefined}
                     aria-describedby={`bs-${key}-h`} onChange={(e) => setValues({ ...values, [key]: e.target.value })} />
              <span id={`bs-${key}-h`} className="hint">
                Current {view.current[key] ?? "none"}; spent {spentFor(view, key) ?? "unknown"} ({spent}).
              </span>
              {errors[key] && <span className="field-error">{errors[key]}</span>}
            </div>
          ))}
          <div className="field field-wide">
            <label htmlFor="bs-reason">Reason for the revision</label>
            <input id="bs-reason" value={reason} aria-invalid={!!errors.reason || undefined} onChange={(e) => setReason(e.target.value)} />
            {errors.reason && <span className="field-error">{errors.reason}</span>}
          </div>
        </div>
      )}
      {revised && <p role="status">Budget revision saved. The resume did not go through; try again.</p>}
      {errors.form && <p className="field-error">{errors.form}</p>}
      {failure && (
        <p className="error-text" role="alert">
          {failure.step === "revise" ? "The revision was not saved: " : "Not resumed: "}<ErrorText error={failure.error} />
        </p>
      )}
      <div className="form-actions">
        <button type="submit" className="button button-primary" disabled={busy}>{revised ? "Resume" : "Save revision and resume"}</button>
        <button type="button" className="link-button" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}
