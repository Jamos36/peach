// After a run ends (10A): what the server measured is left. Scratch presence is checked on disk when asked;
// derived job-scoped rows are counted with their retention expiry; retained findings are counted.

import { useCallback } from "react";
import { Link } from "react-router";
import { analysis, type CleanupView } from "../../api/analysis";
import { Result, useLoad } from "../../components/Load";
import { Chip } from "../../components/ui";
import { formatUtc } from "../investigationForm";

const TABLE_TEXT: Record<string, string> = {
  checkpoints: "Daily coverage counts (checkpoints)",
  analytics_deviations: "Deviation summaries",
  analytics_changes: "Change points",
  analytics_context: "Context records",
  analytics_peer_sets: "Peer sets",
  analytics_peer_comparisons: "Peer comparisons",
  discovery_reviews: "Model reviews of ranked windows",
};

function expiry(d: CleanupView["derived"][number]): string {
  if (d.rows === 0) return "none remain";
  const parts = [];
  if (d.without_expiry > 0) parts.push(`${d.without_expiry} kept until a retention policy applies`);
  if (d.earliest_expiry)
    parts.push(d.earliest_expiry === d.latest_expiry ? `expire ${formatUtc(d.earliest_expiry)}`
      : `expire ${formatUtc(d.earliest_expiry)} to ${formatUtc(d.latest_expiry!)}`);
  return parts.join("; ");
}

/** Mount with `key` set to the job state so the measurement repeats when the run ends. */
export function RunCleanup({ jobId }: { jobId: string }) {
  const fetchCleanup = useCallback((s: AbortSignal) => analysis.cleanup(jobId, s), [jobId]);
  const [load, retry] = useLoad(fetchCleanup);
  return (
    <section className="panel" aria-labelledby="cleanup-h">
      <div className="page-header">
        <h2 id="cleanup-h">Cleanup after the run</h2>
        <button type="button" className="button" onClick={retry}>Check again</button>
      </div>
      <Result load={load} retry={retry}>
        {(c) => (
          <>
            <dl className="facts">
              <dt>Checked</dt><dd className="tabular">{formatUtc(c.checked_at)}</dd>
              <dt>Run</dt><dd>{c.ended ? <Chip tone="ok">Ended: {c.job_state}</Chip> : <Chip tone="warn">Not ended: {c.job_state}</Chip>}</dd>
              <dt>Temporary event data</dt>
              <dd data-scratch={c.scratch.state}>
                {c.scratch.state === "absent"
                  ? <><Chip tone="ok">Removed</Chip><span className="chip-note">the run's scratch directory (staged copies, frames, spill files) does not exist</span></>
                  : <><Chip tone={c.ended ? "danger" : "warn"}>Present</Chip><span className="chip-note">{c.scratch.bytes} bytes in the run's scratch directory{c.ended ? "; the worker removes it at the next cleanup" : " while the run holds it"}</span></>}
              </dd>
              <dt>Events</dt><dd>Never stored. The explorer re-reads the source live while the approved scope is valid.</dd>
              <dt>Retained findings</dt>
              <dd>{c.findings} <Link to="/findings">Findings</Link></dd>
            </dl>
            <h3>Derived summaries of this run</h3>
            <table className="data-table compact">
              <thead><tr><th scope="col">Record</th><th scope="col" className="num">Rows</th><th scope="col">Retention</th></tr></thead>
              <tbody>
                {c.derived.map((d) => (
                  <tr key={d.table}><td>{TABLE_TEXT[d.table] ?? d.table}</td><td className="num tabular">{d.rows}</td><td>{expiry(d)}</td></tr>
                ))}
              </tbody>
            </table>
            <p className="hint">Counts, labels and dates only; no record content. They expire under the site retention policy for checkpoints.</p>
          </>
        )}
      </Result>
    </section>
  );
}
