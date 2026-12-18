// Limited rollout status (15C): production state, global pause and ceiling, each activated rule's state, ceiling,
// created and suppressed counts, and open operational warnings. Pausing is open to every holder of rules.pause;
// resuming needs an approver (the server decides and answers 403 otherwise). Nothing here creates an alert.

import { useCallback, useId, useState, type FormEvent } from "react";
import { describeError } from "../../api/client";
import { rollout, type RolloutOverview, type RuleRollout } from "../../api/rollout";
import { DataTable, type Column } from "../../components/DataTable";
import { useLoad } from "../../components/Load";
import { Chip, ErrorText, formatTime } from "../../components/ui";
import { useCan } from "../../auth";

const REASON: Record<string, string> = {
  test_run: "test run", production_disabled: "production off", global_paused: "all paused", paused: "rule paused",
  out_of_scope: "out of scope", global_ceiling_unset: "global ceiling unset", rule_ceiling: "rule ceiling",
  global_ceiling: "global ceiling", refused: "refused by a gate", duplicate: "duplicate", cooled: "cooldown",
};

function Suppressed({ counts }: { counts: Record<string, number> }) {
  const entries = Object.entries(counts).filter(([, n]) => n > 0);
  if (entries.length === 0) return <>0</>;
  return <>{entries.map(([k, n]) => `${REASON[k] ?? k} ${n}`).join(", ")}</>;
}

export function RolloutPanel() {
  const id = useId();
  const fetch = useCallback((s: AbortSignal) => rollout.overview(s), []);
  const [load, reload] = useLoad(fetch);
  const [error, setError] = useState<ReturnType<typeof describeError> | null>(null);
  const [reason, setReason] = useState("");
  const canResume = useCan("rules.rollout"); // resuming needs an approver; pausing is open to rules.pause holders
  const act = (p: Promise<unknown>) => {
    setError(null);
    p.then(reload, (e: unknown) => setError(describeError(e)));
  };
  if (load.state === "loading") return null;
  if (load.state === "error") {
    return (
      <section aria-labelledby={id}>
        <h2 id={id}>Limited rollout</h2>
        <p className="muted">Rollout status is not available here (<ErrorText error={describeError(load.error)} />).</p>
      </section>
    );
  }
  const o: RolloutOverview = load.value;
  const pauseAll = (e: FormEvent) => {
    e.preventDefault();
    if (reason.trim()) act(rollout.pauseAll(reason.trim()).then(() => setReason("")));
  };
  const cols: Column<RuleRollout>[] = [
    { key: "name", header: "Rule", value: (r) => r.name },
    { key: "rev", header: "Revision", value: (r) => r.activation.revision, numeric: true },
    { key: "state", header: "State", value: (r) => r.activation.state,
      render: (r) => r.activation.state === "active" ? <Chip tone="ok">Active</Chip>
        : <Chip tone="warn" title={r.activation.pause_reason ?? undefined}>
            Paused{r.activation.paused_by === null ? " automatically" : ""}
          </Chip> },
    { key: "ceiling", header: "Daily ceiling", value: (r) => r.activation.daily_ceiling, numeric: true },
    { key: "created", header: "Created today", value: (r) => r.created_today, numeric: true },
    { key: "sup", header: "Suppressed today", value: (r) => r.suppressed_total,
      render: (r) => <Suppressed counts={r.suppressed_today} /> },
    { key: "total", header: "Suppressed total", value: (r) => r.suppressed_total, numeric: true },
    { key: "act", header: "Action", value: () => "",
      render: (r) => r.activation.state === "active"
        ? <button type="button" className="button" onClick={() => act(rollout.pause(r.rule_id, "paused from the rules page"))}>Pause</button>
        : canResume ? <button type="button" className="button" onClick={() => act(rollout.resume(r.rule_id))}>Resume</button>
        : <span className="muted">An approver resumes</span> },
  ];
  return (
    <section aria-labelledby={id} className="rollout-panel">
      <h2 id={id}>Limited rollout</h2>
      <p>
        Production publication is <strong>{o.production_enabled ? "authorized" : "off"}</strong> for this deployment.
        {" "}Global ceiling: {o.global_ceiling === null ? "not set (no rule alert is created)" : `${o.global_ceiling} rule alerts per day`}
        {" "}· created today: {o.created_today}.
        {!o.production_enabled && " Matches of activated rules are counted as suppressed; none is queued."}
      </p>
      {o.global_control.paused ? (
        <p role="status">
          <Chip tone="warn">All rule publishers paused</Chip>{" "}
          {o.global_control.reason ?? ""}{" "}
          {canResume ? <button type="button" className="button" onClick={() => act(rollout.resumeAll())}>Resume all</button>
            : <span className="muted">An approver resumes all rule publishers.</span>}
        </p>
      ) : (
        <form className="form inline-form" onSubmit={pauseAll}>
          <label htmlFor={`${id}-reason`}>Reason to pause all rule publishers</label>
          <input id={`${id}-reason`} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} />
          <button type="submit" className="button" disabled={!reason.trim()}>Pause all</button>
        </form>
      )}
      {error && <p className="error-text" role="alert"><ErrorText error={error} /></p>}
      <DataTable caption="Activated rules" columns={cols} rows={o.rules} rowKey={(r) => r.rule_id}
                 empty={<p>No rule revision is activated. Activation needs an approver's limited rollout approval.</p>} />
      {o.warnings.length > 0 && (
        <>
          <h3>Operational warnings</h3>
          <ul className="warnings">
            {o.warnings.map((w) => (
              <li key={w.warning_id}>
                <code className="error-code">{w.code}</code>{" "}
                {Object.entries(w.detail).map(([k, v]) => `${k} ${v ?? "unknown"}`).join(", ")}{" "}
                <span className="muted">{formatTime(w.created_at)}</span>{" "}
                <button type="button" className="link-button" onClick={() => act(rollout.acknowledge(w.warning_id))}>
                  Acknowledge
                </button>
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
