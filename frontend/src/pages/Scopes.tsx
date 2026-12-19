// Approver queue for scope requests (21B). A scope names the subjects, sources and UTC days a review may query.
// The approver sees the request metadata only (opaque ids, interval, purpose), never records. The server refuses
// self-approval and expired or already approved scopes; the refusal is stated in words with its code.
import { useCallback, useState } from "react";
import { api, describeError, type Scope } from "../api/client";
import { Result, useLoad } from "../components/Load";
import { useUserNames } from "../components/UserName";
import { EmptyState, ErrorText, Page } from "../components/ui";
import { formatUtc } from "./investigationForm";

const REFUSAL: Record<string, string> = {
  self_approval: "You requested this scope; a different approver must approve it.",
  scope_expired: "This scope expired before it was approved; the analyst must request it again.",
  already_approved: "Another approver has already approved this scope.",
};

export function PendingScopes() {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => api.pendingScopes(s), []));
  return (
    <Page title="Pending scopes">
      <p className="hint">
        Analysts request a scope: the exact subjects, sources and UTC days a review may query. Approving lets runs of that
        case query only what it names, until it expires. You see the request, never the records. Requests you made
        yourself are not shown here.
      </p>
      <Result load={load} retry={retry}>
        {(scopes) => scopes.length === 0 ? (
          <EmptyState title="No scopes awaiting your decision">
            <p>A scope request needs an approver other than the person who requested it.</p>
          </EmptyState>
        ) : (
          <div className="stack">{scopes.map((s) => <PendingScope key={s.scope_id} scope={s} />)}</div>
        )}
      </Result>
    </Page>
  );
}

function PendingScope({ scope: s }: { scope: Scope }) {
  const [state, setState] = useState<{ busy: boolean; done?: Scope; failure?: ReturnType<typeof describeError> }>({ busy: false });
  async function approve() {
    setState({ busy: true });
    try {
      setState({ busy: false, done: await api.approveScope(s.case_id, s.scope_id) });
    } catch (err) {
      setState({ busy: false, failure: describeError(err) });
    }
  }
  const name = useUserNames([s.requested_by]);
  return (
    <article className="panel" aria-label={`Scope ${s.scope_id}`}>
      <dl className="facts">
        <dt>Scope</dt><dd><code>{s.scope_id}</code> in case <code>{s.case_id}</code></dd>
        <dt>Requested by</dt><dd><span>{name(s.requested_by)}</span>, {formatUtc(s.requested_at)}</dd>
        <dt>Reason</dt><dd>{s.purpose}</dd>
        <dt>Subjects ({s.subject_ids.length})</dt><dd className="chip-row">{s.subject_ids.map((x) => <code key={x}>{x}</code>)}</dd>
        <dt>Sources</dt><dd className="chip-row">{s.source_ids.map((x) => <code key={x}>{x}</code>)}</dd>
        <dt>Interval</dt><dd>{formatUtc(s.interval.start)} up to {formatUtc(s.interval.end)} (exclusive)</dd>
        <dt>Valid until</dt><dd>{formatUtc(s.valid_until)}</dd>
      </dl>
      {state.done ? (
        <p className="notice" role="status">Approved. Runs of this case can now query exactly this scope.</p>
      ) : (
        <div className="form-actions">
          <button type="button" className="button button-primary" disabled={state.busy} onClick={approve}
                  aria-label={`Approve scope ${s.scope_id}`}>
            {state.busy ? "Approving…" : "Approve"}
          </button>
        </div>
      )}
      {state.failure && (
        <p className="error-text" role="alert">
          {REFUSAL[state.failure.code] ? <>{REFUSAL[state.failure.code]} <code>{state.failure.code}</code></> : <ErrorText error={state.failure} />}
        </p>
      )}
    </article>
  );
}
