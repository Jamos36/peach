// Approver actions on a rule (15B shadow approval, 15C limited rollout approval, activation, deactivation and
// rollback) and on a workflow revision. Shown only to holders of rules.approve / rules.rollout and never offered on
// a revision the signed-in user authored. Every approval binds the exact revision hash; the server re-checks the
// author, the hash and the D-020 evidence and its refusals are shown with their codes. Nothing here creates an alert.

import { useCallback, useId, useState, type FormEvent, type ReactNode } from "react";
import { describeError } from "../../api/client";
import { rollout, type Activation } from "../../api/rollout";
import { rules, type Revision, type WorkflowRevision } from "../../api/rules";
import { useCan, useUser } from "../../auth";
import { Result, useLoad } from "../../components/Load";
import { ErrorText } from "../../components/ui";

type Failure = ReturnType<typeof describeError>;

function useAction() {
  const [state, setState] = useState<{ busy: boolean; failure?: Failure; done?: string }>({ busy: false });
  const run = (fn: () => Promise<unknown>, done: string, after?: () => void) => {
    setState({ busy: true });
    fn().then(() => { setState({ busy: false, done }); after?.(); },
              (err: unknown) => setState({ busy: false, failure: describeError(err) }));
  };
  return [state, run] as const;
}

function Outcome({ state }: { state: { failure?: Failure; done?: string } }) {
  if (state.failure) return <p className="error-text" role="alert"><ErrorText error={state.failure} /></p>;
  if (state.done) return <p className="notice" role="status">{state.done}</p>;
  return null;
}

/** A revision with a live limited rollout approval can be activated (its state stays approved_for_shadow). */
export const rolloutApproved = (r: Revision) =>
  r.state !== "superseded" && r.approvals.some((a) => a.level === "limited_rollout" && a.revoked_at === null);

const list = (text: string) => text.split(/[\s,]+/).map((x) => x.trim()).filter(Boolean);

export function RuleApproverActions({ revisions, replayIds, onChanged }: {
  revisions: Revision[]; replayIds: string[]; onChanged: () => void;
}) {
  const canApprove = useCan("rules.approve");
  const canRollout = useCan("rules.rollout");
  const me = useUser()?.user_id ?? null;
  if (!canApprove && !canRollout) return null;
  const ruleId = revisions[0]!.rule_id;
  const mine = (r: Revision) => me !== null && r.author === me;
  const proposed = revisions.filter((r) => r.state === "proposed");
  const shadowed = revisions.filter((r) => r.state === "approved_for_shadow" && !rolloutApproved(r));
  return (
    <section className="panel approver-actions" aria-labelledby="rule-approver-h">
      <h2 id="rule-approver-h">Approver actions</h2>
      <p className="hint">
        Each approval binds the exact revision hash shown; editing the rule makes a new revision that needs a fresh
        approval. You cannot approve a revision you authored. Nothing here creates or publishes an alert.
      </p>
      {canApprove && (
        <>
          {[...proposed, ...shadowed].filter(mine).map((r) => (
            <p key={`own-${r.revision}`} className="muted">You authored revision {r.revision}; another approver must decide it.</p>
          ))}
          {proposed.filter((r) => !mine(r)).map((r) => <ShadowApproval key={r.revision} r={r} onChanged={onChanged} />)}
          {shadowed.filter((r) => !mine(r)).map((r) => <RolloutApproval key={r.revision} r={r} replayIds={replayIds} onChanged={onChanged} />)}
          {proposed.length + shadowed.length === 0 && <p className="muted">No revision is waiting for a shadow or limited rollout approval.</p>}
        </>
      )}
      {canRollout && <ActivationControls ruleId={ruleId} revisions={revisions} onChanged={onChanged} />}
    </section>
  );
}

function ShadowApproval({ r, onChanged }: { r: Revision; onChanged: () => void }) {
  const [state, run] = useAction();
  return (
    <div className="form-actions">
      <span className="chip-note">Revision {r.revision} is proposed for review. <code title={r.content_hash}>{r.content_hash.replace(/^sha256:/, "").slice(0, 12)}</code></span>
      <button type="button" className="button" disabled={state.busy}
              onClick={() => run(() => rules.approveShadow(r.rule_id, r.revision, r.content_hash), `Revision ${r.revision} approved for shadow evaluation.`, onChanged)}>
        Approve revision {r.revision} for shadow
      </button>
      <Outcome state={state} />
    </div>
  );
}

function Field({ id, label, hint, children }: { id: string; label: string; hint?: string; children: ReactNode }) {
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      {children}
      {hint && <span id={`${id}-hint`} className="hint">{hint}</span>}
    </div>
  );
}

function RolloutApproval({ r, replayIds, onChanged }: { r: Revision; replayIds: string[]; onChanged: () => void }) {
  const id = useId();
  const [hashValue, setHash] = useState(r.content_hash);
  const [replay, setReplay] = useState("");
  const [cases, setCases] = useState("");
  const [subjects, setSubjects] = useState("");
  const [max, setMax] = useState("");
  const [evaluation, setEvaluation] = useState("");
  const [state, run] = useAction();
  const maxN = Number(max);
  const ready = hashValue.trim() !== "" && replay.trim() !== "" && list(cases).length > 0 && Number.isInteger(maxN) && maxN >= 1;
  function submit(e: FormEvent) {
    e.preventDefault();
    if (!ready) return;
    run(() => rollout.approveRollout(r.rule_id, r.revision, {
      revision_hash: hashValue.trim(), replay_id: replay.trim(),
      scope: { case_ids: list(cases), subject_refs: list(subjects), max_alerts_per_day: maxN },
      ...(evaluation.trim() ? { evaluation_ref: evaluation.trim() } : {}),
    }), `Revision ${r.revision} approved for limited rollout. An approver can now activate it.`, onChanged);
  }
  return (
    <form className="form" aria-label={`Approve revision ${r.revision} for limited rollout`} onSubmit={submit}>
      <h3>Limited rollout of revision {r.revision}</h3>
      <p className="hint">
        Needs this shadow-approved revision with at least one shadow run, an unexpired replay whose forecast fits the
        maximum below, the cases the rule may alert in and a daily maximum. The server checks each condition.
      </p>
      <div className="form-grid">
        <Field id={`${id}-hash`} label="Reviewed hash">
          <input id={`${id}-hash`} value={hashValue} spellCheck={false} onChange={(e) => setHash(e.target.value)} />
        </Field>
        <Field id={`${id}-replay`} label="Replay id" hint={replayIds.length ? "Replays you ran on this page are suggested." : "From a replay of this revision."}>
          <input id={`${id}-replay`} value={replay} spellCheck={false} list={`${id}-replays`} aria-describedby={`${id}-replay-hint`}
                 onChange={(e) => setReplay(e.target.value)} />
          <datalist id={`${id}-replays`}>{replayIds.map((x) => <option key={x} value={x} />)}</datalist>
        </Field>
        <Field id={`${id}-cases`} label="Case ids (limited scope)" hint="Comma-separated.">
          <input id={`${id}-cases`} value={cases} spellCheck={false} aria-describedby={`${id}-cases-hint`} onChange={(e) => setCases(e.target.value)} />
        </Field>
        <Field id={`${id}-subjects`} label="Subject refs (optional)" hint="Empty: every subject of those cases' runs.">
          <input id={`${id}-subjects`} value={subjects} spellCheck={false} aria-describedby={`${id}-subjects-hint`} onChange={(e) => setSubjects(e.target.value)} />
        </Field>
        <Field id={`${id}-max`} label="Maximum alerts per day">
          <input id={`${id}-max`} inputMode="numeric" value={max} onChange={(e) => setMax(e.target.value)} />
        </Field>
        <Field id={`${id}-eval`} label="Evaluation reference (optional, 18B)">
          <input id={`${id}-eval`} value={evaluation} spellCheck={false} onChange={(e) => setEvaluation(e.target.value)} />
        </Field>
      </div>
      <div className="form-actions">
        <button type="submit" className="button button-primary" disabled={!ready || state.busy}>Approve for limited rollout</button>
      </div>
      <Outcome state={state} />
    </form>
  );
}

function ActivationControls({ ruleId, revisions, onChanged }: { ruleId: string; revisions: Revision[]; onChanged: () => void }) {
  const id = useId();
  const [detail, reload] = useLoad(useCallback((s: AbortSignal) => rollout.detail(ruleId, s), [ruleId]));
  const [ceiling, setCeiling] = useState("");
  const [reason, setReason] = useState("");
  const [state, run] = useAction();
  const after = () => { reload(); onChanged(); };
  const approved = revisions.filter(rolloutApproved);
  return (
    <div className="activation">
      <h3>Activation</h3>
      <Result load={detail} retry={reload}>
        {(d) => {
          const current: Activation | undefined = d.activations.filter((a) => a.state !== "deactivated" && a.ended_at === null).at(-1);
          const earlier = [...new Set(d.activations.map((a) => a.revision))].filter((n) => n !== current?.revision);
          const n = Number(ceiling);
          return (
            <>
              <p>{current ? `Revision ${current.revision} is ${current.state} (daily ceiling ${current.daily_ceiling}).` : "No revision of this rule is active."}</p>
              {approved.length > 0 && (
                <div className="inline-form">
                  <label htmlFor={`${id}-ceil`}>Daily ceiling (optional; default the approved maximum)</label>
                  <input id={`${id}-ceil`} inputMode="numeric" value={ceiling} onChange={(e) => setCeiling(e.target.value)} />
                  {approved.filter((r) => r.revision !== current?.revision).map((r) => (
                    <button key={r.revision} type="button" className="button" disabled={state.busy || (ceiling !== "" && !(Number.isInteger(n) && n >= 1))}
                            onClick={() => run(() => rollout.activate(ruleId, r.revision, ceiling ? n : undefined), `Revision ${r.revision} activated.`, after)}>
                      Activate revision {r.revision}
                    </button>
                  ))}
                </div>
              )}
              {earlier.length > 0 && (
                <div className="form-actions">
                  {earlier.map((rv) => (
                    <button key={rv} type="button" className="button" disabled={state.busy}
                            onClick={() => run(() => rollout.rollback(ruleId, rv), `Rolled back to revision ${rv}.`, after)}>
                      Roll back to revision {rv}
                    </button>
                  ))}
                </div>
              )}
              {current && (
                <form className="inline-form" onSubmit={(e) => { e.preventDefault(); run(() => rollout.deactivate(ruleId, reason.trim() || undefined), "Deactivated. Alerts already created stay.", after); }}>
                  <label htmlFor={`${id}-reason`}>Reason to deactivate (optional)</label>
                  <input id={`${id}-reason`} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} />
                  <button type="submit" className="button" disabled={state.busy}>Deactivate</button>
                </form>
              )}
            </>
          );
        }}
      </Result>
      <Outcome state={state} />
    </div>
  );
}

export function WorkflowApproval({ revisions, onChanged }: { revisions: WorkflowRevision[]; onChanged: () => void }) {
  const canApprove = useCan("rules.approve");
  const me = useUser()?.user_id ?? null;
  const [state, run] = useAction();
  const latest = revisions.at(-1);
  if (!canApprove || !latest || latest.state !== "proposed") return null;
  if (me !== null && latest.author === me)
    return <p className="muted">You authored revision {latest.revision}; another approver must decide it.</p>;
  return (
    <div className="form-actions">
      <span className="chip-note">Approval binds the hash <code title={latest.content_hash}>{latest.content_hash.replace(/^sha256:/, "").slice(0, 12)}</code>; the server validates the definition again.</span>
      <button type="button" className="button" disabled={state.busy}
              onClick={() => run(() => rules.approveWorkflow(latest.workflow_id, latest.revision, latest.content_hash), `Revision ${latest.revision} approved.`, onChanged)}>
        Approve revision {latest.revision}
      </button>
      <Outcome state={state} />
    </div>
  );
}
