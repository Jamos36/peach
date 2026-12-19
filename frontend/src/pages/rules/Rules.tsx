// Rules and workflows (15D): lists, visual editors backed by the server's versioned and validated definitions,
// revision history with hashes and approval states, replay with metrics, and model suggestions that always open as
// testable drafts, and the 15C limited rollout panel. Nothing here raises or publishes an alert.

import { useCan } from "../../auth";
import { useCallback, useEffect, useId, useMemo, useState, type FormEvent } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";
import { api, describeError, type Investigation } from "../../api/client";
import {
  rules, type Catalog, type Issue, type Revision, type RevisionMetrics, type WorkflowDefinition, type WorkflowRevision,
} from "../../api/rules";
import { CountChart } from "../../components/CountChart";
import { RuleApproverActions, WorkflowApproval } from "./ApproverActions";
import { DataTable, type Column } from "../../components/DataTable";
import { Result, useLoad } from "../../components/Load";
import { useUserNames } from "../../components/UserName";
import { Chip, ErrorText, Page, formatTime } from "../../components/ui";
import { ConditionEditor, FieldIssues, invalidProps } from "./ConditionEditor";
import {
  emptyRule, emptyWorkflow, fromDefinition, pathLabel, toDefinition, toWorkflowDefinition, type DraftRule,
} from "./model";
import { RolloutPanel } from "./RolloutPanel";
import { WorkflowEditor } from "./WorkflowEditor";

const STATE_LABEL: Record<string, string> = {
  draft: "Draft", proposed: "Proposed for review", approved_for_shadow: "Approved for shadow", approved: "Approved",
  superseded: "Superseded",
};
const STATE_TONE: Record<string, "ok" | "warn" | "off"> = {
  draft: "off", proposed: "warn", approved_for_shadow: "ok", approved: "ok", superseded: "off",
};
const shortHash = (h: string) => h.replace(/^sha256:/, "").slice(0, 12);

function Hash({ value }: { value: string }) {
  return <code className="hash" title={value}>{shortHash(value)}</code>;
}

function StateChip({ state }: { state: string }) {
  return <Chip tone={STATE_TONE[state] ?? "off"}>{STATE_LABEL[state] ?? state}</Chip>;
}

function IssueSummary({ issues }: { issues: Issue[] | null }) {
  if (issues === null) return null;
  if (issues.length === 0) return <p className="ok-text" role="status">The server validated this definition: no issues.</p>;
  return (
    <div className="issue-summary" role="alert">
      <p><strong>{issues.length} {issues.length === 1 ? "issue" : "issues"} to fix before saving</strong></p>
      <ul>
        {issues.map((i, k) => (
          <li key={k}><span className="issue-path">{pathLabel(i.path)}</span>: {i.message} <code className="error-code">{i.code}</code></li>
        ))}
      </ul>
    </div>
  );
}

// List ----------------------------------------------------------------------------------------------------------

export function RulesPage() {
  const load = useCallback((s: AbortSignal) => Promise.all([rules.list(s), rules.workflows(s)]), []);
  const [lists, retry] = useLoad(load);
  const canWrite = useCan("rules.write"); // 21B: authoring is an analyst action; approvers review
  return (
    <Page title="Rules" actions={canWrite ? (
      <span className="page-actions">
        <Link className="button button-primary" to="/rules/new">New rule</Link>
        <Link className="button" to="/rules/workflows/new">New workflow</Link>
      </span>
    ) : undefined}>
      <p className="muted fw-intro">
        Rules and workflows are versioned definitions. Every edit is a new revision with its own hash and needs a fresh
        review by someone other than its author. Rule alerts come only from activated revisions under limited rollout,
        and only while production publication is authorized.
      </p>
      {canWrite && <SuggestBox />}
      <Result load={lists} retry={retry}>{([r, w]) => <Lists rules={r} workflows={w} />}</Result>
      <RolloutPanel />
    </Page>
  );
}

function SuggestBox() {
  const id = useId();
  const navigate = useNavigate();
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!text.trim()) return;
    setBusy(true);
    setMessage(null);
    rules.suggest(text.trim()).then(
      (p) => {
        setBusy(false);
        if (p.state === "complete" && p.revision) navigate(`/rules/${encodeURIComponent(p.revision.rule_id)}?suggested=1`);
        else setMessage(p.state === "unavailable"
          ? `Model suggestions are unavailable here (${p.reason ?? "unknown"}).`
          : `The model did not return a usable rule (${p.reason ?? "unknown"}). Nothing was saved.`);
      },
      (err: unknown) => {
        setBusy(false);
        setMessage(describeError(err).message);
      },
    );
  };
  return (
    <form className="form suggest-box" onSubmit={submit} aria-busy={busy || undefined}>
      <div className="field">
        <label htmlFor={id}>Describe a rule</label>
        <textarea id={id} rows={2} maxLength={2000} value={text} onChange={(e) => setText(e.target.value)}
                  aria-describedby={`${id}-hint`} />
        <span id={`${id}-hint`} className="muted">
          The model sees this text and the rule schema only. Its suggestion opens as a draft you can validate and replay;
          it is never proposed or approved by itself.
        </span>
      </div>
      <div className="form-actions">
        <button type="submit" className="button" disabled={busy || !text.trim()}>{busy ? "Drafting…" : "Draft with model"}</button>
      </div>
      {message && <p className="error-text" role="alert">{message}</p>}
    </form>
  );
}

function Lists({ rules: list, workflows }: { rules: Revision[]; workflows: WorkflowRevision[] }) {
  const navigate = useNavigate();
  const ruleCols: Column<Revision>[] = [
    { key: "name", header: "Rule", value: (r) => r.definition.name,
      render: (r) => <Link to={`/rules/${encodeURIComponent(r.rule_id)}`}>{r.definition.name}</Link> },
    { key: "rev", header: "Revision", value: (r) => r.revision, numeric: true },
    { key: "state", header: "State", value: (r) => r.state, render: (r) => <StateChip state={r.state} /> },
    { key: "origin", header: "Origin", value: (r) => r.origin, render: (r) => (r.origin === "model_proposal" ? "Model suggestion" : "Analyst") },
    { key: "hash", header: "Hash", value: (r) => r.content_hash, render: (r) => <Hash value={r.content_hash} /> },
    { key: "created", header: "Saved", value: (r) => r.created_at, render: (r) => formatTime(r.created_at) },
  ];
  const wfCols: Column<WorkflowRevision>[] = [
    { key: "name", header: "Workflow", value: (w) => w.definition.name,
      render: (w) => <Link to={`/rules/workflows/${encodeURIComponent(w.workflow_id)}`}>{w.definition.name}</Link> },
    { key: "steps", header: "Steps", value: (w) => w.definition.steps.length, numeric: true },
    { key: "scope", header: "Scope", value: (w) => w.definition.scope_id, render: (w) => <code>{w.definition.scope_id}</code> },
    { key: "rev", header: "Revision", value: (w) => w.revision, numeric: true },
    { key: "state", header: "State", value: (w) => w.state, render: (w) => <StateChip state={w.state} /> },
    { key: "hash", header: "Hash", value: (w) => w.content_hash, render: (w) => <Hash value={w.content_hash} /> },
  ];
  return (
    <>
      <h2>Rules</h2>
      <DataTable caption="Rules (latest revision)" columns={ruleCols} rows={list} rowKey={(r) => r.rule_id}
                 onRowActivate={(r) => navigate(`/rules/${encodeURIComponent(r.rule_id)}`)}
                 empty={<p>No rules yet. Create one, or describe one and let the model draft it for you to test.</p>} />
      <h2>Workflows</h2>
      <DataTable caption="Workflows bound to scopes of your cases" columns={wfCols} rows={workflows} rowKey={(w) => w.workflow_id}
                 onRowActivate={(w) => navigate(`/rules/workflows/${encodeURIComponent(w.workflow_id)}`)}
                 empty={<p>No workflows yet. A workflow routes a rule's would-be alerts through enrichment and review.</p>} />
    </>
  );
}

// Rule editor ---------------------------------------------------------------------------------------------------

export function NewRulePage() {
  const [catalog, retry] = useLoad(rules.catalog);
  return (
    <Page title="New rule">
      <Result load={catalog} retry={retry}>{(c) => <RuleWorkspace catalog={c} revisions={[]} onSaved={() => {}} />}</Result>
    </Page>
  );
}

export function RulePage() {
  const { ruleId = "" } = useParams();
  const load = useCallback((s: AbortSignal) => Promise.all([rules.catalog(s), rules.revisions(ruleId, s)]), [ruleId]);
  const [data, retry] = useLoad(load);
  const title = data.state === "ok" ? data.value[1].at(-1)?.definition.name ?? "Rule" : "Rule";
  return (
    <Page title={title} actions={<Link className="button" to="/rules">All rules</Link>}>
      <Result load={data} retry={retry}>{([c, revs]) => <RuleWorkspace key={revs.length} catalog={c} revisions={revs} onSaved={retry} />}</Result>
    </Page>
  );
}

function RuleWorkspace({ catalog, revisions, onSaved }: { catalog: Catalog; revisions: Revision[]; onSaved: () => void }) {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const latest = revisions.at(-1);
  const [draft, setDraft] = useState<DraftRule>(() => (latest ? fromDefinition(latest.definition) : emptyRule()));
  const [issues, setIssues] = useState<Issue[] | null>(null);
  const [hash, setHash] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const suggested = latest?.origin === "model_proposal";
  const canWrite = useCan("rules.write"); // 21B: approvers review revisions; analysts edit, propose and replay
  const edit = (d: DraftRule) => {
    setDraft(d);
    setIssues(null);
    setHash(null);
  };

  const validate = async () => {
    const v = await rules.validate(toDefinition(draft, catalog));
    setIssues(v.issues);
    setHash(v.content_hash);
    return v;
  };
  const run = (fn: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    fn().catch(setError).finally(() => setBusy(false));
  };
  const save = () => run(async () => {
    const v = await validate();
    if (!v.valid) return;
    const defn = toDefinition(draft, catalog);
    if (latest) {
      await rules.edit(latest.rule_id, defn);
      onSaved();
    } else {
      const r = await rules.create(defn);
      navigate(`/rules/${encodeURIComponent(r.rule_id)}`);
    }
  });
  const propose = () => run(async () => {
    await rules.propose(latest!.rule_id, latest!.revision);
    onSaved();
  });
  const list = issues ?? [];
  const ids = { name: useId(), desc: useId(), sev: useId(), cool: useId(), err: useId() };
  const nameErr = invalidProps(list, "name", `${ids.err}-name`);
  const coolErr = invalidProps(list, "cooldown_days", `${ids.err}-cool`);
  const dedupIssues = list.filter((i) => i.path.startsWith("dedup_by"));
  const unchanged = latest !== undefined && !suggested && JSON.stringify(toDefinition(draft, catalog)) === JSON.stringify(toDefinition(fromDefinition(latest.definition), catalog));

  return (
    <div className="rule-workspace">
      {suggested && (
        <div className="notice notice-warn" role={params.get("suggested") ? "status" : undefined}>
          <p><strong>Model suggestion: a testable draft.</strong> Validate it and replay it on completed runs below. It
          cannot be proposed or approved as is; saving it creates your own analyst revision, which then goes through
          review like any edit.</p>
        </div>
      )}
      <section aria-labelledby={`${ids.err}-ed`} className="form">
        <h2 id={`${ids.err}-ed`}>Definition{latest ? ` (editing from revision ${latest.revision})` : ""}</h2>
        <div className="form-grid">
          <div className="field">
            <label htmlFor={ids.name}>Name</label>
            <input id={ids.name} value={draft.name} {...nameErr.props} onChange={(e) => edit({ ...draft, name: e.target.value })} />
            <FieldIssues id={`${ids.err}-name`} issues={nameErr.here} />
          </div>
          <div className="field">
            <label htmlFor={ids.sev}>Severity hint (rule priority, never a person score)</label>
            <select id={ids.sev} value={draft.severity_hint} onChange={(e) => edit({ ...draft, severity_hint: e.target.value as DraftRule["severity_hint"] })}>
              <option value="low">Low</option>
              <option value="medium">Medium</option>
              <option value="high">High</option>
            </select>
          </div>
          <div className="field field-wide">
            <label htmlFor={ids.desc}>Description</label>
            <textarea id={ids.desc} rows={2} value={draft.description} onChange={(e) => edit({ ...draft, description: e.target.value })} />
          </div>
          <fieldset className="field">
            <legend>One would-be alert per</legend>
            {(["subject", "day"] as const).map((k) => (
              <label key={k} className="checkbox">
                <input type="checkbox" checked={draft.dedup_by.includes(k)}
                       onChange={(e) => edit({ ...draft, dedup_by: e.target.checked ? [...draft.dedup_by, k] : draft.dedup_by.filter((x) => x !== k) })} />
                {k}
              </label>
            ))}
            <FieldIssues id={`${ids.err}-dedup`} issues={dedupIssues} />
          </fieldset>
          <div className="field">
            <label htmlFor={ids.cool}>Cooldown (days after a would-be alert)</label>
            <input id={ids.cool} type="number" min={0} step={1} required value={draft.cooldown_days} {...coolErr.props}
                   onChange={(e) => edit({ ...draft, cooldown_days: e.target.value })} />
            <FieldIssues id={`${ids.err}-cool`} issues={coolErr.here} />
          </div>
        </div>
        <JudgmentFields draft={draft} edit={edit} catalog={catalog} issues={list} />
        <h3 className="form-subtitle">Condition</h3>
        <ConditionEditor root={draft.condition} onChange={(condition) => edit({ ...draft, condition })} catalog={catalog} issues={list} />
        <IssueSummary issues={issues} />
        {hash && issues?.length === 0 && <p className="muted">Hash when saved: <Hash value={hash} /></p>}
        {error !== null && <p className="error-text" role="alert"><ErrorText error={describeError(error)} /></p>}
        <div className="form-actions">
          <button type="button" className="button" disabled={busy} onClick={() => run(async () => { await validate(); })}>Validate</button>
          {canWrite && (
            <button type="button" className="button button-primary" disabled={busy || unchanged}
                    title={unchanged ? "No change from the latest revision" : undefined} onClick={save}>
              {latest ? (suggested ? "Save as my revision" : "Save new revision") : "Save draft"}
            </button>
          )}
          {canWrite && latest && latest.state === "draft" && latest.origin === "analyst" && (
            <button type="button" className="button" disabled={busy} onClick={propose}>Propose revision {latest.revision} for review</button>
          )}
        </div>
      </section>
      {revisions.length > 0 && <History revisions={revisions} />}
      {latest && <RuleApproverActions revisions={revisions} onChanged={onSaved} />}
      {latest && canWrite && <ReplayPanel revisions={revisions} />}
    </div>
  );
}

function JudgmentFields({ draft, edit, catalog, issues }: { draft: DraftRule; edit: (d: DraftRule) => void; catalog: Catalog; issues: Issue[] }) {
  const id = useId();
  const j = draft.judgment;
  const fields = [["task", "Model task"], ["prompt_template", "Prompt template"], ["prompt_version", "Prompt version"], ["route", "Model route"]] as const;
  return (
    <fieldset className="field judgment">
      <legend>Model judgment</legend>
      <label className="checkbox">
        <input type="checkbox" checked={j !== null}
               onChange={(e) => edit({ ...draft, judgment: e.target.checked ? { task: "", prompt_template: "", prompt_version: "", route: "" } : null })} />
        A model reviews each would-be alert{catalog.judgment_available ? "" : " (model module unavailable)"}
      </label>
      <FieldIssues id={`${id}-j`} issues={issuesAtPrefix(issues, "judgment")} />
      {j && (
        <div className="cond-row">
          {fields.map(([k, label]) => {
            const err = invalidProps(issues, `judgment.${k}`, `${id}-${k}-e`);
            return (
              <span className="field" key={k}>
                <label htmlFor={`${id}-${k}`}>{label}</label>
                <input id={`${id}-${k}`} value={j[k]} {...err.props} onChange={(e) => edit({ ...draft, judgment: { ...j, [k]: e.target.value } })} />
                <FieldIssues id={`${id}-${k}-e`} issues={err.here} />
              </span>
            );
          })}
        </div>
      )}
    </fieldset>
  );
}

const issuesAtPrefix = (issues: Issue[], path: string) => issues.filter((i) => i.path === path);

function History({ revisions }: { revisions: Revision[] }) {
  const name = useUserNames(revisions.flatMap((r) => [r.author, ...r.approvals.map((a) => a.approver)]));
  const cols: Column<Revision>[] = [
    { key: "rev", header: "Revision", value: (r) => r.revision, numeric: true },
    { key: "state", header: "State", value: (r) => r.state, render: (r) => <StateChip state={r.state} /> },
    { key: "origin", header: "Origin", value: (r) => r.origin, render: (r) => (r.origin === "model_proposal" ? "Model suggestion" : "Analyst") },
    { key: "hash", header: "Hash", value: (r) => r.content_hash, render: (r) => <Hash value={r.content_hash} /> },
    { key: "author", header: "Author", value: (r) => name(r.author) },
    { key: "created", header: "Saved", value: (r) => r.created_at, render: (r) => formatTime(r.created_at) },
    { key: "approvals", header: "Approvals", value: (r) => r.approvals.length,
      render: (r) => r.approvals.length === 0 ? <span className="muted">None</span> : (
        <ul className="plain">
          {r.approvals.map((a) => (
            <li key={a.approval_id}>
              {a.level === "shadow" ? "Shadow" : "Limited rollout"} by {name(a.approver)}, <Hash value={a.revision_hash} />
              {a.revoked_at ? <> · revoked ({a.revoked_reason ?? "unknown"})</> : <> · live</>}
            </li>
          ))}
        </ul>
      ) },
  ];
  return (
    <section aria-label="Revision history">
      <h2>Revision history</h2>
      <DataTable caption="Revisions, newest last" columns={cols} rows={revisions} rowKey={(r) => String(r.revision)}
                 initialSort={{ key: "rev", dir: "descending" }} empty={<p>No revisions.</p>} />
    </section>
  );
}

// Replay and metrics --------------------------------------------------------------------------------------------

const REPLAYABLE = new Set(["complete", "partial"]);

function ReplayPanel({ revisions }: { revisions: Revision[] }) {
  const ids = { rev: useId(), days: useId(), runs: useId() };
  const [runs, retryRuns] = useLoad(api.investigations);
  const [revision, setRevision] = useState(revisions.at(-1)!.revision);
  const [chosen, setChosen] = useState<string[]>([]);
  const [minDays, setMinDays] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [metrics, setMetrics] = useState<RevisionMetrics | null>(null);
  const [jobs, setJobs] = useState<{ job_id: string; state: string; reason: string | null; missing_kinds: string[] }[]>([]);
  const ruleId = revisions[0]!.rule_id;
  const days = Number(minDays);
  const ready = chosen.length > 0 && Number.isInteger(days) && days >= 1;
  const launch = (e: FormEvent) => {
    e.preventDefault();
    if (!ready) return;
    setBusy(true);
    setError(null);
    rules.replay(ruleId, revision, chosen, days)
      .then(async (r) => {
        setJobs(r.result.jobs);
        setMetrics(await rules.metrics(ruleId, revision, r.replay_id));
      })
      .catch(setError)
      .finally(() => setBusy(false));
  };
  return (
    <section aria-labelledby={ids.runs} className="replay-panel">
      <h2 id={ids.runs}>Replay on completed runs</h2>
      <p className="muted">Evaluates the revision over stored outputs of runs in your cases. Counts only: no source is read and no alert is created.</p>
      <form className="form" onSubmit={launch} aria-busy={busy || undefined}>
        <div className="form-grid">
          <div className="field">
            <label htmlFor={ids.rev}>Revision</label>
            <select id={ids.rev} value={revision} onChange={(e) => { setRevision(Number(e.target.value)); setMetrics(null); }}>
              {revisions.map((r) => (
                <option key={r.revision} value={r.revision}>
                  {r.revision} · {STATE_LABEL[r.state] ?? r.state}{r.origin === "model_proposal" ? " · model suggestion" : ""}
                </option>
              ))}
            </select>
          </div>
          <div className="field">
            <label htmlFor={ids.days}>Minimum examined days for a forecast</label>
            <input id={ids.days} type="number" min={1} step={1} required value={minDays} onChange={(e) => setMinDays(e.target.value)} />
          </div>
          <fieldset className="field field-wide">
            <legend>Runs</legend>
            <Result load={runs} retry={retryRuns}>{(all) => <RunChoice runs={all.filter((r) => REPLAYABLE.has(r.state))} chosen={chosen} setChosen={setChosen} />}</Result>
          </fieldset>
        </div>
        <div className="form-actions">
          <button type="submit" className="button button-primary" disabled={busy || !ready}>{busy ? "Replaying…" : "Run replay"}</button>
        </div>
        {error !== null && <p className="error-text" role="alert"><ErrorText error={describeError(error)} /></p>}
      </form>
      {metrics && <MetricsView metrics={metrics} jobs={jobs} />}
    </section>
  );
}

function RunChoice({ runs, chosen, setChosen }: { runs: Investigation[]; chosen: string[]; setChosen: (ids: string[]) => void }) {
  if (runs.length === 0) return <p className="muted">No completed runs in your cases. Replay needs a run with stored analytics.</p>;
  return (
    <ul className="plain run-choice">
      {runs.map((r) => (
        <li key={r.job_id}>
          <label className="checkbox">
            <input type="checkbox" checked={chosen.includes(r.job_id)}
                   onChange={(e) => setChosen(e.target.checked ? [...chosen, r.job_id] : chosen.filter((x) => x !== r.job_id))} />
            {r.plan.purpose} <code>{r.job_id}</code> · {r.state} · {formatTime(r.created_at)}
          </label>
        </li>
      ))}
    </ul>
  );
}

const fmt = (n: number | null, digits = 1) => (n === null ? "Unknown" : Number.isInteger(n) ? String(n) : n.toFixed(digits));

export function MetricsView({ metrics: m, jobs }: { metrics: RevisionMetrics; jobs: { job_id: string; state: string; reason: string | null; missing_kinds: string[] }[] }) {
  const f = m.forecast;
  const t = m.analyst_time;
  const rows = useMemo(() => m.days.map((d) => ({ key: d.day, label: d.examined ? d.day : `${d.day} (not examined)`, count: d.matches })), [m.days]);
  const unevaluated = jobs.filter((j) => j.state !== "evaluated");
  const basisLabel = t.basis === "measured" ? `Measured: median of ${t.reviewed_alerts} reviewed alerts of this rule`
    : t.basis === "configured" ? "Configured: site minutes per alert (no reviews measured yet)" : "Unknown";
  return (
    <section className="metrics" aria-label={`Replay results for revision ${m.revision}`}>
      <h3>Results for revision {m.revision} <Hash value={m.revision_hash} /></h3>
      <dl className="stat-list">
        <div><dt>Historical matches</dt><dd>{m.historical_matches}</dd></div>
        <div><dt>Would-be alerts</dt><dd>{m.would_alert}</dd></div>
        <div><dt>Duplicates (deduplicated)</dt><dd>{m.duplicates}</dd></div>
        <div><dt>Suppressed by cooldown</dt><dd>{m.cooled}</dd></div>
      </dl>
      <h4>Expected daily load</h4>
      {f.state === "available" ? (
        <p>
          {fmt(f.mean_per_day, 2)} would-be alerts per day on average (median {fmt(f.median_per_day)}, 95th percentile {fmt(f.p95_per_day)},
          busiest day {f.max_per_day}), over {f.examined_days} examined days.
        </p>
      ) : (
        <p>Not forecast: {f.examined_days} examined {f.examined_days === 1 ? "day" : "days"}, fewer than the {f.min_days} you asked for.</p>
      )}
      <h4>Analyst time</h4>
      <p data-basis={t.basis}>
        <Chip tone={t.basis === "unknown" ? "off" : t.basis === "measured" ? "ok" : "warn"}>{basisLabel}</Chip>{" "}
        {t.basis === "unknown"
          ? "No alert of this rule has been reviewed and the site has not configured minutes per alert, so analyst time is unknown."
          : <>{fmt(t.minutes_per_alert)} minutes per alert: {fmt(t.historical_minutes)} minutes for the replayed history
            {t.expected_minutes_per_day !== null ? <>, about {fmt(t.expected_minutes_per_day)} minutes per day expected</> : <>; daily time unknown without a forecast</>}.</>}
      </p>
      {rows.length > 0
        ? <CountChart title="Matches per day" rows={rows} unit="matches" />
        : <p className="muted">No matches on any examined day.</p>}
      {unevaluated.length > 0 && (
        <>
          <h4>Runs not evaluated (unknown, not zero)</h4>
          <ul className="plain">
            {unevaluated.map((j) => (
              <li key={j.job_id}><code>{j.job_id}</code>: {j.state}{j.missing_kinds.length ? ` (missing ${j.missing_kinds.join(", ")})` : j.reason ? ` (${j.reason})` : ""}</li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

// Workflow pages ------------------------------------------------------------------------------------------------

export function NewWorkflowPage() {
  const load = useCallback((s: AbortSignal) => Promise.all([rules.catalog(s), rules.list(s)]), []);
  const [data, retry] = useLoad(load);
  return (
    <Page title="New workflow" actions={<Link className="button" to="/rules">All rules</Link>}>
      <Result load={data} retry={retry}>{([c, r]) => <WorkflowWorkspace catalog={c} rules={r} revisions={[]} onSaved={() => {}} />}</Result>
    </Page>
  );
}

export function WorkflowPage() {
  const { workflowId = "" } = useParams();
  const load = useCallback((s: AbortSignal) => Promise.all([rules.catalog(s), rules.list(s), rules.workflow(workflowId, s)]), [workflowId]);
  const [data, retry] = useLoad(load);
  const title = data.state === "ok" ? data.value[2].at(-1)?.definition.name ?? "Workflow" : "Workflow";
  return (
    <Page title={title} actions={<Link className="button" to="/rules">All rules</Link>}>
      <Result load={data} retry={retry}>{([c, r, w]) => <WorkflowWorkspace key={w.length} catalog={c} rules={r} revisions={w} onSaved={retry} />}</Result>
    </Page>
  );
}

function WorkflowWorkspace({ catalog, rules: ruleList, revisions, onSaved }: {
  catalog: Catalog; rules: Revision[]; revisions: WorkflowRevision[]; onSaved: () => void;
}) {
  const navigate = useNavigate();
  const latest = revisions.at(-1);
  const [draft, setDraft] = useState<WorkflowDefinition>(() => latest?.definition ?? emptyWorkflow());
  const name = useUserNames(revisions.flatMap((r) => [r.author, ...r.approvals.map((a) => a.approver)]));
  const [issues, setIssues] = useState<Issue[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => setIssues(null), [draft]);
  const validate = async () => {
    const v = await rules.validateWorkflow(toWorkflowDefinition(draft));
    setIssues(v.issues);
    return v;
  };
  const run = (fn: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    fn().catch(setError).finally(() => setBusy(false));
  };
  const save = () => run(async () => {
    const v = await validate();
    if (!v.valid) return;
    if (latest) {
      await rules.editWorkflow(latest.workflow_id, toWorkflowDefinition(draft));
      onSaved();
    } else {
      const w = await rules.createWorkflow(toWorkflowDefinition(draft));
      navigate(`/rules/workflows/${encodeURIComponent(w.workflow_id)}`);
    }
  });
  const cols: Column<WorkflowRevision>[] = [
    { key: "rev", header: "Revision", value: (r) => r.revision, numeric: true },
    { key: "state", header: "State", value: (r) => r.state, render: (r) => <StateChip state={r.state} /> },
    { key: "hash", header: "Hash", value: (r) => r.content_hash, render: (r) => <Hash value={r.content_hash} /> },
    { key: "author", header: "Author", value: (r) => name(r.author) },
    { key: "created", header: "Saved", value: (r) => r.created_at, render: (r) => formatTime(r.created_at) },
    { key: "approvals", header: "Approvals", value: (r) => r.approvals.length,
      render: (r) => r.approvals.length === 0 ? <span className="muted">None</span> : (
        <ul className="plain">
          {r.approvals.map((a) => (
            <li key={a.approval_id}>By {name(a.approver)}, <Hash value={a.revision_hash} />{a.revoked_at ? <> · revoked ({a.revoked_reason ?? "unknown"})</> : <> · live</>}</li>
          ))}
        </ul>
      ) },
  ];
  return (
    <div className="rule-workspace">
      <p className="muted fw-intro">
        A workflow decides what happens to a rule's would-be alert after the publication gate: enrichment, model review and
        routing, all inside one approved scope. It never publishes anything itself.
      </p>
      <section className="form" aria-label="Workflow definition">
        <WorkflowEditor value={draft} onChange={setDraft} catalog={catalog} rules={ruleList} issues={issues ?? []} />
        <IssueSummary issues={issues} />
        {error !== null && <p className="error-text" role="alert"><ErrorText error={describeError(error)} /></p>}
        <div className="form-actions">
          <button type="button" className="button" disabled={busy} onClick={() => run(async () => { await validate(); })}>Validate</button>
          <button type="button" className="button button-primary" disabled={busy} onClick={save}>{latest ? "Save new revision" : "Save draft"}</button>
          {latest?.state === "draft" && (
            <button type="button" className="button" disabled={busy}
                    onClick={() => run(async () => { await rules.proposeWorkflow(latest.workflow_id, latest.revision); onSaved(); })}>
              Propose revision {latest.revision} for review
            </button>
          )}
        </div>
      </section>
      <WorkflowApproval revisions={revisions} onChanged={onSaved} />
      {revisions.length > 0 && (
        <section aria-label="Workflow revision history">
          <h2>Revision history</h2>
          <DataTable caption="Workflow revisions" columns={cols} rows={revisions} rowKey={(r) => String(r.revision)}
                     initialSort={{ key: "rev", dir: "descending" }} empty={<p>No revisions.</p>} />
        </section>
      )}
    </div>
  );
}
