// 05B: multi-subject selection inside New Investigation (record -> scope request -> launch), the recorded
// selection summary, and the Selections list. Counts come from the server record; nothing is estimated here.
import { useCallback, useEffect, useState, type ChangeEvent, type FormEvent } from "react";
import { Link, useNavigate, useParams } from "react-router";
import {
  api,
  describeError,
  type Budgets,
  type CaseView,
  type Scope,
  type Selection,
  type SelectionEstimate,
  type SelectionLaunch,
  type SourceOption,
} from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Result, useLoad, type Load } from "../components/Load";
import { Chip, EmptyState, ErrorText, Page } from "../components/ui";
import { ListControls, matchesListFilters, useListFilters } from "../workspace/ListControls";
import { EstimatePanel } from "./EstimatePanel";
import { ANALYSIS_MODES, BUDGET_FIELDS, emptyBudgets, formatUtc, utcInterval, type BudgetKey } from "./investigationForm";
import {
  INPUT_MODES,
  MAX_CSV_BYTES,
  METHOD_LABEL,
  REASON_LABEL,
  buildSelection,
  emptySelection,
  type InputMode,
  type SelectionValues,
} from "./selectionForm";

type Failure = ReturnType<typeof describeError>;

function newKey(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

const STATUS_LABEL: Record<Selection["status"], string> = {
  draft: "Draft",
  scope_requested: "Scope requested",
  launched: "Launched",
};

// Summary ----------------------------------------------------------------------------------------------------

/** What the server recorded: counts, exclusions with reasons, seed and roster. Exact counts only. */
export function SelectionSummary({ selection: s }: { selection: Selection }) {
  const shortage = s.shortage !== null && s.shortage > 0;
  return (
    <section className="panel" aria-labelledby={`sel-${s.selection_id}`}>
      <h2 id={`sel-${s.selection_id}`}>
        Selection <Chip tone="off">{METHOD_LABEL[s.method]}</Chip>{" "}
        {s.origin === "external" && <Chip tone="warn">External alert: review required</Chip>}
      </h2>
      <dl className="facts">
        <dt>Selected subjects</dt><dd className="tabular">{s.subject_ids.length}</dd>
        <dt>Entries received</dt><dd className="tabular">{s.raw_count}</dd>
        <dt>Unique valid IDs</dt><dd className="tabular">{s.unique_count}</dd>
        <dt>Duplicates removed</dt><dd className="tabular">{s.duplicates_removed}</dd>
        {s.sample_size !== null && <><dt>Requested sample</dt><dd className="tabular">{s.sample_size}</dd></>}
        {s.eligible_count !== null && <><dt>Eligible</dt><dd className="tabular">{s.eligible_count}</dd></>}
        {s.seed !== null && <><dt>Seed</dt><dd><code>{s.seed}</code></dd></>}
        {s.as_of && <><dt>As of</dt><dd>{s.as_of}</dd></>}
        {s.roster && <><dt>Roster</dt><dd><code>{s.roster.id}</code> version {s.roster.version} · {s.roster.authority}</dd></>}
        {s.filters && Object.keys(s.filters).length > 0 && (
          <><dt>Filters</dt><dd>{Object.entries(s.filters).map(([k, v]) => <code key={k}>{k} = {v.join(" | ")}</code>)}</dd></>
        )}
        {s.external && <><dt>Alert</dt><dd><code>{s.external.integration_id}</code> · <code>{s.external.alert_id}</code></dd></>}
      </dl>
      {shortage && (
        <p className="unknowns" role="status">
          Underfilled: {s.shortage} fewer than requested were eligible. The sample was not widened.
        </p>
      )}
      {s.exclusions.length === 0 ? (
        <p className="muted">No exclusions.</p>
      ) : (
        <ul className="check-list" aria-label="Exclusions">
          {s.exclusions.map((x) => (
            <li key={x.reason}>
              <Chip tone="warn">{REASON_LABEL[x.reason] ?? x.reason}: {x.count}</Chip>
              {x.subject_ids.length > 0 && (
                <span className="chip-note">
                  {x.subject_ids.map((id) => <code key={id}>{id}</code>)}
                  {x.subject_ids.length < x.count && ` and ${x.count - x.subject_ids.length} more`}
                </span>
              )}
              {x.rows.length > 0 && (
                <span className="chip-note">
                  Rows {x.rows.join(", ")}{x.rows.length < x.count && ` and ${x.count - x.rows.length} more`}
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
      {s.subject_ids.length > 0 && (
        <details>
          <summary>Subject IDs ({s.subject_ids.length})</summary>
          <p className="chips">{s.subject_ids.map((id) => <code key={id}>{id}</code>)}</p>
        </details>
      )}
    </section>
  );
}

// Multi-subject flow -----------------------------------------------------------------------------------------

export function MultiSubjectForm() {
  const [cases, reloadCases] = useLoad(api.cases);
  const [caseId, setCaseId] = useState("");
  const [selection, setSelection] = useState<Selection | null>(null);
  return (
    <>
      <p className="lede">
        Choose several subjects for one case. The selection is recorded with its method, duplicates, exclusions and
        seed. A scope naming exactly these subjects must be approved by someone else before the run can launch.
      </p>
      <section className="panel form" aria-labelledby="multi-case-title">
        <h2 id="multi-case-title">Case for the selection</h2>
        <div className="field">
          <label htmlFor="multi-case">Case</label>
          <Result load={cases} retry={reloadCases}>
            {(list) => (
              <select id="multi-case" value={caseId} onChange={(e) => { setCaseId(e.target.value); setSelection(null); }}>
                <option value="">{list.length ? "Choose a case" : "No case yet"}</option>
                {list.map((c) => <option key={c.case_id} value={c.case_id}>{c.title}</option>)}
              </select>
            )}
          </Result>
        </div>
      </section>
      {caseId && cases.state === "ok" && !selection && (
        <SelectionInput caseId={caseId} cases={cases.value} onRecorded={setSelection} />
      )}
      {selection && (
        <>
          <SelectionSummary selection={selection} />
          <ScopeAndLaunch selection={selection} onChanged={setSelection} />
          <p><button type="button" className="link-button" onClick={() => setSelection(null)}>Start a new selection</button></p>
        </>
      )}
    </>
  );
}

function useCaseScopes(caseId: string): [Load<Scope[]> | null, () => void] {
  const fetch = useCallback((s: AbortSignal) => api.caseScopes(caseId, s), [caseId]);
  const [load, reload] = useLoad(fetch);
  return [caseId ? load : null, reload];
}

function SelectionInput({ caseId, cases, onRecorded }:
  { caseId: string; cases: CaseView[]; onRecorded: (s: Selection) => void }) {
  const [v, setV] = useState<SelectionValues>(emptySelection);
  const [scopes] = useCaseScopes(caseId);
  const [rosters, reloadRosters] = useLoad(api.rosters);
  const [templates, reloadTemplates] = useLoad(api.selectionTemplates);
  const [fileNote, setFileNote] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [busy, setBusy] = useState(false);

  const set = <K extends keyof SelectionValues>(k: K, value: SelectionValues[K]) => {
    setV((x) => ({ ...x, [k]: value }));
    setProblem(null);
    setFailure(null);
  };
  const template = templates.state === "ok" ? templates.value.find((t) => t.template_id === v.templateId) : undefined;
  const roster = rosters.state === "ok" ? rosters.value.find((r) => r.id === v.rosterId) : undefined;
  const approved = scopes?.state === "ok" ? scopes.value.filter((s) => s.status === "approved") : [];

  async function readFile(e: ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    set("text", "");
    setFileNote(null);
    if (!file) return;
    if (file.size > MAX_CSV_BYTES) return setFileNote("The file is larger than 1 MB. Split it or paste fewer IDs.");
    set("text", await file.text());
    setFileNote(`${file.name} read (${file.size} bytes). Rows are checked by the server.`);
  }

  async function submit(e: FormEvent) {
    e.preventDefault();
    const body = buildSelection(v, template?.method === "random_sample");
    if (typeof body === "string") return setProblem(body);
    setBusy(true);
    try {
      onRecorded(await api.createSelection(caseId, body));
    } catch (err) {
      setFailure(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="panel form" onSubmit={submit} noValidate aria-labelledby="sel-input-title">
      <h2 id="sel-input-title">Subjects</h2>
      <fieldset className="field field-wide">
        <legend>How to choose subjects</legend>
        {INPUT_MODES.map((m) => (
          <label key={m.id} className="check">
            <input type="radio" name="sel-mode" value={m.id} checked={v.mode === m.id}
                   onChange={() => set("mode", m.id as InputMode)} />
            {m.label}
          </label>
        ))}
      </fieldset>
      <div className="form-grid">
        <div className="field field-wide">
          <label htmlFor="sel-scope">Limit to an approved scope (optional)</label>
          <select id="sel-scope" value={v.scopeId} onChange={(e) => set("scopeId", e.target.value)}>
            <option value="">No limit: a scope is requested for the result</option>
            {approved.map((s) => <option key={s.scope_id} value={s.scope_id}>{s.purpose}</option>)}
          </select>
          <span className="hint">IDs outside the chosen scope are excluded and listed, never added to it.</span>
        </div>

        {v.mode === "pasted" && (
          <div className="field field-wide">
            <label htmlFor="sel-text">Subject IDs</label>
            <textarea id="sel-text" rows={5} spellCheck={false} value={v.text} onChange={(e) => set("text", e.target.value)} />
            <span className="hint">Opaque authorized IDs separated by spaces, commas, semicolons or new lines. Duplicates are removed and counted.</span>
          </div>
        )}

        {v.mode === "csv" && (
          <>
            <div className="field">
              <label htmlFor="sel-file">CSV file</label>
              <input id="sel-file" type="file" accept=".csv,text/csv,text/plain" onChange={readFile} />
              {fileNote && <span className="hint" role="status">{fileNote}</span>}
            </div>
            <div className="field">
              <label htmlFor="sel-column">Column name (optional)</label>
              <input id="sel-column" value={v.csvColumn} spellCheck={false} onChange={(e) => set("csvColumn", e.target.value)} />
              <span className="hint">Leave empty for a single-column file without a header. Malformed rows are reported by line.</span>
            </div>
          </>
        )}

        {(v.mode === "random_sample" || (v.mode === "template" && template?.method === "random_sample")) && (
          <div className="field">
            <label htmlFor="sel-asof">As-of date</label>
            <input id="sel-asof" type="date" value={v.asOf} onChange={(e) => set("asOf", e.target.value)} />
            <span className="hint">Tenure must cover this day. Unknown tenure is excluded and reported.</span>
          </div>
        )}

        {v.mode === "random_sample" && (
          <>
            <div className="field">
              <label htmlFor="sel-roster">Roster</label>
              <Result load={rosters} retry={reloadRosters}>
                {(list) => (
                  <select id="sel-roster" value={v.rosterId} onChange={(e) => setV((x) => ({ ...x, rosterId: e.target.value, filters: {} }))}>
                    <option value="">{list.length ? "Choose a roster" : "No approved roster"}</option>
                    {list.map((r) => <option key={r.id} value={r.id}>{r.id} · version {r.version}</option>)}
                  </select>
                )}
              </Result>
            </div>
            <div className="field">
              <label htmlFor="sel-size">Sample size</label>
              <input id="sel-size" inputMode="numeric" value={v.sampleSize} onChange={(e) => set("sampleSize", e.target.value)} />
              <span className="hint">Drawn without replacement. A shortage is reported, never filled from outside.</span>
            </div>
            {roster?.attributes.map((a) => (
              <div className="field" key={a}>
                <label htmlFor={`sel-f-${a}`}>Filter: {a}</label>
                <input id={`sel-f-${a}`} value={v.filters[a] ?? ""} spellCheck={false}
                       onChange={(e) => set("filters", { ...v.filters, [a]: e.target.value })} />
                <span className="hint">Allowed values, comma-separated. Empty: no filter.</span>
              </div>
            ))}
          </>
        )}

        {v.mode === "existing_case" && (
          <div className="field">
            <label htmlFor="sel-source-case">Reuse approved subjects of</label>
            <select id="sel-source-case" value={v.sourceCaseId} onChange={(e) => set("sourceCaseId", e.target.value)}>
              <option value="">Choose a case</option>
              {cases.filter((c) => c.case_id !== caseId).map((c) => <option key={c.case_id} value={c.case_id}>{c.title}</option>)}
            </select>
            <span className="hint">Only cases you are a member of. Subjects of their approved scopes are reused.</span>
          </div>
        )}

        {v.mode === "template" && (
          <div className="field">
            <label htmlFor="sel-template">Template</label>
            <Result load={templates} retry={reloadTemplates}>
              {(list) => (
                <select id="sel-template" value={v.templateId} onChange={(e) => set("templateId", e.target.value)}>
                  <option value="">{list.length ? "Choose a template" : "No template saved"}</option>
                  {list.map((t) => (
                    <option key={t.template_id} value={t.template_id}>{t.name} ({t.method === "random_sample" ? "random sample" : "ID list"})</option>
                  ))}
                </select>
              )}
            </Result>
          </div>
        )}

        {(v.mode === "random_sample" || (v.mode === "template" && template?.method === "random_sample")) && (
          <div className="field">
            <label htmlFor="sel-seed">Seed (optional)</label>
            <input id="sel-seed" inputMode="numeric" value={v.seed} onChange={(e) => set("seed", e.target.value)} />
            <span className="hint">Recorded with the sample. Empty: the server picks one and records it.</span>
          </div>
        )}
      </div>
      {problem && <p className="error-text" role="alert">{problem}</p>}
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
      <div className="form-actions">
        <button type="submit" className="button button-primary" disabled={busy}>{busy ? "Recording…" : "Record selection"}</button>
      </div>
    </form>
  );
}

function ScopeAndLaunch({ selection: s, onChanged }: { selection: Selection; onChanged: (s: Selection) => void }) {
  const navigate = useNavigate();
  const [sources] = useLoad(api.investigationSources);
  const [scopes, reloadScopes] = useCaseScopes(s.case_id);
  const [chosen, setChosen] = useState<string[]>([]);
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [until, setUntil] = useState("");
  const [purpose, setPurpose] = useState("");
  const [reason, setReason] = useState("");
  const [test, setTest] = useState(true);
  const [budgetText, setBudgetText] = useState<Record<BudgetKey, string>>(emptyBudgets);
  const [mode, setMode] = useState<NonNullable<SelectionLaunch["analysis_mode"]>>("survey");
  const [launchKey] = useState(newKey);
  // 21B: launch only after a read-only estimate of exactly these sources, interval and budgets
  const [estimate, setEstimate] = useState<{ key: string; view: SelectionEstimate } | null>(null);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [busy, setBusy] = useState(false);

  const linked = scopes?.state === "ok" ? scopes.value.find((x) => x.scope_id === s.scope_id) : undefined;
  useEffect(() => {
    if (!linked) return;
    setChosen((c) => (c.length ? c : linked.source_ids));
  }, [linked]);

  if (s.subject_ids.length === 0)
    return <p className="notice notice-muted" role="status">No subject remains after exclusions. Nothing can be scoped or launched.</p>;
  if (s.status === "launched" && s.job_id)
    return <p><Link to={`/investigations/${encodeURIComponent(s.job_id)}`}>Open the run launched from this selection</Link></p>;

  const iv = utcInterval(from, to);
  const untilIv = utcInterval(until, until);
  const sourceList: SourceOption[] = sources.state === "ok" ? sources.value : [];

  async function act(fn: () => Promise<void>) {
    setBusy(true);
    setFailure(null);
    try {
      await fn();
    } catch (err) {
      setFailure(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  const requestScope = () => act(async () => {
    await api.requestSelectionScope(s.selection_id, { source_ids: chosen, interval: iv!, purpose: purpose.trim(),
                                                      valid_until: untilIv!.end });
    onChanged(await api.selection(s.selection_id));
    reloadScopes();
  });
  const budgets = parseBudgets(budgetText);
  const estimateBody = linked && budgets ? { scope_id: linked.scope_id, source_ids: linked.source_ids, interval: linked.interval, budgets } : null;
  const estimateKey = estimateBody ? JSON.stringify(estimateBody) : null;
  const current = estimate && estimate.key === estimateKey ? estimate.view : null;
  const runEstimate = () => act(async () => {
    if (!estimateBody || !estimateKey) return;
    setEstimate({ key: estimateKey, view: await api.estimateSelection(s.selection_id, estimateBody) });
  });
  const launch = () => act(async () => {
    if (budgets === null) return;
    const run = await api.launchSelection(s.selection_id, {
      source_ids: linked!.source_ids, interval: linked!.interval, reason: reason.trim(), budgets, analysis_mode: mode, test,
    }, launchKey);
    navigate(`/investigations/${encodeURIComponent(run.job_id)}`);
  });

  return (
    <section className="panel form" aria-labelledby="sel-next-title">
      <h2 id="sel-next-title">Scope and launch</h2>
      {!s.scope_id ? (
        <>
          <p className="hint">Request a scope naming exactly these {s.subject_ids.length} subjects. An approver other than you approves it.</p>
          <div className="form-grid">
            <fieldset className="field field-wide">
              <legend>Sources</legend>
              {sourceList.length === 0 && <span className="muted">No source configured.</span>}
              {sourceList.map((src) => (
                <label key={src.id} className="check">
                  <input type="checkbox" checked={chosen.includes(src.id)} disabled={!src.module_available}
                         onChange={(e) => setChosen(e.target.checked ? [...chosen, src.id] : chosen.filter((x) => x !== src.id))} />
                  {src.name} · {src.id}{!src.module_available && " (module unavailable)"}
                </label>
              ))}
            </fieldset>
            <div className="field"><label htmlFor="ss-from">First day (UTC)</label>
              <input id="ss-from" type="date" value={from} onChange={(e) => setFrom(e.target.value)} /></div>
            <div className="field"><label htmlFor="ss-to">Last day (UTC, included)</label>
              <input id="ss-to" type="date" value={to} onChange={(e) => setTo(e.target.value)} /></div>
            <div className="field"><label htmlFor="ss-until">Valid through (UTC day)</label>
              <input id="ss-until" type="date" value={until} onChange={(e) => setUntil(e.target.value)} /></div>
            <div className="field"><label htmlFor="ss-purpose">Purpose</label>
              <input id="ss-purpose" value={purpose} maxLength={500} onChange={(e) => setPurpose(e.target.value)} /></div>
          </div>
          <div className="form-actions">
            <button type="button" className="button" onClick={requestScope}
                    disabled={busy || !chosen.length || !iv || !untilIv || !purpose.trim()}>Request scope</button>
          </div>
        </>
      ) : linked?.status !== "approved" ? (
        <p className="notice" role="status">
          Scope {linked ? linked.status : "requested"}: it must be approved before the run can launch.{" "}
          <button type="button" className="link-button" onClick={reloadScopes}>Check again</button>
        </p>
      ) : (
        <>
          <dl className="facts">
            <dt>Sources</dt><dd>{linked.source_ids.map((x) => <code key={x}>{x}</code>)}</dd>
            <dt>Interval</dt><dd>{formatUtc(linked.interval.start)} up to {formatUtc(linked.interval.end)} (exclusive)</dd>
          </dl>
          <div className="form-grid">
            <div className="field field-wide"><label htmlFor="sl-reason">Reason</label>
              <textarea id="sl-reason" rows={2} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} /></div>
            <div className="field">
              <label htmlFor="sl-mode">Analysis depth</label>
              <select id="sl-mode" value={mode} onChange={(e) => setMode(e.target.value as typeof mode)}>
                {ANALYSIS_MODES.map((m) => <option key={m.id} value={m.id}>{m.label}</option>)}
              </select>
              <span className="hint">{ANALYSIS_MODES.find((m) => m.id === mode)!.hint}</span>
            </div>
            {BUDGET_FIELDS.map((b) => (
              <div className="field" key={b.key}>
                <label htmlFor={`sl-${b.key}`}>{b.label}</label>
                <input id={`sl-${b.key}`} inputMode="numeric" value={budgetText[b.key]} placeholder="Not set"
                       aria-invalid={budgetInvalid(budgetText[b.key]) ? true : undefined}
                       onChange={(e) => setBudgetText({ ...budgetText, [b.key]: e.target.value })} />
                <span className="hint">{budgetInvalid(budgetText[b.key]) ? "Enter a whole number of zero or more, or leave empty." : b.hint}</span>
              </div>
            ))}
            <label className="check field-wide">
              <input type="checkbox" checked={test} onChange={(e) => setTest(e.target.checked)} />
              Test run: no alerts, notifications, publication or production cases
            </label>
          </div>
          <div className="form-actions">
            <button type="button" className="button" disabled={busy || budgets === null} onClick={runEstimate}>
              {current ? "Estimate again" : "Estimate"}
            </button>
          </div>
          {current && current.sources.map((e) => (
            <EstimatePanel key={e.source_id} view={{ ...e, interval: current.interval, test }} title={`Estimate: ${e.source_id}`} />
          ))}
          {estimate && !current && (
            <p className="notice notice-muted" role="status">The budgets changed since the last estimate. Estimate again before launching.</p>
          )}
          {current && (
            <div className="form-actions">
              <button type="button" className="button button-primary" disabled={busy || !reason.trim() || budgets === null} onClick={launch}>
                {busy ? "Launching…" : test ? "Launch test run" : "Launch run"}
              </button>
            </div>
          )}
        </>
      )}
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
    </section>
  );
}


const budgetInvalid = (raw: string) => raw.trim() !== "" && !(/^\d+$/.test(raw.trim()) && Number.isSafeInteger(Number(raw.trim())));

/** Budgets from the text fields; null when one is not a whole number. Empty fields stay unset. */
function parseBudgets(text: Record<BudgetKey, string>): Budgets | null {
  const out: Budgets = {};
  for (const b of BUDGET_FIELDS) {
    const raw = text[b.key].trim();
    if (raw === "") continue;
    if (budgetInvalid(raw)) return null;
    out[b.key] = Number(raw);
  }
  return out;
}

// List and detail --------------------------------------------------------------------------------------------

export function SelectionsList() {
  const [load, retry] = useLoad(api.selections);
  const [filters, patch, apply] = useListFilters();
  const columns: Column<Selection>[] = [
    { key: "created", header: "Created (UTC)", value: (r) => r.created_at, render: (r) => <span className="nowrap">{formatUtc(r.created_at)}</span> },
    { key: "method", header: "Method", value: (r) => METHOD_LABEL[r.method], render: (r) => (
      <span className="chip-row">{METHOD_LABEL[r.method]}{r.origin === "external" && <Chip tone="warn">External</Chip>}</span>) },
    { key: "subjects", header: "Subjects", value: (r) => r.subject_ids.length, numeric: true },
    { key: "excluded", header: "Excluded", value: (r) => r.exclusions.reduce((n, x) => n + x.count, 0), numeric: true },
    { key: "status", header: "Status", value: (r) => STATUS_LABEL[r.status] },
    { key: "open", header: "Selection", value: (r) => r.selection_id, render: (r) => <Link to={`/selections/${encodeURIComponent(r.selection_id)}`}>Open</Link> },
  ];
  return (
    <Page title="Selections">
      <Result load={load} retry={retry}>
        {(rows) => rows.length === 0 ? (
          <EmptyState title="No selections in your cases">
            <p>Recorded subject lists, samples and external alert drafts. Start one from <Link to="/investigations/new">New Investigation</Link>.</p>
          </EmptyState>
        ) : (
          <>
            <ListControls list="selections" filters={filters} onChange={patch} onApply={apply}
                          statuses={Object.entries(STATUS_LABEL).map(([value, label]) => ({ value, label }))} />
            <DataTable caption="Selections" columns={columns} rows={rows.filter((r) => matchesListFilters(filters, r.case_id, r.status))}
                       rowKey={(r) => r.selection_id} initialSort={{ key: "created", dir: "descending" }} filterLabel="Filter selections"
                       filter={filters.text ?? ""} onFilterChange={(t) => patch({ text: t || undefined })}
                       empty={<p>No selections match these filters.</p>} />
          </>
        )}
      </Result>
    </Page>
  );
}

export function SelectionDetail() {
  const { selectionId = "" } = useParams();
  const fetchSel = useCallback((sig: AbortSignal) => api.selection(selectionId, sig), [selectionId]);
  const [load, retry] = useLoad(fetchSel);
  const [current, setCurrent] = useState<Selection | null>(null);
  return (
    <Page title="Selection">
      <Result load={load} retry={retry}>
        {(s) => {
          const sel = current?.selection_id === s.selection_id ? current : s;
          return (
            <>
              <SelectionSummary selection={sel} />
              <ScopeAndLaunch selection={sel} onChanged={setCurrent} />
            </>
          );
        }}
      </Result>
      <p><Link to="/selections">Back to selections</Link></p>
    </Page>
  );
}
