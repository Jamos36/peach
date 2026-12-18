// Case report panel (17B): choose scope, format and redaction profile, preview the draft built from the case as it
// is now, enter recommendations, sign off (an immutable, hashed version) and export signed versions for download.
// The preview is inert: Markdown and CSV as plain text, HTML only inside a sandboxed frame (no scripts, no same
// origin) that also carries the report's own strict Content-Security-Policy. Downloads go through the server, which
// re-checks case membership and the recorded hash each time.

import { useCallback, useId, useState } from "react";
import { describeError, type ApiError } from "../api/client";
import {
  FORMATS, PROFILES, reportsApi, type ProfileName, type ReportDraft, type ReportExport, type ReportFormat,
  type ReportVersion, type ScopeChoice,
} from "../api/reports";
import { Result, useLoad } from "../components/Load";
import { ErrorText } from "../components/ui";
import { formatUtc } from "./investigationForm";

type Failure = ReturnType<typeof describeError>;

function scopeOf(value: string): ScopeChoice {
  if (value.startsWith("job:")) return { job_id: value.slice(4) };
  if (value.startsWith("finding:")) return { finding_id: value.slice(8) };
  return {};
}

export function CaseReport({ caseId, writer }: { caseId: string; writer: boolean }) {
  const ids = useId();
  const [scope, setScope] = useState("case");
  const [format, setFormat] = useState<ReportFormat>("md");
  const [profile, setProfile] = useState<ProfileName>("full");
  const [draft, setDraft] = useState<ReportDraft | null>(null);
  const [options, setOptions] = useState<{ runs: string[]; findings: string[] }>({ runs: [], findings: [] });
  const [reco, setReco] = useState("");
  const [statement, setStatement] = useState("");
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [versionsKey, setVersionsKey] = useState(0);

  async function act(fn: () => Promise<void>) {
    setBusy(true);
    setFailure(null);
    setNotice(null);
    try {
      await fn();
    } catch (err) {
      setFailure(describeError(err));
      if ((err as ApiError).code === "report_changed") setNotice("The case changed since this preview. Preview again before signing off.");
    } finally {
      setBusy(false);
    }
  }

  const preview = () => act(async () => {
    const d = await reportsApi.draft(caseId, scopeOf(scope), profile, format);
    setDraft(d);
    setReco(d.model.recommendations ?? "");
    if (d.model.scope.kind === "case") {
      setOptions({ runs: d.model.runs.map((r) => r.job_id), findings: d.model.findings.map((f) => f.finding_id) });
    }
  });

  const saveReco = () => act(async () => {
    await reportsApi.setRecommendations(caseId, scopeOf(scope), reco);
    setNotice("Recommendations saved. Preview again to see them in the report.");
    setDraft(null);
  });

  const signOff = () => act(async () => {
    if (!draft) return;
    const v = await reportsApi.signOff(caseId, scopeOf(scope), statement.trim(), draft.content_sha256);
    setNotice(`Signed off as version ${v.version}.`);
    setStatement("");
    setVersionsKey((k) => k + 1);
  });

  const fullProfile = draft?.model.redaction.profile === "full";
  return (
    <div className="report-panel">
      <form className="inline-form" aria-label="Report options" onSubmit={(e) => { e.preventDefault(); void preview(); }}>
        <label htmlFor={`${ids}-scope`}>Scope</label>
        <select id={`${ids}-scope`} value={scope} onChange={(e) => { setScope(e.target.value); setDraft(null); }}>
          <option value="case">Whole case</option>
          {options.runs.map((j) => <option key={j} value={`job:${j}`}>Run {j}</option>)}
          {options.findings.map((f) => <option key={f} value={`finding:${f}`}>Finding {f}</option>)}
        </select>
        <label htmlFor={`${ids}-format`}>Format</label>
        <select id={`${ids}-format`} value={format} onChange={(e) => { setFormat(e.target.value as ReportFormat); setDraft(null); }}>
          {FORMATS.map((f) => <option key={f.value} value={f.value}>{f.label}</option>)}
        </select>
        <label htmlFor={`${ids}-profile`}>Redaction</label>
        <select id={`${ids}-profile`} value={profile} onChange={(e) => { setProfile(e.target.value as ProfileName); setDraft(null); }}>
          {PROFILES.map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
        </select>
        <button type="submit" className="button" disabled={busy}>Preview</button>
      </form>
      <p className="hint">{PROFILES.find((p) => p.value === profile)?.hint} Excluded values are removed from the report before any format is produced.</p>
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
      {notice && <p role="status">{notice}</p>}

      {draft && draft.rendered !== null && (
        <>
          <p className="hint">
            Draft built {formatUtc(draft.model.generated_at)}: {draft.model.totals.findings} findings, {draft.model.totals.claims} claims,{" "}
            {draft.model.totals.event_refs} evidence references, {draft.model.totals.alerts} alerts. Content hash{" "}
            <code>{draft.content_sha256.slice(0, 16)}</code>.
          </p>
          {draft.format === "html" ? (
            <iframe title="Report preview" className="report-preview" sandbox="" srcDoc={draft.rendered} referrerPolicy="no-referrer" />
          ) : (
            <pre className="report-preview" aria-label="Report preview">{draft.rendered}</pre>
          )}
        </>
      )}

      {writer && (
        <>
          <form className="field" aria-label="Recommendations" onSubmit={(e) => { e.preventDefault(); void saveReco(); }}>
            <label htmlFor={`${ids}-reco`}>Recommendations for this scope</label>
            <textarea id={`${ids}-reco`} value={reco} maxLength={8000} rows={3} onChange={(e) => setReco(e.target.value)} />
            <button type="submit" className="button" disabled={busy}>Save recommendations</button>
          </form>
          <form className="inline-form" aria-label="Sign off" onSubmit={(e) => { e.preventDefault(); void signOff(); }}>
            <label htmlFor={`${ids}-statement`}>Reviewer statement</label>
            <input id={`${ids}-statement`} value={statement} maxLength={2000} onChange={(e) => setStatement(e.target.value)} />
            <button type="submit" className="button" disabled={busy || !draft || !fullProfile || !statement.trim()}>Sign off</button>
          </form>
          <p className="hint">Sign-off records the previewed report, unredacted, as an immutable version with its hash. Preview with the Full profile first; redaction is chosen per export.</p>
        </>
      )}
      <Versions key={versionsKey} caseId={caseId} />
    </div>
  );
}

function Versions({ caseId }: { caseId: string }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => reportsApi.versions(caseId, s), [caseId]));
  return (
    <Result load={load} retry={retry}>
      {(vs) => vs.length === 0 ? <p className="muted">No signed report versions.</p> : (
        <ul className="plain-list" aria-label="Signed report versions">
          {vs.map((v) => <VersionRow key={v.version_id} v={v} />)}
        </ul>
      )}
    </Result>
  );
}

function VersionRow({ v }: { v: ReportVersion }) {
  const ids = useId();
  const [format, setFormat] = useState<ReportFormat>("md");
  const [profile, setProfile] = useState<ProfileName>("full");
  const [exp, setExp] = useState<ReportExport | null>(null);
  const [failure, setFailure] = useState<Failure | null>(null);
  const scope = v.scope.kind === "case" ? "whole case" : v.scope.kind === "job" ? `run ${v.scope.job_id}` : `finding ${v.scope.finding_id}`;
  async function create() {
    setFailure(null);
    try {
      setExp(await reportsApi.createExport(v.version_id, format, profile));
    } catch (err) {
      setFailure(describeError(err));
    }
  }
  return (
    <li>
      <span className="chip-note">Version {v.version}, {scope}</span> signed by {v.signed_by}, {formatUtc(v.signed_at)}: {v.statement}{" "}
      <code title={v.model_sha256}>{v.model_sha256.slice(0, 16)}</code>
      <form className="inline-form" aria-label={`Export version ${v.version}`} onSubmit={(e) => { e.preventDefault(); void create(); }}>
        <label htmlFor={`${ids}-f`}>Format</label>
        <select id={`${ids}-f`} value={format} onChange={(e) => setFormat(e.target.value as ReportFormat)}>
          {FORMATS.map((f) => <option key={f.value} value={f.value}>{f.label}</option>)}
        </select>
        <label htmlFor={`${ids}-p`}>Redaction</label>
        <select id={`${ids}-p`} value={profile} onChange={(e) => setProfile(e.target.value as ProfileName)}>
          {PROFILES.map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
        </select>
        <button type="submit" className="button">Export</button>
        {exp && (
          <a className="button" href={`/api/v1/exports/${encodeURIComponent(exp.export_id)}`} download>
            Download {exp.format.toUpperCase()} ({exp.redaction.profile})
          </a>
        )}
        {exp && <code title={exp.sha256}>sha256 {exp.sha256.slice(0, 16)}</code>}
        {failure && <span className="error-text" role="alert"><ErrorText error={failure} /></span>}
      </form>
    </li>
  );
}
