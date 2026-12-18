// 12C approver screen: AI-governance exception requests awaiting a decision by someone other than the requester.
// Shown only to people holding aigov.exceptions.approve: a 403 from the server hides the panel. A decision records
// the approval or refusal and never changes the evidence.

import { useCallback, useState } from "react";
import { Link } from "react-router";
import { aigov, type AigovException } from "../../api/aigov";
import { ApiError, describeError } from "../../api/client";
import { DataTable, type Column } from "../../components/DataTable";
import { useLoad } from "../../components/Load";
import { ErrorText } from "../../components/ui";
import { formatUtc } from "../investigationForm";
import { modelText } from "./model";

export function ApproverPanel() {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => aigov.pendingExceptions(s), []));
  const [decided, setDecided] = useState<AigovException[]>([]);
  if (load.state === "loading") return null;
  if (load.state === "error") {
    // Not an approver (403), no such route on this server (404) or the module is off (424): nothing to show here.
    if (load.error instanceof ApiError && [403, 404, 424].includes(load.error.status)) return null;
    return (
      <section className="panel" aria-labelledby="aig-approve">
        <h2 id="aig-approve">Exception requests awaiting your decision</h2>
        <p className="error-text" role="alert"><ErrorText error={describeError(load.error)} />{" "}
          <button type="button" className="link-button" onClick={retry}>Retry</button></p>
      </section>
    );
  }
  const done = new Set(decided.map((x) => x.exception_id));
  const pending = load.value.filter((x) => !done.has(x.exception_id));
  const columns: Column<AigovException>[] = [
    { key: "requested", header: "Requested (UTC)", value: (x) => x.requested_at, render: (x) => <span className="nowrap">{formatUtc(x.requested_at)} by {x.requested_by}</span> },
    { key: "subject", header: "Subject", value: (x) => x.subject_id, render: (x) => <code>{x.subject_id}</code> },
    { key: "model", header: "Model", value: (x) => modelText(x.model), render: (x) => <>{modelText(x.model)} {x.model.catalog_id && <code>{x.model.catalog_id}</code>}</> },
    { key: "reference", header: "Reference", value: (x) => x.reference, render: (x) => <code>{x.reference}</code> },
    { key: "reason", header: "Reason", value: (x) => x.reason },
    { key: "effective", header: "Effective (UTC)", value: (x) => x.effective_from,
      render: (x) => <span className="nowrap">{formatUtc(x.effective_from)} to {x.effective_to ? formatUtc(x.effective_to) : "no end date"}</span> },
    { key: "run", header: "Run", value: (x) => x.job_id, render: (x) => <Link to={`/ai-governance?job=${encodeURIComponent(x.job_id)}`}>Open review</Link> },
    { key: "decide", header: "Decision", value: () => null, render: (x) => <Decide x={x} onDone={(r) => setDecided((d) => [...d, r])} /> },
  ];
  return (
    <section className="panel" aria-labelledby="aig-approve">
      <h2 id="aig-approve">Exception requests awaiting your decision</h2>
      <p className="hint">You can decide requests made by other people only. Approving or refusing records the decision beside the evidence; it never changes a state.</p>
      <DataTable caption="Exception requests awaiting a decision" columns={columns} rows={pending} rowKey={(x) => x.exception_id}
                 empty={<p>No exception requests are waiting for a decision.</p>} />
      {decided.length > 0 && (
        <div role="status">
          <ul className="plain-list" aria-label="Decisions made">
            {decided.map((x) => <li key={x.exception_id}><code>{x.reference}</code>: {x.state === "approved" ? "approved" : "refused"}</li>)}
          </ul>
        </div>
      )}
    </section>
  );
}

function Decide({ x, onDone }: { x: AigovException; onDone: (r: AigovException) => void }) {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ReturnType<typeof describeError> | null>(null);
  async function decide(d: "approve" | "refuse") {
    setBusy(true);
    setError(null);
    try {
      onDone(await aigov.decideException(x.exception_id, d, note.trim() || null));
    } catch (err) {
      setError(describeError(err));
      setBusy(false);
    }
  }
  return (
    <div className="decide">
      <label className="sr-only" htmlFor={`note-${x.exception_id}`}>Decision note for {x.reference}</label>
      <input id={`note-${x.exception_id}`} type="text" maxLength={2000} placeholder="Note (optional)" value={note} onChange={(e) => setNote(e.target.value)} />
      <span className="chip-row">
        <button type="button" className="button" disabled={busy} onClick={() => decide("approve")} aria-label={`Approve ${x.reference}`}>Approve</button>
        <button type="button" className="button" disabled={busy} onClick={() => decide("refuse")} aria-label={`Refuse ${x.reference}`}>Refuse</button>
      </span>
      {error && <span className="error-text" role="alert"><ErrorText error={error} /></span>}
    </div>
  );
}
