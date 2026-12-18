// Retained findings (10A): the analyst-selected outputs that persist after a run ends. Server state only, so they
// reopen after a restart. Evidence is re-read live per reference; expired or refused lookups are stated as such.

import { useCallback, useState } from "react";
import { Link, useParams } from "react-router";
import { analysis, type FindingView } from "../api/analysis";
import { api } from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Result, useLoad } from "../components/Load";
import { Chip, EmptyState, Page, SetupActions } from "../components/ui";
import { FindingChallenge, VerificationChip } from "./FindingChallenge";
import { FindingMappings } from "./findings/Mappings";
import { formatUtc } from "./investigationForm";
import { RaiseAlert } from "./RaiseAlert";
import { FindingReview } from "./review/FindingReview";
import { EvidenceStatusChip, eventSummary, SourceJump } from "./timeline/EvidenceDrawer";
import { periodText, refText } from "./timeline/RankedPeriods";
import { BookmarkButton } from "../workspace/Bookmarks";
import { ListControls, matchesListFilters, useListFilters } from "../workspace/ListControls";
import { usePublishAssistantContext } from "../assistant/context";

const DISPOSITIONS = ["pending", "confirmed", "rejected", "needs_context", "benign_explained"]
  .map((d) => ({ value: d, label: d.replace("_", " ") }));

const fpath = (fid: string) => `/findings/${encodeURIComponent(fid)}`;

async function allFindings(signal: AbortSignal): Promise<{ view: FindingView; caseTitle: string }[]> {
  const cases = await api.cases(signal);
  const lists = await Promise.all(cases.map(async (c) => (await analysis.caseFindings(c.case_id, signal)).map((view) => ({ view, caseTitle: c.title }))));
  return lists.flat();
}

type Row = Awaited<ReturnType<typeof allFindings>>[number];

const LEVEL_TEXT = (v: string | null) => v ?? "not set";

export function FindingsList() {
  const [load, retry] = useLoad(allFindings);
  const [filters, patch, apply] = useListFilters();
  const columns: Column<Row>[] = [
    { key: "created", header: "Kept (UTC)", value: (r) => r.view.created_at, render: (r) => <span className="nowrap">{formatUtc(r.view.created_at)}</span> },
    { key: "case", header: "Case", value: (r) => r.caseTitle },
    { key: "subject", header: "Subject", value: (r) => r.view.finding.subject_ref },
    { key: "period", header: "Period", value: (r) => r.view.finding.period.start, render: (r) => <span className="nowrap">{periodText(r.view.finding.period)}</span> },
    { key: "disposition", header: "Disposition", value: (r) => r.view.finding.disposition.state },
    { key: "version", header: "Version", value: (r) => r.view.finding.version, numeric: true },
    { key: "open", header: "Finding", value: (r) => r.view.finding.finding_id, render: (r) => <Link to={fpath(r.view.finding.finding_id)}>Open</Link> },
  ];
  return (
    <Page title="Findings">
      <Result load={load} retry={retry}>
        {(rows) => rows.length === 0 ? (
          <EmptyState title="No retained findings in your cases">
            <p>Periods an analyst chose to keep, with the reason and evidence references. A review with no findings is a valid result.</p>
            <p><Link to="/investigations">Open an investigation</Link> and use "Keep as finding" on a ranked period.</p>
            <h3>Get ready</h3>
            <SetupActions />
          </EmptyState>
        ) : (
          <>
            <ListControls list="findings" filters={filters} onChange={patch} onApply={apply} statuses={DISPOSITIONS} />
            <DataTable caption="Retained findings" columns={columns} rowKey={(r) => r.view.finding.finding_id}
                       rows={rows.filter((r) => matchesListFilters(filters, r.view.case_id, r.view.finding.disposition.state))}
                       filter={filters.text ?? ""} onFilterChange={(t) => patch({ text: t || undefined })}
                       initialSort={{ key: "created", dir: "descending" }} filterLabel="Filter findings" empty={<p>No findings match these filters.</p>} />
          </>
        )}
      </Result>
    </Page>
  );
}

export function FindingDetail() {
  const { findingId = "" } = useParams();
  const [versions, retry] = useLoad(useCallback((s: AbortSignal) => analysis.findingVersions(findingId, s), [findingId]));
  return (
    <Page title="Finding">
      <Result load={versions} retry={retry}>
        {(vs) => vs.length === 0 ? <p className="muted">This finding has no stored version.</p> : <Detail key={vs.length} versions={vs} onChanged={retry} />}
      </Result>
    </Page>
  );
}

function Detail({ versions, onChanged }: { versions: FindingView[]; onChanged: () => void }) {
  const latest = versions.at(-1)!;
  const [shown, setShown] = useState(latest.finding.version);
  const v = versions.find((x) => x.finding.version === shown) ?? latest;
  const f = v.finding;
  usePublishAssistantContext({ caseId: latest.case_id, jobId: latest.job_id, findingId: latest.finding.finding_id });
  return (
    <>
      <section className="panel" aria-label="Finding">
        <dl className="facts">
          <dt>Finding</dt><dd><code>{f.finding_id}</code></dd>
          <dt>Version</dt>
          <dd>
            <label className="sr-only" htmlFor="fv">Version</label>
            <select id="fv" value={shown} onChange={(e) => setShown(Number(e.target.value))}>
              {versions.map((x) => <option key={x.finding.version} value={x.finding.version}>
                {x.finding.version}{x.finding.version === latest.finding.version ? " (latest)" : ""}
              </option>)}
            </select>
          </dd>
          <dt>Subject</dt><dd>{f.subject_ref ? <code>{f.subject_ref}</code> : <span className="unknown">not recorded</span>}</dd>
          <dt>Period</dt><dd>{periodText(f.period)}</dd>
          <dt>Run</dt><dd><Link to={`/investigations/${encodeURIComponent(v.job_id)}`}>Open the investigation</Link></dd>
          <dt>Disposition</dt>
          <dd><Chip tone="off">{f.disposition.state.replace("_", " ")}</Chip>{f.disposition.analyst && <span className="chip-note">by {f.disposition.analyst}{f.disposition.decided_at && `, ${formatUtc(f.disposition.decided_at)}`}</span>}</dd>
          <dt>Reason</dt><dd>{f.disposition.reason ?? <span className="unknown">none</span>}</dd>
          <dt>Severity</dt><dd>{LEVEL_TEXT(f.severity)}</dd>
          <dt>Evidence confidence</dt><dd>{LEVEL_TEXT(f.evidence_confidence)}</dd>
          <dt>Novelty</dt><dd>{LEVEL_TEXT(f.novelty)}</dd>
          <dt>Uncertainty</dt><dd>{f.uncertainty}</dd>
          <dt>Model review</dt><dd>{f.model_provenance ? `${f.model_provenance.provider} / ${f.model_provenance.model}` : `none (${v.review_state.replace("_", " ")})`}</dd>
          <dt>Retention</dt><dd>{v.expires_at ? `expires ${formatUtc(v.expires_at)}` : "kept until a retention policy applies"}</dd>
          <dt>Publication</dt><dd><Chip tone="off">Not publishable: {v.publication_block.replace("_", " ")}</Chip></dd>
        </dl>
        <h3>Claims</h3>
        {f.claims.length === 0 ? <p className="muted">No claims.</p> : (
          <ol className="claims">
            {f.claims.map((c, i) => <li key={i}><Chip tone="off">{c.kind.replace("_", " ")}</Chip> <VerificationChip claim={c} /> {c.text} <span className="chip-note">cites {c.event_refs.map(refText).join(", ") || "nothing"}</span></li>)}
          </ol>
        )}
        {f.contrary_evidence.length > 0 && (<><h3>Conflicting evidence and alternative explanations</h3><ul className="plain-list">{f.contrary_evidence.map((c, i) => <li key={i}>{c.kind === "observed" && <Chip tone="warn">conflicting evidence</Chip>} {c.text}{c.event_refs.length > 0 && <span className="chip-note"> cites {c.event_refs.map(refText).join(", ")}</span>}</li>)}</ul></>)}
        {f.missing_evidence.length > 0 && (<><h3>Missing evidence and gaps</h3><ul className="plain-list">{f.missing_evidence.map((m, i) => <li key={i}>{m}</li>)}</ul></>)}
        {f.comparison && <><h3>Comparison</h3><p>{f.comparison.description ?? f.comparison.method}</p></>}
        <BookmarkButton kind="finding" targetId={f.finding_id} label={`${f.subject_ref ?? "no subject"} · ${periodText(f.period)}`} />
        <RaiseAlert key={`${f.finding_id}|${f.version}`} basis={{ kind: "finding", findingId: f.finding_id, version: f.version }}
                    refs={[]} label={`finding version ${f.version}`} />
      </section>
      {shown === latest.finding.version && <FindingChallenge view={latest} onChanged={onChanged} />}
      {shown === latest.finding.version && <FindingMappings view={latest} onChanged={onChanged} />}
      <h2 className="section-title">Versions</h2>
      <table className="data-table compact">
        <thead><tr><th scope="col" className="num">Version</th><th scope="col">Disposition</th><th scope="col">Reason</th><th scope="col">Decided (UTC)</th><th scope="col">Claims</th></tr></thead>
        <tbody>
          {versions.map((x) => (
            <tr key={x.finding.version} aria-current={x.finding.version === shown || undefined}>
              <td className="num">{x.finding.version}</td><td>{x.finding.disposition.state}</td><td>{x.finding.disposition.reason}</td>
              <td className="nowrap">{x.finding.disposition.decided_at ? formatUtc(x.finding.disposition.decided_at) : ""}</td>
              <td className="num">{x.finding.claims.length}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <FindingReview versions={versions} />
      <EvidenceTrail fid={f.finding_id} />
    </>
  );
}

function EvidenceTrail({ fid }: { fid: string }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => analysis.findingEvidence(fid, s), [fid]));
  return (
    <section aria-labelledby="ev-h">
      <div className="page-header">
        <h2 id="ev-h" className="section-title">Evidence status</h2>
        <button type="button" className="button" onClick={retry}>Look up again</button>
      </div>
      <p className="hint">Each reference is looked up again at the source now. References are kept; record content is not.</p>
      <Result load={load} retry={retry}>
        {(t) => (
          <>
            <ul className="evidence-list" aria-label="Evidence references">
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
    </section>
  );
}
