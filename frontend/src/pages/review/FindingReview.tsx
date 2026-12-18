// Mount point for a finding page (10C): versioned comparison and the contextual deep review of the latest version.

import { useState } from "react";
import type { EventRef, FindingView } from "../../api/analysis";
import { DeepReview } from "./DeepReview";
import { refKey } from "./model";
import { VersionCompare } from "./VersionCompare";

export function FindingReview({ versions }: { versions: FindingView[] }) {
  const latest = versions.reduce((a, b) => (b.finding.version > a.finding.version ? b : a));
  const f = latest.finding;
  const [open, setOpen] = useState(false);
  const cited = new Map<string, EventRef>();
  for (const r of f.event_refs) cited.set(refKey(r), r);
  for (const c of f.claims) for (const r of c.event_refs) cited.set(refKey(r), r);
  return (
    <>
      <VersionCompare versions={versions} />
      <section aria-labelledby="fdr-h">
        <div className="page-header">
          <h2 id="fdr-h" className="section-title">Deep review</h2>
          {f.subject_ref && (
            <button type="button" className="button" aria-expanded={open} onClick={() => setOpen(!open)}>
              {open ? "Close deep review" : "Open deep review"}
            </button>
          )}
        </div>
        {!f.subject_ref ? <p className="hint">This finding records no subject, so there is no subject context to review.</p>
          : open && (
            <DeepReview jobId={latest.job_id} subject={f.subject_ref} period={f.period} cited={[...cited.values()]}
                        claims={f.claims} findingId={f.finding_id} />
          )}
      </section>
    </>
  );
}
