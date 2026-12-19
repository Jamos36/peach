// Cases (17A): the analyst's cases, and per case the owner, members, outcome and reopening, dated notes, findings,
// alerts, evidence references with their state (live, preserved, unresolved), preserved excerpts with integrity
// verification, and preservation requests. Approvers decide preservation requests on their own page.

import { useCallback, useId, useState, type FormEvent, type ReactNode } from "react";
import { Link, useParams } from "react-router";
import { analysis } from "../api/analysis";
import {
  casesApi, OUTCOME_LABEL, type CaseDetail, type CaseReference, type ClosedOutcome, type IntegrityCheck,
  type Outcome, type PreservationRequest, type RequestState, type RetainedEvidence,
} from "../api/cases";
import { api, describeError, type User } from "../api/client";
import type { Column } from "../components/DataTable";
import { DataTable } from "../components/DataTable";
import { Result, useLoad } from "../components/Load";
import { Chip, EmptyState, ErrorText, Page, SetupActions } from "../components/ui";
import { usePublishAssistantContext } from "../assistant/context";
import { CaseReport } from "./CaseReport";
import { formatUtc } from "./investigationForm";
import { eventSummary, SourceJump } from "./timeline/EvidenceDrawer";
import { periodText, refText } from "./timeline/RankedPeriods";

type Failure = ReturnType<typeof describeError>;
const enc = encodeURIComponent;
const CLOSED: ClosedOutcome[] = ["closed_substantiated", "closed_unsubstantiated", "closed_insufficient_evidence", "closed_other"];

function useAction() {
  const [state, setState] = useState<{ busy: boolean; failure?: Failure }>({ busy: false });
  const run = async (fn: () => Promise<unknown>, after: () => void = () => {}) => {
    setState({ busy: true });
    try {
      await fn();
      setState({ busy: false });
      after();
    } catch (err) {
      setState({ busy: false, failure: describeError(err) });
    }
  };
  return [state, run] as const;
}

function Failed({ failure }: { failure?: Failure }) {
  return failure ? <span className="error-text" role="alert"><ErrorText error={failure} /></span> : null;
}

export function OutcomeChip({ outcome }: { outcome: Outcome }) {
  return <Chip tone={outcome === "open" ? "ok" : "off"}>{OUTCOME_LABEL[outcome]}</Chip>;
}

// List -------------------------------------------------------------------------------------------------------

export function CasesList() {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => api.cases(s), []));
  type Row = Awaited<ReturnType<typeof api.cases>>[number];
  const columns: Column<Row>[] = [
    { key: "title", header: "Case", value: (r) => r.title, render: (r) => <Link to={`/cases/${enc(r.case_id)}`}>{r.title}</Link> },
    { key: "outcome", header: "Outcome", value: (r) => r.outcome ?? "open", render: (r) => <OutcomeChip outcome={(r.outcome ?? "open") as Outcome} /> },
    { key: "created", header: "Created (UTC)", value: (r) => r.created_at, render: (r) => <span className="nowrap">{formatUtc(r.created_at)}</span> },
  ];
  return (
    <Page title="Cases">
      <NewCase onCreated={retry} />
      <Result load={load} retry={retry}>
        {(rows) => rows.length === 0 ? (
          <EmptyState title="No cases you are a member of">
            <p>A case groups approved scopes, investigations, retained findings, alerts and explicitly preserved evidence. Only its members can open it.</p>
            <h3>Get ready</h3>
            <SetupActions />
          </EmptyState>
        ) : (
          <DataTable caption="Your cases" columns={columns} rows={rows} rowKey={(r) => r.case_id}
                     initialSort={{ key: "created", dir: "descending" }} filterLabel="Filter cases" empty={<p>No cases.</p>} />
        )}
      </Result>
    </Page>
  );
}

function NewCase({ onCreated }: { onCreated: () => void }) {
  const [title, setTitle] = useState("");
  const [state, run] = useAction();
  const ids = useId();
  function submit(e: FormEvent) {
    e.preventDefault();
    if (title.trim()) run(() => api.createCase(title.trim()), () => { setTitle(""); onCreated(); });
  }
  return (
    <form className="inline-form" onSubmit={submit} aria-label="New case">
      <label htmlFor={`${ids}-title`}>New case title</label>
      <input id={`${ids}-title`} value={title} maxLength={200} onChange={(e) => setTitle(e.target.value)} />
      <button type="submit" className="button" disabled={state.busy || !title.trim()}>Create case</button>
      <Failed failure={state.failure} />
    </form>
  );
}

// Detail -----------------------------------------------------------------------------------------------------

export function CaseDetailPage() {
  const { caseId = "" } = useParams();
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => Promise.all([casesApi.detail(caseId, s), api.me(s)]), [caseId]));
  const [refreshed, setRefreshed] = useState<CaseDetail | null>(null);
  if (load.state === "error") return <Page title="Case"><Result load={load} retry={retry}>{() => null}</Result></Page>;
  return (
    <Result load={load} retry={retry}>
      {([loaded, me]) => {
        const c = refreshed?.case_id === loaded.case_id ? refreshed : loaded;
        return <CaseView c={c} me={me} onChange={setRefreshed} />;
      }}
    </Result>
  );
}

function CaseView({ c, me, onChange }: { c: CaseDetail; me: User; onChange: (c: CaseDetail) => void }) {
  const owner = c.owner_id === me.user_id;
  usePublishAssistantContext({ caseId: c.case_id });
  const writer = me.roles.includes("analyst");
  return (
    <Page title={c.title}>
      <dl className="facts">
        <dt>Case</dt><dd><code>{c.case_id}</code></dd>
        <dt>Owner</dt><dd>{c.owner_name}{owner && " (you)"}</dd>
        <dt>Outcome</dt>
        <dd>
          <OutcomeChip outcome={c.outcome} />
          {c.outcome_at && <span className="chip-note">{formatUtc(c.outcome_at)}</span>}
          {c.outcome_note && <span className="chip-note">{c.outcome_note}</span>}
        </dd>
        <dt>Created</dt><dd>{formatUtc(c.created_at)}</dd>
      </dl>
      {owner && <OutcomeControls c={c} onChange={onChange} />}
      <Section title="Members">
        <Members c={c} owner={owner} onChange={onChange} />
      </Section>
      <Section title="Notes">
        <Notes c={c} writer={writer} onChange={onChange} />
      </Section>
      <Section title="Findings"><CaseFindings caseId={c.case_id} /></Section>
      <Section title="Alerts"><CaseAlerts caseId={c.case_id} /></Section>
      <Evidence c={c} canRequest={writer && c.outcome === "open"} me={me} />
      {writer && <Section title="Report"><CaseReport caseId={c.case_id} writer={writer} /></Section>}
      <Section title="History">
        <ol className="plain-list" aria-label="Case history">
          {c.history.map((h, i) => (
            <li key={i}>
              <span className="chip-note">{formatUtc(h.at)}</span> {h.actor_name}: {historyText(h.kind)}
              {h.subject_name && <> <strong>{h.subject_name}</strong></>}
              {h.detail && <> ({h.detail})</>}
            </li>
          ))}
        </ol>
      </Section>
    </Page>
  );
}

function historyText(kind: CaseDetail["history"][number]["kind"]): string {
  return { created: "created the case", member_added: "added", member_removed: "removed", owner_changed: "made owner",
           closed: "closed the case", reopened: "reopened the case" }[kind];
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  const id = useId();
  return (
    <section aria-labelledby={id} className="case-section">
      <h2 id={id}>{title}</h2>
      {children}
    </section>
  );
}

function OutcomeControls({ c, onChange }: { c: CaseDetail; onChange: (c: CaseDetail) => void }) {
  const [outcome, setOutcome] = useState<ClosedOutcome | "">("");
  const [text, setText] = useState("");
  const [state, run] = useAction();
  const ids = useId();
  const done = (d: unknown) => { setText(""); setOutcome(""); onChange(d as CaseDetail); };
  if (c.outcome !== "open") {
    return (
      <form className="inline-form" aria-label="Reopen case" onSubmit={(e) => {
        e.preventDefault();
        if (text.trim()) run(async () => done(await casesApi.reopen(c.case_id, text.trim())));
      }}>
        <label htmlFor={`${ids}-reason`}>Reason to reopen</label>
        <input id={`${ids}-reason`} value={text} maxLength={2000} onChange={(e) => setText(e.target.value)} />
        <button type="submit" className="button" disabled={state.busy || !text.trim()}>Reopen case</button>
        <Failed failure={state.failure} />
      </form>
    );
  }
  const needsNote = outcome === "closed_other";
  return (
    <form className="inline-form" aria-label="Close case" onSubmit={(e) => {
      e.preventDefault();
      if (outcome && (!needsNote || text.trim())) run(async () => done(await casesApi.close(c.case_id, outcome, text.trim() || null)));
    }}>
      <label htmlFor={`${ids}-outcome`}>Close with outcome</label>
      <select id={`${ids}-outcome`} value={outcome} onChange={(e) => setOutcome(e.target.value as ClosedOutcome | "")}>
        <option value="">Choose an outcome</option>
        {CLOSED.map((o) => <option key={o} value={o}>{OUTCOME_LABEL[o]}</option>)}
      </select>
      <label htmlFor={`${ids}-note`}>{needsNote ? "Note (required)" : "Note"}</label>
      <input id={`${ids}-note`} value={text} maxLength={2000} onChange={(e) => setText(e.target.value)} />
      <button type="submit" className="button" disabled={state.busy || !outcome || (needsNote && !text.trim())}>Close case</button>
      <Failed failure={state.failure} />
    </form>
  );
}

function Members({ c, owner, onChange }: { c: CaseDetail; owner: boolean; onChange: (c: CaseDetail) => void }) {
  const [state, run] = useAction();
  return (
    <>
      <ul className="plain-list" aria-label="Members">
        {c.members.map((m) => (
          <li key={m.user_id}><span className="chip-row">
            <strong>{m.username}</strong>
            {m.owner && <Chip tone="ok">Owner</Chip>}
            <span className="chip-note">{m.roles.join(", ")}</span>
            {owner && !m.owner && (
              <>
                <button type="button" className="link-button" disabled={state.busy}
                        onClick={() => run(async () => onChange(await casesApi.removeMember(c.case_id, m.user_id)))}>
                  Remove {m.username}
                </button>
                {m.roles.includes("analyst") && (
                  <button type="button" className="link-button" disabled={state.busy}
                          onClick={() => run(async () => onChange(await casesApi.transferOwner(c.case_id, m.user_id)))}>
                    Make {m.username} owner
                  </button>
                )}
              </>
            )}
          </span></li>
        ))}
      </ul>
      <Failed failure={state.failure} />
      {owner
        ? <AddMember c={c} onChange={onChange} />
        : <p className="hint">Only the case owner changes membership. Removing a member ends their access to this case at once.</p>}
    </>
  );
}

function AddMember({ c, onChange }: { c: CaseDetail; onChange: (c: CaseDetail) => void }) {
  const key = c.members.map((m) => m.user_id).join(",");
  const [cands] = useLoad(useCallback((s: AbortSignal) => casesApi.candidates(c.case_id, s), [c.case_id, key]));
  const [pick, setPick] = useState("");
  const [state, run] = useAction();
  const ids = useId();
  if (cands.state !== "ok") return null;
  if (cands.value.length === 0) return <p className="hint">Every analyst and alert reviewer account is already a member.</p>;
  return (
    <form className="inline-form" aria-label="Add member" onSubmit={(e) => {
      e.preventDefault();
      if (pick) run(async () => { onChange(await casesApi.addMember(c.case_id, pick)); setPick(""); });
    }}>
      <label htmlFor={`${ids}-user`}>Add member</label>
      <select id={`${ids}-user`} value={pick} onChange={(e) => setPick(e.target.value)}>
        <option value="">Choose an account</option>
        {cands.value.map((u) => <option key={u.user_id} value={u.user_id}>{u.username} ({u.roles.join(", ")})</option>)}
      </select>
      <button type="submit" className="button" disabled={state.busy || !pick}>Add</button>
      <Failed failure={state.failure} />
    </form>
  );
}

function Notes({ c, writer, onChange }: { c: CaseDetail; writer: boolean; onChange: (c: CaseDetail) => void }) {
  const [text, setText] = useState("");
  const [corrects, setCorrects] = useState<number | null>(null);
  const [state, run] = useAction();
  const ids = useId();
  const byId = new Map(c.notes.map((n) => [n.note_id, n]));
  return (
    <>
      {c.notes.length === 0 ? <p className="muted">No notes.</p> : (
        <ol className="plain-list" aria-label="Case notes">
          {c.notes.map((n) => (
            <li key={n.note_id} id={`note-${n.note_id}`}>
              <span className="chip-note">{n.author_name}, {formatUtc(n.created_at)}</span>
              {n.corrects !== null && <span className="chip-note">corrects the note of {formatUtc(byId.get(n.corrects)?.created_at ?? "")}</span>}
              {" "}{n.text}
              {writer && <> <button type="button" className="link-button" onClick={() => setCorrects(n.note_id)}>Correct</button></>}
            </li>
          ))}
        </ol>
      )}
      {writer && (
        <form className="inline-form" aria-label="Add note" onSubmit={(e) => {
          e.preventDefault();
          if (text.trim()) run(async () => { onChange(await casesApi.addNote(c.case_id, text.trim(), corrects)); setText(""); setCorrects(null); });
        }}>
          <label htmlFor={`${ids}-note`}>{corrects !== null ? "Correction" : "Add note"}</label>
          <input id={`${ids}-note`} value={text} maxLength={4000} onChange={(e) => setText(e.target.value)} />
          <button type="submit" className="button" disabled={state.busy || !text.trim()}>{corrects !== null ? "Add correction" : "Add note"}</button>
          {corrects !== null && <button type="button" className="link-button" onClick={() => setCorrects(null)}>Cancel correction</button>}
          <Failed failure={state.failure} />
        </form>
      )}
      <p className="hint">Notes are dated and cannot be edited or deleted; a correction is added as a new note. (Analyst notes on an investigation's timeline are separate and can be edited.)</p>
    </>
  );
}

function CaseFindings({ caseId }: { caseId: string }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => analysis.caseFindings(caseId, s), [caseId]));
  return (
    <Result load={load} retry={retry}>
      {(fs) => fs.length === 0 ? <p className="muted">No retained findings in this case.</p> : (
        <ul className="plain-list" aria-label="Case findings">
          {fs.map((f) => (
            <li key={f.finding.finding_id}>
              <Link to={`/findings/${enc(f.finding.finding_id)}`}>{f.finding.subject_ref ?? "no subject"}, {periodText(f.finding.period)}</Link>{" "}
              <span className="chip-note">{f.finding.disposition.state}, version {f.finding.version}</span>
            </li>
          ))}
        </ul>
      )}
    </Result>
  );
}

function CaseAlerts({ caseId }: { caseId: string }) {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => casesApi.alerts(caseId, s), [caseId]));
  return (
    <Result load={load} retry={retry}>
      {(as) => as.length === 0 ? <p className="muted">No alerts in this case.</p> : (
        <ul className="plain-list" aria-label="Case alerts">
          {as.map((a) => (
            <li key={a.alert_id}>
              <Link to="/alerts">{a.subject_ref ?? "no subject"}, {periodText(a.period)}</Link>{" "}
              <span className="chip-note">{a.status}, {a.mode}</span> {a.reason}
            </li>
          ))}
        </ul>
      )}
    </Result>
  );
}

// Evidence ---------------------------------------------------------------------------------------------------

const STATE_TONE = { live: "ok", preserved: "ok", unresolved: "off" } as const;
const STATE_TEXT = { live: "Live at source", preserved: "Preserved excerpt", unresolved: "Unresolved reference" } as const;

function Evidence({ c, canRequest, me }: { c: CaseDetail; canRequest: boolean; me: User }) {
  const [offset, setOffset] = useState(0);
  const [version, setVersion] = useState(0);
  const bump = () => setVersion((v) => v + 1);
  const [refs, retryRefs] = useLoad(useCallback((s: AbortSignal) => casesApi.references(c.case_id, offset, s), [c.case_id, offset, version]));
  const [kept, retryKept] = useLoad(useCallback((s: AbortSignal) => casesApi.preserved(c.case_id, s), [c.case_id, version]));
  const [reqs, retryReqs] = useLoad(useCallback((s: AbortSignal) => casesApi.requests(c.case_id, s), [c.case_id, version]));
  return (
    <>
      <Section title="Evidence references">
        <p className="hint">
          References of this case's findings and alerts. A live reference is read again at the source now and not stored.
          A preserved reference shows the excerpt an approver authorized. An unresolved reference is kept, but its record
          can no longer be read here.
        </p>
        <Result load={refs} retry={retryRefs}>
          {(page) => page.total === 0 ? <p className="muted">No evidence references in this case.</p> : (
            <>
              <ul className="evidence-list" aria-label="Evidence references">
                {page.items.map((r) => <RefRow key={`${r.job_id}|${r.ref.source_id}|${refText(r.ref)}`} caseId={c.case_id} r={r}
                                               canRequest={canRequest} onRequested={bump} />)}
              </ul>
              <p className="hint">References {page.offset + 1} to {page.offset + page.items.length} of {page.total}.</p>
              <span className="chip-row">
                {offset > 0 && <button type="button" className="link-button" onClick={() => setOffset(Math.max(0, offset - 20))}>Previous</button>}
                {page.offset + page.items.length < page.total &&
                  <button type="button" className="link-button" onClick={() => setOffset(offset + 20)}>Next</button>}
              </span>
            </>
          )}
        </Result>
      </Section>
      <Section title="Preserved evidence">
        <Result load={kept} retry={retryKept}>
          {(items) => items.length === 0 ? <p className="muted">Nothing is preserved in this case. Preservation is never automatic.</p> : (
            <ul className="evidence-list" aria-label="Preserved evidence">
              {items.map((e) => <Preserved key={e.evidence_id} e={e} />)}
            </ul>
          )}
        </Result>
      </Section>
      <Section title="Preservation requests">
        <Result load={reqs} retry={retryReqs}>
          {(rs) => rs.length === 0 ? <p className="muted">No preservation requests.</p> : (
            <ul className="plain-list" aria-label="Preservation requests">
              {rs.map((r) => <RequestRow key={r.request_id} r={r} mine={r.requested_by === me.user_id} onChanged={bump} />)}
            </ul>
          )}
        </Result>
      </Section>
    </>
  );
}

function RefRow({ caseId, r, canRequest, onRequested }: { caseId: string; r: CaseReference; canRequest: boolean; onRequested: () => void }) {
  const [asking, setAsking] = useState(false);
  const [reason, setReason] = useState("");
  const [state, run] = useAction();
  const ids = useId();
  return (
    <li data-reference-state={r.state}>
      <span className="chip-row">
        <code>{r.ref.source_id}</code> <code>{refText(r.ref)}</code>
        <Chip tone={STATE_TONE[r.state]}>{STATE_TEXT[r.state]}</Chip>
        {r.reason && <code>{r.reason}</code>}
        {r.live_until && r.state === "live" && <span className="chip-note">readable until {formatUtc(r.live_until)}</span>}
        <span className="chip-note">cited by {r.cited_by.findings.length} finding(s), {r.cited_by.alerts.length} alert(s)</span>
      </span>
      {r.event && <span className="chip-note">{eventSummary(r.event)}</span>}
      {r.link && <SourceJump link={r.link} />}
      {r.preserved && <span className="chip-note">SHA-256 <code>{r.preserved.sha256}</code></span>}
      {r.pending_request && <span className="chip-note">preservation requested, awaiting an approver</span>}
      {canRequest && r.state === "live" && !r.pending_request && (
        asking ? (
          <form className="inline-form" aria-label="Request preservation" onSubmit={(e) => {
            e.preventDefault();
            if (reason.trim()) run(() => casesApi.requestPreservation(caseId, r.job_id, r.ref, reason.trim()), () => { setAsking(false); onRequested(); });
          }}>
            <label htmlFor={`${ids}-reason`}>Reason to preserve</label>
            <input id={`${ids}-reason`} value={reason} maxLength={2000} onChange={(e) => setReason(e.target.value)} />
            <button type="submit" className="button" disabled={state.busy || !reason.trim()}>Send request</button>
            <button type="button" className="link-button" onClick={() => setAsking(false)}>Cancel</button>
            <Failed failure={state.failure} />
          </form>
        ) : <button type="button" className="link-button" onClick={() => setAsking(true)}>Request preservation</button>
      )}
    </li>
  );
}

function Preserved({ e }: { e: RetainedEvidence }) {
  const [check, setCheck] = useState<IntegrityCheck>(e.integrity);
  const [state, run] = useAction();
  const fields = e.body && typeof e.body.fields === "object" && e.body.fields !== null ? e.body.fields as Record<string, unknown> : null;
  const ref = e.body?.ref as { source_id?: string; raw_locator?: string | null; source_event_id?: string | null } | undefined;
  return (
    <li data-evidence-id={e.evidence_id}>
      <span className="chip-row">
        <Chip tone="ok">{e.kind === "excerpt/1" ? "Preserved excerpt" : e.kind === "summary/1" ? "Retained summary" : e.kind}</Chip>
        {ref?.source_id && <><code>{ref.source_id}</code> <code>{ref.raw_locator ?? ref.source_event_id ?? ""}</code></>}
        <Chip tone={check.intact ? "ok" : "danger"}>{check.intact ? "Integrity verified" : "Integrity mismatch"}</Chip>
        <button type="button" className="link-button" disabled={state.busy}
                onClick={() => run(async () => setCheck(await casesApi.verify(e.evidence_id)))}>Verify again</button>
      </span>
      <dl className="facts">
        <dt>Requested by</dt><dd>{e.retained_by_name}, {formatUtc(e.retained_at)}</dd>
        {e.authorized_by_name && <><dt>Authorized by</dt><dd>{e.authorized_by_name}</dd></>}
        <dt>Reason</dt><dd>{e.reason}</dd>
        <dt>SHA-256</dt><dd><code>{e.sha256 ?? "not recorded"}</code></dd>
        {!check.intact && <><dt>Recomputed</dt><dd><code>{check.computed_sha256}</code></dd></>}
        {typeof e.body?.mapping_version === "string" && <><dt>Mapping version</dt><dd><code>{e.body.mapping_version}</code></dd></>}
        <dt>Expires</dt><dd>{e.expires_at ? formatUtc(e.expires_at) : "no expiry set by the site"}</dd>
      </dl>
      {fields && (
        <dl className="facts" aria-label="Excerpt fields">
          {Object.entries(fields).filter(([, v]) => v !== null && v !== undefined).map(([k, v]) => (
            <FieldRow key={k} k={k} v={String(v)} />
          ))}
        </dl>
      )}
      <Failed failure={state.failure} />
    </li>
  );
}

function FieldRow({ k, v }: { k: string; v: string }) {
  return <><dt>{k.replace(/_/g, " ")}</dt><dd><code>{v}</code></dd></>;
}

const REQUEST_TEXT: Record<RequestState, string> = {
  pending: "Awaiting an approver", authorizing: "Being preserved", preserved: "Preserved", refused: "Refused", failed: "Failed", withdrawn: "Withdrawn",
};

function RequestRow({ r, mine, onChanged }: { r: PreservationRequest; mine: boolean; onChanged: () => void }) {
  const [state, run] = useAction();
  return (
    <li>
      <span className="chip-row">
        <Chip tone={r.state === "preserved" ? "ok" : r.state === "pending" ? "warn" : "off"}>{REQUEST_TEXT[r.state]}</Chip>
        <code>{r.ref.source_id}</code> <code>{refText(r.ref)}</code>
        <span className="chip-note">by {r.requested_by_name}, {formatUtc(r.requested_at)}</span>
        {r.decided_by_name && <span className="chip-note">decided by {r.decided_by_name}</span>}
        {r.failure_code && <code>{r.failure_code}</code>}
        {mine && r.state === "pending" && (
          <button type="button" className="link-button" disabled={state.busy} onClick={() => run(() => casesApi.withdraw(r.request_id), onChanged)}>Withdraw</button>
        )}
      </span>
      {" "}{r.reason}{r.decision_note && <> (decision: {r.decision_note})</>}
      <Failed failure={state.failure} />
    </li>
  );
}

// Approver queue ---------------------------------------------------------------------------------------------

export function PreservationQueue() {
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => casesApi.pending(s), []));
  return (
    <Page title="Preservation requests">
      <p className="hint">
        Analysts ask to preserve a referenced record with a reason. Authorizing reads the record once under the requester's
        case access and stores a bounded excerpt with secrets removed and a SHA-256. You see the reference and reason, not the record.
      </p>
      <Result load={load} retry={retry}>
        {(rs) => rs.length === 0 ? (
          <EmptyState title="No requests awaiting your decision">
            <p>Requests you made yourself are never shown here: a request needs a different approver.</p>
          </EmptyState>
        ) : (
          <ul className="plain-list" aria-label="Pending preservation requests">
            {rs.map((r) => <Decide key={r.request_id} r={r} onDone={retry} />)}
          </ul>
        )}
      </Result>
    </Page>
  );
}

function Decide({ r, onDone }: { r: PreservationRequest; onDone: () => void }) {
  const [note, setNote] = useState("");
  const [result, setResult] = useState<PreservationRequest | null>(null);
  const [state, run] = useAction();
  const ids = useId();
  return (
    <li>
      <span className="chip-row">
        <code>{r.ref.source_id}</code> <code>{refText(r.ref)}</code>
        <span className="chip-note">case <code>{r.case_id}</code></span>
        <span className="chip-note">by {r.requested_by_name}, {formatUtc(r.requested_at)}</span>
      </span>
      <p>{r.reason}</p>
      <form className="inline-form" aria-label={`Decide request ${r.request_id}`} onSubmit={(e) => e.preventDefault()}>
        <label htmlFor={`${ids}-note`}>Decision note</label>
        <input id={`${ids}-note`} value={note} maxLength={2000} onChange={(e) => setNote(e.target.value)} />
        <button type="button" className="button button-primary" disabled={state.busy}
                onClick={() => run(async () => setResult(await casesApi.authorize(r.request_id, note.trim() || null)))}>Authorize</button>
        <button type="button" className="button" disabled={state.busy || !note.trim()}
                onClick={() => run(async () => setResult(await casesApi.refuse(r.request_id, note.trim())), onDone)}>Refuse</button>
        <Failed failure={state.failure} />
      </form>
      {result && (
        <p role="status">
          {result.state === "preserved" ? "Preserved." : result.state === "failed" ? <>Not preserved: <code>{result.failure_code}</code></> : REQUEST_TEXT[result.state]}
          {" "}<button type="button" className="link-button" onClick={onDone}>Refresh the list</button>
        </p>
      )}
    </li>
  );
}
