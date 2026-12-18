import { useEffect, useMemo, useState, type FormEvent, type ReactNode } from "react";
import { Link, useNavigate } from "react-router";
import {
  api,
  describeError,
  type CaseView,
  type EstimateView,
  type Scope,
  type SourceOption,
} from "../api/client";
import { useLoad, Result, type Load } from "../components/Load";
import { Chip, EmptyState, ErrorText, Page, SetupActions } from "../components/ui";
import { investigationBlocker, useModules } from "../modules";
import { MultiSubjectForm } from "./Selections";
import {
  BUDGET_FIELDS,
  dayCount,
  emptyForm,
  formatUtc,
  toDraft,
  utcInterval,
  validate,
  type Errors,
  type Field,
  type FormValues,
} from "./investigationForm";

export function NewInvestigation() {
  const blocker = investigationBlocker(useModules());
  return (
    <Page title="New investigation">
      {blocker ? (
        <EmptyState title="An investigation cannot start yet">
          <p>{blocker}</p>
          <SetupActions />
        </EmptyState>
      ) : (
        <SubjectModes />
      )}
    </Page>
  );
}

const MODE_KEY = "argus.newInvestigation.mode";
type FormMode = "guided" | "quick";

function storedMode(): FormMode {
  try {
    return localStorage.getItem(MODE_KEY) === "guided" ? "guided" : "quick";
  } catch {
    return "quick";
  }
}

function SubjectModes() {
  const [mode, setMode] = useState<"single" | "multi">("single");
  const [form, setForm] = useState<FormMode>(storedMode);
  function chooseForm(next: FormMode) {
    setForm(next);
    try {
      localStorage.setItem(MODE_KEY, next);
    } catch {
      // preference only; nothing to do when storage is unavailable
    }
  }
  return (
    <>
      <fieldset className="mode-switch" aria-label="Form mode">
        <legend>Form</legend>
        <label className="check">
          <input type="radio" name="form-mode" checked={form === "guided"} onChange={() => chooseForm("guided")} />
          Guided: one step at a time, with explanations
        </label>
        <label className="check">
          <input type="radio" name="form-mode" checked={form === "quick"} onChange={() => chooseForm("quick")} />
          Quick start: one compact form
        </label>
      </fieldset>
      <fieldset className="mode-switch" aria-label="Subjects">
        <legend>Subjects</legend>
        <label className="check">
          <input type="radio" name="subject-mode" checked={mode === "single"} onChange={() => setMode("single")} />
          One subject
        </label>
        <label className="check">
          <input type="radio" name="subject-mode" checked={mode === "multi"} onChange={() => setMode("multi")} />
          Several subjects (paste, CSV, random sample, another case, template)
        </label>
      </fieldset>
      {mode === "single" ? <SingleSourceForm key={form} guided={form === "guided"} /> : (
        <>
          {form === "guided" && <MultiGuide />}
          <MultiSubjectForm />
        </>
      )}
    </>
  );
}

/** Guided mode for several subjects: the order of the stages below and why each exists. */
function MultiGuide() {
  return (
    <section className="panel guide" aria-label="How a multi-subject run starts">
      <ol className="guide-steps">
        <li><strong>Subjects.</strong> Choose the case, then paste IDs, upload a CSV, draw a random sample or reuse a case. The server records duplicates and exclusions; nothing is widened.</li>
        <li><strong>Scope and sources.</strong> Request a scope naming exactly these subjects, the sources and the UTC days. Someone other than you approves it.</li>
        <li><strong>Interval.</strong> The run covers the approved interval in UTC day windows.</li>
        <li><strong>Budgets.</strong> Optional limits per source and for rows. A run that reaches one stops with partial results you can review, then revise and resume.</li>
        <li><strong>Launch.</strong> Runs are resumable. Each subject's windows can be reviewed as they are committed, while the run continues.</li>
      </ol>
    </section>
  );
}

/** Random idempotency key; works without a secure context (no crypto.randomUUID needed). */
export function newKey(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

type Failure = ReturnType<typeof describeError>;

function FieldError({ id, error }: { id: string; error?: string }) {
  return error ? <span id={id} className="field-error">{error}</span> : null;
}

/** Props for an input showing its validation state. */
function invalid(errors: Errors, shown: boolean, field: Field, hintId?: string) {
  const err = shown ? errors[field] : undefined;
  const describedBy = [hintId, err ? `${field}-error` : undefined].filter(Boolean).join(" ") || undefined;
  return { "aria-invalid": err ? true : undefined, "aria-describedby": describedBy } as const;
}

function SingleSourceForm({ guided = false }: { guided?: boolean }) {
  const navigate = useNavigate();
  const [cases, reloadCases] = useLoad(api.cases);
  const [sources, reloadSources] = useLoad(api.investigationSources);
  const [values, setValues] = useState<FormValues>(emptyForm);
  const [scopes, setScopes] = useState<Load<Scope[]> | null>(null);
  const [scopesAttempt, setScopesAttempt] = useState(0);
  const [shown, setShown] = useState(false);
  const [estimate, setEstimate] = useState<{ draftKey: string; view: EstimateView; launchKey: string } | null>(null);
  const [busy, setBusy] = useState<"estimate" | "launch" | null>(null);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [step, setStep] = useState(0);

  useEffect(() => {
    if (!values.caseId) return setScopes(null);
    const ctrl = new AbortController();
    setScopes({ state: "loading" });
    api.caseScopes(values.caseId, ctrl.signal).then(
      (value) => setScopes({ state: "ok", value }),
      (error: unknown) => !ctrl.signal.aborted && setScopes({ state: "error", error }),
    );
    return () => ctrl.abort();
  }, [values.caseId, scopesAttempt]);

  const scope = scopes?.state === "ok" ? scopes.value.find((s) => s.scope_id === values.scopeId) : undefined;
  const errors = validate(values, scope);
  const valid = Object.keys(errors).length === 0;
  const draftKey = useMemo(() => (valid ? JSON.stringify(toDraft(values)) : null), [valid, values]);
  const current = estimate && estimate.draftKey === draftKey ? estimate : null;

  function set<K extends keyof FormValues>(key: K, value: FormValues[K]) {
    setValues((v) => ({ ...v, [key]: value }));
    setFailure(null);
  }

  function chooseScope(scopeId: string) {
    const s = scopes?.state === "ok" ? scopes.value.find((x) => x.scope_id === scopeId) : undefined;
    setValues((v) => ({
      ...v,
      scopeId,
      sourceId: s && s.source_ids.length === 1 ? s.source_ids[0]! : v.sourceId,
      subjectId: s && s.subject_ids.length === 1 ? s.subject_ids[0]! : v.subjectId,
      from: v.from || (s ? s.interval.start.slice(0, 10) : ""),
      to: v.to || (s ? new Date(Date.parse(s.interval.end) - 1).toISOString().slice(0, 10) : ""),
    }));
    setFailure(null);
  }

  async function runEstimate(e: FormEvent) {
    e.preventDefault();
    setShown(true);
    if (!valid || !draftKey) return;
    setBusy("estimate");
    setFailure(null);
    try {
      const view = await api.estimate(toDraft(values));
      setEstimate({ draftKey, view, launchKey: newKey() });
    } catch (err) {
      setFailure(describeError(err));
    } finally {
      setBusy(null);
    }
  }

  async function launch() {
    if (!current || !valid) return;
    setBusy("launch");
    setFailure(null);
    try {
      const run = await api.launch(toDraft(values), current.launchKey);
      navigate(`/investigations/${encodeURIComponent(run.job_id)}`);
    } catch (err) {
      setFailure(describeError(err));
      setBusy(null);
    }
  }

  const interval = utcInterval(values.from, values.to);

  const caseField = (
    <div className="field">
      <label htmlFor="inv-case">Case</label>
      <Result load={cases} retry={reloadCases}>
        {(list) => (
          <select id="inv-case" value={values.caseId} {...invalid(errors, shown, "caseId")}
                  onChange={(e) => setValues({ ...emptyForm(), caseId: e.target.value, test: values.test })}>
            <option value="">{list.length ? "Choose a case" : "No case yet"}</option>
            {list.map((c) => <option key={c.case_id} value={c.case_id}>{c.title}</option>)}
          </select>
        )}
      </Result>
      <FieldError id="caseId-error" error={shown ? errors.caseId : undefined} />
      {cases.state === "ok" && cases.value.length === 0 && (
        <NewCase onCreated={(c) => { reloadCases(); set("caseId", c.case_id); }} />
      )}
    </div>
  );
  const scopeFields = (
    <>
      <div className="field">
        <label htmlFor="inv-scope">Approved scope</label>
        <select id="inv-scope" value={values.scopeId} disabled={scopes?.state !== "ok"}
                {...invalid(errors, shown, "scopeId", "inv-scope-hint")} onChange={(e) => chooseScope(e.target.value)}>
          <option value="">{scopeLabel(scopes)}</option>
          {scopes?.state === "ok" && scopes.value.map((s) => (
            <option key={s.scope_id} value={s.scope_id} disabled={s.status !== "approved"}>
              {s.purpose} ({s.status})
            </option>
          ))}
        </select>
        <span id="inv-scope-hint" className="hint">Only approved, unexpired scopes can be used. Nothing outside the scope is queried.</span>
        <FieldError id="scopeId-error" error={shown ? errors.scopeId : undefined} />
        {scopes?.state === "error" && (
          <p className="error-text" role="alert">
            <ErrorText error={describeError(scopes.error)} />{" "}
            <button type="button" className="link-button" onClick={() => setScopesAttempt((a) => a + 1)}>Retry</button>
          </p>
        )}
      </div>
      {scope && <ScopeSummary scope={scope} />}
      {values.caseId && scopes?.state === "ok" && (
        <ScopeRequestForm caseId={values.caseId} sources={sources.state === "ok" ? sources.value : []}
                          open={!scopes.value.some((s) => s.status === "approved")}
                          onRequested={() => setScopesAttempt((a) => a + 1)} />
      )}
    </>
  );
  const subjectField = (
    <div className="field">
      <label htmlFor="inv-subject">Subject ID</label>
      <input id="inv-subject" value={values.subjectId} autoComplete="off" spellCheck={false}
             {...invalid(errors, shown, "subjectId", "inv-subject-hint")} onChange={(e) => set("subjectId", e.target.value)} />
      <span id="inv-subject-hint" className="hint">One opaque authorized subject ID from the scope.</span>
      <FieldError id="subjectId-error" error={shown ? errors.subjectId : undefined} />
    </div>
  );
  const sourceField = (
    <div className="field">
      <label htmlFor="inv-source">Source</label>
      <Result load={sources} retry={reloadSources}>
        {(list) => (
          <select id="inv-source" value={values.sourceId} {...invalid(errors, shown, "sourceId")}
                  onChange={(e) => set("sourceId", e.target.value)}>
            <option value="">{list.length ? "Choose a source" : "No source configured"}</option>
            {list.map((s) => <SourceChoice key={s.id} source={s} scope={scope} />)}
          </select>
        )}
      </Result>
      <FieldError id="sourceId-error" error={shown ? errors.sourceId : undefined} />
    </div>
  );
  const intervalFields = (
    <>
      <div className="field">
        <label htmlFor="inv-from">First day (UTC)</label>
        <input id="inv-from" type="date" value={values.from} {...invalid(errors, shown, "from")}
               onChange={(e) => set("from", e.target.value)} />
        <FieldError id="from-error" error={shown ? errors.from : undefined} />
      </div>
      <div className="field">
        <label htmlFor="inv-to">Last day (UTC, included)</label>
        <input id="inv-to" type="date" value={values.to} {...invalid(errors, shown, "to")}
               onChange={(e) => set("to", e.target.value)} />
        <FieldError id="to-error" error={shown ? errors.to : undefined} />
      </div>
      <p className="field-wide utc-range" aria-live="polite">
        {interval ? (
          <>Queried interval: <strong>{formatUtc(interval.start)}</strong> up to <strong>{formatUtc(interval.end)}</strong> (exclusive), {dayCount(interval)} UTC {dayCount(interval) === 1 ? "day" : "days"}.</>
        ) : (
          <span className="muted">Choose the first and last UTC day. Days run from 00:00 to 24:00 UTC, whatever this browser's time zone.</span>
        )}
      </p>
    </>
  );
  const reasonField = (
    <div className="field field-wide">
      <label htmlFor="inv-reason">Reason</label>
      <textarea id="inv-reason" rows={2} value={values.reason} maxLength={500}
                {...invalid(errors, shown, "reason", "inv-reason-hint")} onChange={(e) => set("reason", e.target.value)} />
      <span id="inv-reason-hint" className="hint">Recorded with the run and in the audit trail.</span>
      <FieldError id="reason-error" error={shown ? errors.reason : undefined} />
    </div>
  );
  const budgetFields = (
    <>
      <p className="hint">Leave a budget empty to leave it unset. There are no built-in limits.</p>
      <div className="form-grid">
        {BUDGET_FIELDS.map((b) => (
          <div className="field" key={b.key}>
            <label htmlFor={`inv-${b.key}`}>{b.label}</label>
            <input id={`inv-${b.key}`} inputMode="numeric" value={values.budgets[b.key]} placeholder="Not set"
                   {...invalid(errors, shown, b.key, `inv-${b.key}-hint`)}
                   onChange={(e) => set("budgets", { ...values.budgets, [b.key]: e.target.value })} />
            <span id={`inv-${b.key}-hint`} className="hint">{b.hint}</span>
            <FieldError id={`${b.key}-error`} error={shown ? errors[b.key] : undefined} />
          </div>
        ))}
        <label className="check field-wide">
          <input type="checkbox" checked={values.test} onChange={(e) => set("test", e.target.checked)} />
          Test run: no alerts, notifications, publication or production cases
        </label>
      </div>
    </>
  );
  const failureText = failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>;
  const launchButton = (
    <div className="form-actions">
      <button type="button" className="button button-primary" disabled={busy !== null} onClick={launch}>
        {busy === "launch" ? "Launching…" : values.test ? "Launch test run" : "Launch run"}
      </button>
    </div>
  );
  const staleNote = estimate && !current && (
    <p className="notice notice-muted" role="status">The selection changed since the last estimate. Estimate again before launching.</p>
  );

  if (guided) {
    const stepFields: Field[] = (GUIDED_STEPS[step]?.fields ?? []) as Field[];
    const stepErrors = stepFields.filter((f) => errors[f]);
    const next = () => {
      if (stepErrors.length) return setShown(true);
      setShown(false);
      setStep((n) => n + 1);
    };
    const content = [
      <div className="form-grid" key="subjects">{caseField}{subjectField}</div>,
      <div className="form-grid" key="scope">
        {scopeFields}
        {shown && errors.subjectId && step === 1 && (
          <p className="error-text field-wide" role="alert">{errors.subjectId} Go back to Subjects to change it.</p>
        )}
      </div>,
      <div className="form-grid" key="sources">{sourceField}</div>,
      <div className="form-grid" key="interval">{intervalFields}{reasonField}</div>,
      <div key="budgets">{budgetFields}</div>,
      <div key="estimate">
        <div className="form-actions">
          <button type="submit" className="button" disabled={busy !== null}>
            {busy === "estimate" ? "Estimating…" : current ? "Estimate again" : "Estimate"}
          </button>
        </div>
        {current && <EstimatePanel view={current.view} />}
        {staleNote}
      </div>,
      <div key="launch">
        {current ? (
          <>
            <dl className="facts" aria-label="Run to launch">
              <dt>Subject</dt><dd><code>{values.subjectId.trim()}</code></dd>
              <dt>Source</dt><dd><code>{values.sourceId}</code></dd>
              <dt>Interval</dt><dd>{interval ? `${formatUtc(interval.start)} up to ${formatUtc(interval.end)} (exclusive)` : ""}</dd>
              <dt>UTC day windows</dt><dd className="tabular">{current.view.windows}</dd>
              <dt>Reason</dt><dd>{values.reason.trim()}</dd>
            </dl>
            {launchButton}
          </>
        ) : <p className="notice notice-muted" role="status">Estimate the current selection first (previous step).</p>}
      </div>,
    ];
    const last = step === GUIDED_STEPS.length - 1;
    return (
      <>
        <ol className="stepper" aria-label="Steps">
          {GUIDED_STEPS.map((st, i) => (
            <li key={st.id} aria-current={i === step ? "step" : undefined} className={i < step ? "done" : undefined}>
              {i < step ? <button type="button" className="link-button" onClick={() => setStep(i)}>{st.title}</button> : st.title}
            </li>
          ))}
        </ol>
        <form className="panel form" onSubmit={runEstimate} noValidate aria-labelledby="guided-title">
          <h2 id="guided-title">Step {step + 1} of {GUIDED_STEPS.length}: {GUIDED_STEPS[step]!.title}</h2>
          <p className="guide-text">{GUIDED_STEPS[step]!.explain}</p>
          {content[step]}
          {failureText}
          <div className="form-actions">
            {step > 0 && <button type="button" className="button" onClick={() => { setShown(false); setStep(step - 1); }}>Back</button>}
            {!last && <button type="button" className="button button-primary" disabled={step === 5 && !current} onClick={next}>Next</button>}
          </div>
        </form>
        <p><Link to="/investigations">Back to investigations</Link></p>
      </>
    );
  }

  return (
    <>
      <p className="lede">
        Review one subject in one source over a UTC date range, inside a scope an approver has approved for the
        case. The estimate is read-only. Launching queues a resumable run; nothing is published from a test run.
      </p>
      <form className="panel form" onSubmit={runEstimate} noValidate aria-labelledby="inv-form-title">
        <h2 id="inv-form-title">Scope and selection</h2>
        <div className="form-grid">
          {caseField}
          {scopeFields}
          {subjectField}
          {sourceField}
          {intervalFields}
          {reasonField}
        </div>

        <h2 className="form-subtitle">Budgets</h2>
        {budgetFields}

        {failureText}
        <div className="form-actions">
          <button type="submit" className="button" disabled={busy !== null}>
            {busy === "estimate" ? "Estimating…" : current ? "Estimate again" : "Estimate"}
          </button>
        </div>
      </form>

      {current && <EstimatePanel view={current.view}>{launchButton}</EstimatePanel>}
      {staleNote}
      <p><Link to="/investigations">Back to investigations</Link></p>
    </>
  );
}

/** Guided steps for one subject, with the fields each step checks before moving on. */
const GUIDED_STEPS = [
  { id: "subjects", title: "Subjects", fields: ["caseId", "subjectId"],
    explain: "Choose the case this review belongs to and the one opaque subject ID to review. Only subjects in an approved scope of the case can be queried." },
  { id: "scope", title: "Scope", fields: ["scopeId", "subjectId"],
    explain: "A scope is the approval for this review: subjects, sources and UTC days, approved by someone other than you. Choosing one fills in its source and days. Nothing outside it is ever queried." },
  { id: "sources", title: "Sources", fields: ["sourceId"],
    explain: "The system that holds the records. Records are read in place; events are not copied into ARGUS." },
  { id: "interval", title: "Interval", fields: ["from", "to", "reason"],
    explain: "The first and last UTC day to review, inside the scope. Each UTC day is one window: progress is counted in committed windows. The reason is recorded with the run and in the audit trail." },
  { id: "budgets", title: "Budgets", fields: BUDGET_FIELDS.map((b) => b.key),
    explain: "Optional limits. A run that reaches one stops with partial results; you can review them, raise the limit and resume without losing what was spent or committed." },
  { id: "estimate", title: "Estimate", fields: [],
    explain: "A read-only measurement of the work. Figures the source cannot measure stay unknown; nothing is guessed." },
  { id: "launch", title: "Launch", fields: [],
    explain: "Queue a resumable run. You can pause, resume or end it from the run page, and review committed days while it runs." },
] as const;

function scopeLabel(scopes: Load<Scope[]> | null): string {
  if (scopes === null) return "Choose a case first";
  if (scopes.state === "loading") return "Loading scopes…";
  if (scopes.state === "error") return "Scopes could not be loaded";
  return scopes.value.some((s) => s.status === "approved") ? "Choose an approved scope" : "No approved scope";
}

function SourceChoice({ source, scope }: { source: SourceOption; scope?: Scope }) {
  const outside = scope !== undefined && !scope.source_ids.includes(source.id);
  const note = !source.module_available ? " (module unavailable)" : outside ? " (not in scope)" : "";
  return <option value={source.id} disabled={!source.module_available || outside}>{source.name} · {source.id}{note}</option>;
}

function ScopeSummary({ scope }: { scope: Scope }) {
  return (
    <dl className="facts field-wide scope-facts" aria-label="Approved scope">
      <dt>Subjects</dt>
      <dd>{scope.subject_ids.map((s) => <code key={s}>{s}</code>)}</dd>
      <dt>Sources</dt>
      <dd>{scope.source_ids.map((s) => <code key={s}>{s}</code>)}</dd>
      <dt>Interval</dt>
      <dd>{formatUtc(scope.interval.start)} up to {formatUtc(scope.interval.end)} (exclusive)</dd>
      <dt>Valid until</dt>
      <dd>{formatUtc(scope.valid_until)}</dd>
    </dl>
  );
}

function NewCase({ onCreated }: { onCreated: (c: CaseView) => void }) {
  const [title, setTitle] = useState("");
  const [failure, setFailure] = useState<Failure | null>(null);
  async function create() {
    try {
      onCreated(await api.createCase(title.trim()));
    } catch (err) {
      setFailure(describeError(err));
    }
  }
  return (
    <div className="inline-form">
      <label htmlFor="inv-new-case" className="sr-only">New case title</label>
      <input id="inv-new-case" placeholder="New case title" value={title} onChange={(e) => setTitle(e.target.value)} />
      <button type="button" className="button" disabled={!title.trim()} onClick={create}>Create case</button>
      {failure && <span className="error-text" role="alert"><ErrorText error={failure} /></span>}
    </div>
  );
}

function ScopeRequestForm({ caseId, sources, open, onRequested }:
  { caseId: string; sources: SourceOption[]; open: boolean; onRequested: () => void }) {
  const [subjects, setSubjects] = useState("");
  const [chosen, setChosen] = useState<string[]>([]);
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [until, setUntil] = useState("");
  const [purpose, setPurpose] = useState("");
  const [result, setResult] = useState<{ ok: true } | { ok: false; failure: Failure } | null>(null);
  const ids = subjects.split(/[\s,]+/).filter(Boolean);
  const iv = utcInterval(from, to);
  const untilIv = utcInterval(until, until);
  const ready = ids.length > 0 && chosen.length > 0 && iv !== null && untilIv !== null && purpose.trim() !== "";

  async function submit() {
    if (!ready) return;
    try {
      await api.requestScope(caseId, { subject_ids: ids, source_ids: chosen, interval: iv!, purpose: purpose.trim(),
                                       valid_until: untilIv!.end });
      setResult({ ok: true });
      onRequested();
    } catch (err) {
      setResult({ ok: false, failure: describeError(err) });
    }
  }

  return (
    <details className="field-wide scope-request" open={open}>
      <summary>Request a scope for this case</summary>
      <p className="hint">An approver other than you must approve the request before it can be used.</p>
      <div className="form-grid">
        <div className="field field-wide">
          <label htmlFor="sr-subjects">Subject IDs</label>
          <input id="sr-subjects" value={subjects} spellCheck={false} onChange={(e) => setSubjects(e.target.value)} />
          <span className="hint">Opaque authorized IDs, separated by commas or spaces.</span>
        </div>
        <fieldset className="field field-wide">
          <legend>Sources</legend>
          {sources.length === 0 && <span className="muted">No source configured.</span>}
          {sources.map((s) => (
            <label key={s.id} className="check">
              <input type="checkbox" checked={chosen.includes(s.id)}
                     onChange={(e) => setChosen(e.target.checked ? [...chosen, s.id] : chosen.filter((x) => x !== s.id))} />
              {s.name} · {s.id}
            </label>
          ))}
        </fieldset>
        <div className="field">
          <label htmlFor="sr-from">First day (UTC)</label>
          <input id="sr-from" type="date" value={from} onChange={(e) => setFrom(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor="sr-to">Last day (UTC, included)</label>
          <input id="sr-to" type="date" value={to} onChange={(e) => setTo(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor="sr-until">Valid through (UTC day)</label>
          <input id="sr-until" type="date" value={until} onChange={(e) => setUntil(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor="sr-purpose">Purpose</label>
          <input id="sr-purpose" value={purpose} maxLength={500} onChange={(e) => setPurpose(e.target.value)} />
        </div>
      </div>
      {result && (result.ok
        ? <p className="notice" role="status">Requested. It appears as pending until an approver approves it.</p>
        : <p className="error-text" role="alert"><ErrorText error={result.failure} /></p>)}
      <div className="form-actions">
        <button type="button" className="button" disabled={!ready} onClick={submit}>Request scope</button>
      </div>
    </details>
  );
}

const BYTES = new Intl.NumberFormat(undefined);

function Measured({ value, unit }: { value: number | null; unit?: string }) {
  if (value === null) return <span className="unknown">Unknown</span>;
  return <span className="tabular">{BYTES.format(value)}{unit ? ` ${unit}` : ""}</span>;
}

const FIGURE_LABEL: Record<string, string> = { rows: "rows", transfer_bytes: "transfer bytes", queries: "queries" };

export function EstimatePanel({ view, children }: { view: EstimateView; children?: ReactNode }) {
  return (
    <section className="panel" aria-labelledby="estimate-title">
      <h2 id="estimate-title">Estimate {view.test && <Chip tone="off">Test run</Chip>}</h2>
      <dl className="facts">
        <dt>Rows</dt><dd><Measured value={view.rows} /></dd>
        <dt>Transfer</dt><dd><Measured value={view.transfer_bytes} unit="bytes" /></dd>
        <dt>Queries</dt><dd><Measured value={view.queries} /></dd>
        <dt>UTC day windows</dt><dd className="tabular">{view.windows}</dd>
        <dt>Measured by</dt><dd>{view.basis.join("; ")}</dd>
      </dl>
      {view.unknown.length > 0 && (
        <p className="unknowns">
          Not measured by this source: {view.unknown.map((u) => FIGURE_LABEL[u] ?? u).join(", ")}. They stay
          unknown; the run does not assume a value.
        </p>
      )}
      {view.truncated && <p className="unknowns">A read bound cut the count short, so the row total is unknown.</p>}
      {view.warnings.length > 0 && (
        <ul className="check-list">
          {view.warnings.map((w) => (
            <li key={w.code}><Chip tone="warn">{w.code}</Chip> <span className="chip-note">{w.message}</span></li>
          ))}
        </ul>
      )}
      {children}
    </section>
  );
}
