// Evidence refresh (10C): look the selected references up again and state, per reference, whether the record is
// unchanged, changed, expired or gone since it was last retrieved in this session. Only server-side keyed digests
// are kept for the comparison; record content is neither stored nor shown here.

import { useState } from "react";
import type { EventRef } from "../../api/analysis";
import { describeError } from "../../api/client";
import { review, type RefreshView } from "../../api/review";
import { Chip, ErrorText } from "../../components/ui";
import { formatUtc } from "../investigationForm";
import { previousFor, REFRESH_TEXT, REFRESH_TONE, refreshCounts, refKey, refLabel, remember } from "./model";

const MAX = 50; // server bound per request

export function EvidenceRefresh({ jobId, refs, label = "Refresh evidence" }: { jobId: string; refs: EventRef[]; label?: string }) {
  const [view, setView] = useState<RefreshView | null>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<ReturnType<typeof describeError> | null>(null);
  const batch = refs.slice(0, MAX);

  async function run() {
    setBusy(true);
    setFailure(null);
    try {
      const out = await review.refresh(jobId, batch, previousFor(jobId, batch));
      remember(jobId, out.items);
      setView(out);
    } catch (err) {
      setFailure(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  const byKey = new Map((view?.items ?? []).map((it) => [refKey(it.ref), it]));
  return (
    <div className="refresh" aria-label="Evidence refresh" role="group">
      <div className="chip-row">
        <button type="button" className="button" disabled={busy || batch.length === 0} onClick={run}>
          {busy ? "Retrieving…" : `${label} (${batch.length})`}
        </button>
        {view && <span className="chip-note">Checked {formatUtc(view.checked_at)}</span>}
        {refs.length > MAX && <span className="chip-note">First {MAX} of {refs.length} references; narrow the selection for the rest.</span>}
      </div>
      {batch.length === 0 && <p className="hint">Select events or claims to refresh their evidence.</p>}
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
      {view && (
        <>
          <p className="hint" role="status">
            {refreshCounts(view.items).map(([s, n]) => `${n} ${REFRESH_TEXT[s].toLowerCase()}`).join("; ")}.
          </p>
          <ul className="evidence-list" aria-label="Refreshed references">
            {batch.map((r) => {
              const it = byKey.get(refKey(r));
              return (
                <li key={refKey(r)} data-refresh-state={it?.state ?? "not_checked"}>
                  <code>{r.source_id}</code> <code>{refLabel(r)}</code>
                  {it ? <Chip tone={REFRESH_TONE[it.state]}>{REFRESH_TEXT[it.state]}</Chip> : <span className="unknown">not checked</span>}
                  {it?.reason && <code>{it.reason}</code>}
                </li>
              );
            })}
          </ul>
        </>
      )}
    </div>
  );
}
