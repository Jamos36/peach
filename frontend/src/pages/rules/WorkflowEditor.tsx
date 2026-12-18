// Workflow editor (15D): steps from the server's fixed registry, connections between them ("runs after"), the
// approved scope the workflow is bound to, and the server's issues inline (cycles, missing references, scope).

import { useCallback, useEffect, useId, useState } from "react";
import { api, type CaseView, type Scope } from "../../api/client";
import type { Catalog, Issue, Revision, Step, StepType, WorkflowDefinition } from "../../api/rules";
import { FieldIssues, invalidProps } from "./ConditionEditor";
import { edges, issuesAt, newStep, STEP_LABEL } from "./model";

interface Props {
  value: WorkflowDefinition;
  onChange: (d: WorkflowDefinition) => void;
  catalog: Catalog;
  rules: Revision[];
  issues: Issue[];
}

export function WorkflowEditor({ value, onChange, catalog, rules, issues }: Props) {
  const ids = { name: useId(), desc: useId(), add: useId(), err: useId() };
  const [addType, setAddType] = useState<StepType>("enrich_summary");
  const set = (patch: Partial<WorkflowDefinition>) => onChange({ ...value, ...patch });
  const setStep = (i: number, s: Step | null) => {
    if (s === null) {
      const gone = value.steps[i]!.id;
      set({ steps: value.steps.filter((_, j) => j !== i).map((x) => ({ ...x, after: x.after.filter((a) => a !== gone) })) });
    } else {
      const old = value.steps[i]!.id;
      set({ steps: value.steps.map((x, j) => (j === i ? s : s.id !== old ? { ...x, after: x.after.map((a) => (a === old ? s.id : a)) } : x)) });
    }
  };
  const addStep = () => {
    let n = value.steps.length + 1;
    while (value.steps.some((s) => s.id === `step-${n}`)) n++;
    const last = value.steps[value.steps.length - 1];
    set({ steps: [...value.steps, newStep(addType, `step-${n}`, last && addType !== "rule_match" ? [last.id] : [])] });
  };
  const name = invalidProps(issues, "name", `${ids.err}-n`);
  const cycles = issues.filter((i) => i.code === "cycle");
  const links = edges(value.steps);
  return (
    <div className="wf-editor">
      <div className="form-grid">
        <div className="field">
          <label htmlFor={ids.name}>Name</label>
          <input id={ids.name} value={value.name} {...name.props} onChange={(e) => set({ name: e.target.value })} />
          <FieldIssues id={`${ids.err}-n`} issues={name.here} />
        </div>
        <ScopePicker value={value.scope_id} onChange={(scope_id) => set({ scope_id })} issues={issuesAt(issues, "scope_id")} />
        <div className="field field-wide">
          <label htmlFor={ids.desc}>Description</label>
          <textarea id={ids.desc} rows={2} value={value.description} onChange={(e) => set({ description: e.target.value })} />
        </div>
      </div>

      <h3 className="form-subtitle">Steps</h3>
      <FieldIssues id={`${ids.err}-steps`} issues={issuesAt(issues, "steps")} />
      <ol className="wf-steps">
        {value.steps.map((s, i) => (
          <li key={i}>
            <StepCard step={s} index={i} all={value.steps} catalog={catalog} rules={rules} issues={issues}
                      onChange={(x) => setStep(i, x)} />
          </li>
        ))}
      </ol>
      <div className="cond-actions">
        <label htmlFor={ids.add} className="sr-only">Step type to add</label>
        <select id={ids.add} value={addType} onChange={(e) => setAddType(e.target.value as StepType)}>
          {catalog.step_types.map((t) => (
            <option key={t.type} value={t.type}>{STEP_LABEL[t.type] ?? t.type}{t.available ? "" : " (module unavailable)"}</option>
          ))}
        </select>
        <button type="button" className="button" onClick={addStep}>Add step</button>
      </div>

      <section className="wf-graph" aria-labelledby={`${ids.err}-g`}>
        <h3 id={`${ids.err}-g`} className="form-subtitle">Connections</h3>
        {cycles.length > 0 && (
          <p className="error-text" role="alert">
            Cycle: {cycles.map((c) => c.message.replace(/^cycle: /, "")).join("; ")}. A workflow must not loop back to an earlier step.
          </p>
        )}
        {links.length === 0 ? (
          <p className="muted">No connections yet. Each step after the rule match runs after the steps you tick.</p>
        ) : (
          <ul className="wf-edges">
            {links.map((l) => {
              const bad = issuesAt(issues, `steps.${l.index}.after.${l.position}`);
              return (
                <li key={`${l.index}-${l.position}`} data-invalid={bad.length > 0 || undefined}>
                  <code>{l.from}</code> <span aria-hidden="true">→</span><span className="sr-only">then</span> <code>{l.to}</code>
                  {bad.length > 0 && <span className="field-error"> {bad.map((b) => b.message).join("; ")}</span>}
                </li>
              );
            })}
          </ul>
        )}
      </section>
    </div>
  );
}

function ScopePicker({ value, onChange, issues }: { value: string; onChange: (id: string) => void; issues: Issue[] }) {
  const ids = { c: useId(), s: useId(), err: useId() };
  const [cases, setCases] = useState<CaseView[] | null>(null);
  const [caseId, setCaseId] = useState("");
  const [scopes, setScopes] = useState<Scope[] | null>(null);
  useEffect(() => {
    const ctrl = new AbortController();
    api.cases(ctrl.signal).then(setCases, () => setCases([]));
    return () => ctrl.abort();
  }, []);
  const loadScopes = useCallback((id: string) => {
    setCaseId(id);
    setScopes(null);
    if (id) api.caseScopes(id).then(setScopes, () => setScopes([]));
  }, []);
  const approved = (scopes ?? []).filter((s) => s.status === "approved");
  const invalid = issues.length ? { "aria-invalid": true as const, "aria-describedby": ids.err } : {};
  return (
    <fieldset className="field">
      <legend>Approved scope (the workflow never reaches beyond it)</legend>
      <div className="cond-row">
        <span className="field">
          <label htmlFor={ids.c}>Case</label>
          <select id={ids.c} value={caseId} onChange={(e) => loadScopes(e.target.value)}>
            <option value="">{cases === null ? "Loading cases…" : "Choose a case…"}</option>
            {(cases ?? []).map((c) => <option key={c.case_id} value={c.case_id}>{c.title}</option>)}
          </select>
        </span>
        <span className="field">
          <label htmlFor={ids.s}>Scope</label>
          <select id={ids.s} value={value} {...invalid} onChange={(e) => onChange(e.target.value)}>
            <option value="">{caseId && scopes && approved.length === 0 ? "No approved scope in this case" : "Choose a scope…"}</option>
            {value && !approved.some((s) => s.scope_id === value) && <option value={value}>{value}</option>}
            {approved.map((s) => (
              <option key={s.scope_id} value={s.scope_id}>{s.scope_id}: {s.source_ids.length} sources, {s.subject_ids.length} subjects</option>
            ))}
          </select>
        </span>
      </div>
      <FieldIssues id={ids.err} issues={issues} />
    </fieldset>
  );
}

function StepCard({ step, index, all, catalog, rules, issues, onChange }: {
  step: Step; index: number; all: Step[]; catalog: Catalog; rules: Revision[]; issues: Issue[]; onChange: (s: Step | null) => void;
}) {
  const ids = { id: useId(), type: useId(), err: useId() };
  const at = `steps.${index}`;
  const e = (field: string) => invalidProps(issues, `${at}.${field}`, `${ids.err}-${field}`);
  const set = (patch: Partial<Step>) => onChange({ ...step, ...patch });
  const idErr = e("id"), typeErr = e("type");
  const others = all.filter((s, j) => j !== index && s.id);
  const afterIssues = issues.filter((i) => i.path === `${at}.after` || i.path.startsWith(`${at}.after.`));
  return (
    <fieldset className="cond-node wf-step" data-path={at}>
      <legend>Step {index + 1}: {STEP_LABEL[step.type] ?? step.type}</legend>
      <FieldIssues id={`${ids.err}-self`} issues={issuesAt(issues, at)} />
      <div className="cond-row">
        <span className="field">
          <label htmlFor={ids.id}>Step id</label>
          <input id={ids.id} value={step.id} {...idErr.props} onChange={(ev) => set({ id: ev.target.value })} />
          <FieldIssues id={`${ids.err}-id`} issues={idErr.here} />
        </span>
        <span className="field">
          <label htmlFor={ids.type}>Type</label>
          <select id={ids.type} value={step.type} {...typeErr.props}
                  onChange={(ev) => onChange({ ...newStep(ev.target.value as StepType, step.id, ev.target.value === "rule_match" ? [] : step.after) })}>
            {!catalog.step_types.some((t) => t.type === step.type) && <option value={step.type}>{step.type} (unknown)</option>}
            {catalog.step_types.map((t) => (
              <option key={t.type} value={t.type}>{STEP_LABEL[t.type] ?? t.type}{t.available ? "" : " (module unavailable)"}</option>
            ))}
          </select>
          <FieldIssues id={`${ids.err}-type`} issues={typeErr.here} />
        </span>
      </div>
      {step.type !== "rule_match" && (
        <fieldset className="field wf-after">
          <legend>Runs after</legend>
          {others.length === 0 && <span className="muted">No other step yet.</span>}
          {others.map((o) => (
            <label key={o.id} className="checkbox">
              <input type="checkbox" checked={step.after.includes(o.id)}
                     onChange={(ev) => set({ after: ev.target.checked ? [...step.after, o.id] : step.after.filter((a) => a !== o.id) })} />
              {o.id}
            </label>
          ))}
          {step.after.filter((a) => !others.some((o) => o.id === a)).map((a) => (
            <label key={a} className="checkbox">
              <input type="checkbox" checked onChange={() => set({ after: step.after.filter((x) => x !== a) })} />
              {a} (missing)
            </label>
          ))}
          {afterIssues.length > 0 && <span className="field-error">{afterIssues.map((i) => i.message).join("; ")}</span>}
        </fieldset>
      )}
      <StepFields step={step} at={at} catalog={catalog} rules={rules} e={e} set={set} />
      <div className="cond-actions">
        <button type="button" className="button" onClick={() => onChange(null)} aria-label={`Remove step ${index + 1}`}>Remove</button>
      </div>
    </fieldset>
  );
}

function StepFields({ step, catalog, rules, e, set }: {
  step: Step; at: string; catalog: Catalog; rules: Revision[];
  e: (field: string) => ReturnType<typeof invalidProps>; set: (patch: Partial<Step>) => void;
}) {
  const base = useId();
  const text = (field: "task" | "prompt_template" | "prompt_version" | "route" | "assignee", label: string) => {
    const err = e(field);
    return (
      <span className="field" key={field}>
        <label htmlFor={`${base}-${field}`}>{label}</label>
        <input id={`${base}-${field}`} value={(step[field] as string | null | undefined) ?? ""} {...err.props}
               onChange={(ev) => set({ [field]: field === "assignee" && ev.target.value === "" ? null : ev.target.value })} />
        <FieldIssues id={`${base}-err-${field}`} issues={err.here} />
      </span>
    );
  };
  const subjects = () => {
    const err = e("subjects");
    return (
      <span className="field">
        <label htmlFor={`${base}-subjects`}>Subjects</label>
        <select id={`${base}-subjects`} value={step.subjects ?? "matched"} {...err.props}
                onChange={(ev) => set({ subjects: ev.target.value as Step["subjects"] })}>
          <option value="matched">Matched subject only</option>
          <option value="scope">Subjects of the bound scope</option>
        </select>
        <FieldIssues id={`${base}-err-subjects`} issues={err.here} />
      </span>
    );
  };
  if (step.type === "rule_match") {
    const rule = e("rule_id"), rev = e("revision");
    return (
      <div className="cond-row">
        <span className="field">
          <label htmlFor={`${base}-rule`}>Rule</label>
          <select id={`${base}-rule`} value={step.rule_id ?? ""} {...rule.props}
                  onChange={(ev) => {
                    const r = rules.find((x) => x.rule_id === ev.target.value);
                    set({ rule_id: ev.target.value, revision: r?.revision });
                  }}>
            <option value="">Choose a rule…</option>
            {step.rule_id && !rules.some((r) => r.rule_id === step.rule_id) && <option value={step.rule_id}>{step.rule_id}</option>}
            {rules.map((r) => <option key={r.rule_id} value={r.rule_id}>{r.definition.name} ({r.rule_id})</option>)}
          </select>
          <FieldIssues id={`${base}-err-rule_id`} issues={rule.here} />
        </span>
        <span className="field">
          <label htmlFor={`${base}-rev`}>Revision</label>
          <input id={`${base}-rev`} type="number" min={1} step={1} value={step.revision ?? ""} {...rev.props}
                 onChange={(ev) => set({ revision: ev.target.value === "" ? undefined : Number(ev.target.value) })} />
          <FieldIssues id={`${base}-err-revision`} issues={rev.here} />
        </span>
      </div>
    );
  }
  if (step.type === "enrich_correlation") {
    const chosen = step.source_ids ?? [];
    const srcIssues = e("source_ids").here;
    return (
      <div className="cond-row">
        <fieldset className="field">
          <legend>Sources (must be in the scope)</legend>
          {catalog.sources.map((s) => (
            <label key={s.source_id} className="checkbox">
              <input type="checkbox" checked={chosen.includes(s.source_id)}
                     onChange={(ev) => set({ source_ids: ev.target.checked ? [...chosen, s.source_id] : chosen.filter((x) => x !== s.source_id) })} />
              {s.name} ({s.source_id})
            </label>
          ))}
          {chosen.map((src, j) => {
            const err = e(`source_ids.${j}`);
            return err.here.length > 0 ? <span key={src} className="field-error">{src}: {err.here.map((i) => i.message).join("; ")}</span> : null;
          })}
          <FieldIssues id={`${base}-err-sources`} issues={srcIssues} />
        </fieldset>
        {subjects()}
      </div>
    );
  }
  if (step.type === "enrich_summary") return <div className="cond-row">{subjects()}</div>;
  if (step.type === "model_review")
    return (
      <div className="cond-row">
        {text("task", "Model task")}
        {text("prompt_template", "Prompt template")}
        {text("prompt_version", "Prompt version")}
        {text("route", "Model route")}
      </div>
    );
  return (
    <div className="cond-row">
      <span className="field"><span className="field-label">Queue</span><span>Alert review</span></span>
      {text("assignee", "Assignee (user id of a reviewer in the case; optional)")}
    </div>
  );
}
