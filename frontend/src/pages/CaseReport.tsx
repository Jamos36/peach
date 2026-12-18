// Case report panel (17B): choose scope, format and redaction profile, preview the draft built from the case as it
// is now, enter recommendations, sign off (an immutable, hashed version) and export signed versions for download.
// The preview is inert: Markdown and CSV as plain text, HTML only inside a sandboxed frame (no scripts, no same
// origin) that also carries the report's own strict Content-Security-Policy. Downloads go through the server, which
// re-checks case membership and the recorded hash each time.
// 17C: the format selectors offer only the formats this server can render (GET /report-formats); PDF, DOCX and XLSX
// are not previewed but downloaded from the server. "Briefing" renders the short briefing of the same model and
// redaction (summary, key findings, coverage limits) for the chosen scope.

import { useCallback, useId, useState } from "react";
import { describeError, type ApiError } from "../api/client";
import {
  BASE_FORMATS, PROFILES, reportsApi, type ProfileName, type ReportDraft, type ReportExport, type ReportFormat,
  type ReportFormatInfo, type ReportVersion, type ScopeChoice,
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

/** The formats to offer: the server's available ones, or the always-rendered 17B formats until the list arrives. */
function useFormats(): ReportFormatInfo[] {
  const [load] = useLoad(useCallback((s: AbortSignal) => reportsApi.formats(s), []));
  return load.state === "ok" ? load.value.filter((f) => f.available) : BASE_FORMATS;
}

function FormatSelect({ id, formats, value, onChange }: {
  id: string; formats: ReportFormatInfo[]; value: ReportFormat; onChange: (f: ReportFormat) => void;
}) {
  return (
    <select id={id} value={value} onChange={(e) => onChange(e.target.value as ReportFormat)}>
      {formats.map((f) => <option key={f.format} value={f.format}>{f.label}</option>)}
    </select>
  );
}

/** The chosen format while the server offers it, else Markdown (always rendered). */
function offered(formats: ReportFormatInfo[], format: ReportFormat): ReportFormat {
  return formats.some((f) => f.format === format) ? format : "md";
}

export function CaseReport({ caseId, writer }: { caseId: string; writer: boolean }) {
  const ids = useId();
  const formats = useFormats();
  const [scope, setScope] = useState("case");
  const [chosen, setFormat] = useState<ReportFormat>("md");
  const format = offered(formats, chosen);
  const [briefing, setBriefing] = useState(false);
  const [profile, setProfile] = useState<ProfileName>("full");
  const [draft, setDraft] = useState<ReportDraft | null>(null);
  const [options, setOptions] = useState<{ runs: string[]; findings: string[] }>({ runs: [], findings: [] });
  const [reco, setReco] = useState("");
  const [statement, setStatement] = useState("");
  const [acknowledged, setAcknowledged] = useState(false);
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
    const d = await reportsApi.draft(caseId, scopeOf(scope), profile, format, briefing);
    setDraft(d);
    setAcknowledged(false); // a new preview is acknowledged afresh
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
    const v = await reportsApi.signOff(caseId, scopeOf(scope), statement.trim(), draft.content_sha256, needsAck && acknowledged);
    setNotice(`Signed off as version ${v.version}.`);
    setStatement("");
    setVersionsKey((k) => k + 1);
  });

  const fullProfile = draft?.model.redaction.profile === "full";
  // 09C: omitted periods and unresolved identities are shown, and acknowledged, before sign-off
  const needsAck = !!draft?.model.runs.some((r) => r.reconciliation?.needs_acknowledgement);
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
        <FormatSelect id={`${ids}-format`} formats={formats} value={format} onChange={(f) => { setFormat(f); setDraft(null); }} />
        <label className="checkbox">
          <input type="checkbox" checked={briefing} onChange={(e) => { setBriefing(e.target.checked); setDraft(null); }} /> Briefing
        </label>
        <label htmlFor={`${ids}-profile`}>Redaction</label>
        <select id={`${ids}-profile`} value={profile} onChange={(e) => { setProfile(e.target.value as ProfileName); setDraft(null); }}>
          {PROFILES.map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
        </select>
        <button type="submit" className="button" disabled={busy}>Preview</button>
      </form>
      <p className="hint">{PROFILES.find((p) => p.value === profile)?.hint} Excluded values are removed from the report before any format is produced.{briefing && " The briefing keeps the summary, key findings and coverage limits of the chosen scope; the full report holds the detail."}</p>
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
      {notice && <p role="status">{notice}</p>}

      {draft && (
        <>
          <p className="hint">
            Draft built {formatUtc(draft.model.generated_at)}: {draft.model.totals.findings} findings, {draft.model.totals.claims} claims,{" "}
            {draft.model.totals.event_refs} evidence references, {draft.model.totals.alerts} alerts. Content hash{" "}
            <code>{draft.content_sha256.slice(0, 16)}</code>.
          </p>
          <Reconciliation runs={draft.model.runs} />
          {draft.rendered === null ? (
            <p className="hint">
              {formats.find((f) => f.format === draft.format)?.label ?? draft.format} is not previewed here.{" "}
              <a className="button" href={reportsApi.draftDownload(caseId, scopeOf(scope), profile, draft.format ?? format, draft.briefing)} download>
                Download draft {draft.briefing ? "briefing" : "report"}
              </a>
            </p>
          ) : draft.format === "html" ? (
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
            {needsAck && (
              <label className="checkbox">
                <input type="checkbox" checked={acknowledged} onChange={(e) => setAcknowledged(e.target.checked)} /> I reviewed the omitted periods and unresolved identities
              </label>
            )}
            <button type="submit" className="button" disabled={busy || !draft || !fullProfile || !statement.trim() || (needsAck && !acknowledged)}>Sign off</button>
          </form>
          <p className="hint">Sign-off records the previewed report, unredacted, as an immutable version with its hash. Preview with the Full profile first; redaction is chosen per export.</p>
        </>
      )}
      <Versions key={versionsKey} caseId={caseId} formats={formats} />
    </div>
  );
}

/** 09C: per run, what was not examined and which identities did not resolve (counts only). */
function Reconciliation({ runs }: { runs: ReportDraft["model"]["runs"] }) {
  const shown = runs.filter((r) => r.reconciliation);
  if (shown.length === 0) return null;
  const known = (n: number | null | undefined) => (n === null || n === undefined ? "unknown" : String(n));
  return (
    <section aria-label="Reconciliation before sign-off">
      <h4>Reconciliation before sign-off</h4>
      <ul className="plain-list">
        {shown.map(({ job_id, reconciliation: r }) => r && (
          <li key={job_id}>
            Run {job_id}: {r.state === "available"
              ? `${known(r.omitted_subject_days)} of ${known(r.subject_days)} subject-days omitted, ${known(r.complete_gap_subject_days)} by every source`
              : `coverage ${r.state}${r.reason ? ` (${r.reason})` : ""}: omitted periods unknown`}
            ; unresolved identities: {r.unresolved_state === "not_applicable" ? "not applicable" : known(r.unresolved_identities)}
            {r.unresolved_by_reason.length > 0 && ` (${r.unresolved_by_reason.map((x) => `${x.reason} ${x.count}`).join(", ")})`}
            {r.omitted_periods.length > 0 && (
              <ul>
                {r.omitted_periods.map((p, i) => (
                  <li key={i}>
                    {p.source_id ?? "all sources"}: {formatUtc(p.start)} to {formatUtc(p.end)}, {p.cause}, {p.subjects} subjects
                  </li>
                ))}
              </ul>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

function Versions({ caseId, formats }: { caseId: string; formats: ReportFormatInfo[] }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => reportsApi.versions(caseId, s), [caseId]));
  return (
    <Result load={load} retry={retry}>
      {(vs) => vs.length === 0 ? <p className="muted">No signed report versions.</p> : (
        <ul className="plain-list" aria-label="Signed report versions">
          {vs.map((v) => <VersionRow key={v.version_id} v={v} formats={formats} />)}
        </ul>
      )}
    </Result>
  );
}

function VersionRow({ v, formats }: { v: ReportVersion; formats: ReportFormatInfo[] }) {
  const ids = useId();
  const [chosen, setFormat] = useState<ReportFormat>("md");
  const format = offered(formats, chosen);
  const [briefing, setBriefing] = useState(false);
  const [profile, setProfile] = useState<ProfileName>("full");
  const [exp, setExp] = useState<ReportExport | null>(null);
  const [failure, setFailure] = useState<Failure | null>(null);
  const scope = v.scope.kind === "case" ? "whole case" : v.scope.kind === "job" ? `run ${v.scope.job_id}` : `finding ${v.scope.finding_id}`;
  async function create() {
    setFailure(null);
    try {
      setExp(await reportsApi.createExport(v.version_id, format, profile, briefing));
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
        <FormatSelect id={`${ids}-f`} formats={formats} value={format} onChange={setFormat} />
        <label className="checkbox">
          <input type="checkbox" checked={briefing} onChange={(e) => setBriefing(e.target.checked)} /> Briefing
        </label>
        <label htmlFor={`${ids}-p`}>Redaction</label>
        <select id={`${ids}-p`} value={profile} onChange={(e) => setProfile(e.target.value as ProfileName)}>
          {PROFILES.map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
        </select>
        <button type="submit" className="button">Export</button>
        {exp && (
          <a className="button" href={`/api/v1/exports/${encodeURIComponent(exp.export_id)}`} download>
            Download {exp.format.toUpperCase()}{exp.briefing ? " briefing" : ""} ({exp.redaction.profile})
          </a>
        )}
        {exp && <code title={exp.sha256}>sha256 {exp.sha256.slice(0, 16)}</code>}
        {failure && <span className="error-text" role="alert"><ErrorText error={failure} /></span>}
      </form>
    </li>
  );
}
