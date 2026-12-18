// "Raise alert" (15A): an analyst's explicit manual alert from a finding or from events selected in the evidence
// drawer. Test mode is the default and stays a local draft with no external effect. Production is offered only
// when the server reports it authorized for the deployment; the server checks it again (and refuses test runs).

import { useCan } from "../auth";
import { useCallback, useId, useState, type FormEvent } from "react";
import { Link } from "react-router";
import { alertsApi, type Alert, type AlertMode, type NewAlert } from "../api/alerts";
import type { EventRef } from "../api/analysis";
import { describeError, type Interval } from "../api/client";
import { useLoad } from "../components/Load";
import { ErrorText } from "../components/ui";
import { isAvailable, useModules } from "../modules";
import { refText } from "./timeline/RankedPeriods";

export type AlertBasis =
  | { kind: "finding"; findingId: string; version: number }
  | { kind: "run"; jobId: string; period?: Interval };

/** Hidden entirely when the alerts module is not available on this server. */
export function RaiseAlert(props: { basis: AlertBasis; refs: EventRef[]; label: string }) {
  const canRaise = useCan("alerts.create"); // 21B: hidden from roles that cannot raise alerts
  if (!isAvailable(useModules(), "alerts") || !canRaise) return null;
  return <RaiseAlertForm {...props} />;
}

function RaiseAlertForm({ basis, refs, label }: { basis: AlertBasis; refs: EventRef[]; label: string }) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [mode, setMode] = useState<AlertMode>("test");
  const [error, setError] = useState<string | null>(null);
  const [state, setState] = useState<{ busy: boolean; saved?: Alert; failure?: ReturnType<typeof describeError> }>({ busy: false });
  const [publication] = useLoad(useCallback((s: AbortSignal) => alertsApi.publication(s), []));
  const productionEnabled = publication.state === "ok" && publication.value.production_enabled;
  const ids = useId();

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!reason.trim()) return setError("Give the reason for raising this alert.");
    if (basis.kind === "run" && refs.length === 0) return setError("Select at least one event above.");
    setError(null);
    setState({ busy: true });
    const common = { reason: reason.trim(), mode, ...(refs.length ? { evidence: refs } : {}) };
    const body: NewAlert = basis.kind === "finding"
      ? { ...common, finding_id: basis.findingId, finding_version: basis.version }
      : { ...common, job_id: basis.jobId, ...(basis.period ? { period: basis.period } : {}) };
    try {
      setState({ busy: false, saved: await alertsApi.create(body) });
    } catch (err) {
      setState({ busy: false, failure: describeError(err) });
    }
  }

  if (state.saved)
    return (
      <p className="notice" role="status">
        {state.saved.mode === "test" ? "Alert saved as a local test draft; nothing was sent anywhere." : "Production alert raised."}{" "}
        <Link to="/alerts">Open the alert queue</Link>
      </p>
    );
  if (!open)
    return (
      <div className="form-actions">
        <button type="button" className="button" onClick={() => setOpen(true)}>Raise alert</button>
      </div>
    );
  return (
    <form className="form keep-form" onSubmit={submit} noValidate aria-labelledby={`${ids}-h`}>
      <h3 id={`${ids}-h`}>Raise alert: {label}</h3>
      <div className="field">
        <label htmlFor={`${ids}-reason`}>Reason (required)</label>
        <textarea id={`${ids}-reason`} rows={3} value={reason} maxLength={2000} onChange={(e) => setReason(e.target.value)}
                  aria-invalid={error ? true : undefined} aria-describedby={error ? `${ids}-err` : undefined} />
      </div>
      <p className="hint">Evidence: {refs.length === 0 ? (basis.kind === "finding" ? "all references of the finding" : "none selected") : refs.map(refText).join(", ")}.</p>
      <fieldset className="field">
        <legend>Mode</legend>
        <label className="check">
          <input type="radio" name={`${ids}-mode`} checked={mode === "test"} onChange={() => setMode("test")} />
          Test: local draft, no notification, publication or production case
        </label>
        <label className="check">
          <input type="radio" name={`${ids}-mode`} checked={mode === "production"} disabled={!productionEnabled}
                 aria-describedby={`${ids}-prod`} onChange={() => setMode("production")} />
          Production
        </label>
        <span id={`${ids}-prod`} className="hint">
          {productionEnabled ? "Production needs a non-test run; the server refuses it otherwise."
            : "Production alerts are off for this deployment until the owner authorizes them."}
        </span>
      </fieldset>
      {error && <p id={`${ids}-err`} className="field-error" role="alert">{error}</p>}
      <div className="form-actions">
        <button type="submit" className="button button-primary" disabled={state.busy}>{state.busy ? "Saving…" : "Raise alert"}</button>
        <button type="button" className="button" onClick={() => setOpen(false)}>Cancel</button>
      </div>
      {state.failure && <p className="error-text" role="alert"><ErrorText error={state.failure} /></p>}
    </form>
  );
}
