import { useState, type FormEvent } from "react";
import { api, describeError, type RetentionPolicy } from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Result, useLoad } from "../components/Load";
import { ErrorText, Page } from "../components/ui";

const LABEL: Record<string, string> = {
  checkpoints: "Run checkpoints",
  findings: "Retained findings",
  retained_evidence: "Retained evidence",
  exports: "Exports",
  report_versions: "Signed report versions",
  alerts: "Alerts",
  aigov_explanations: "AI governance explanations",
  aigov_exceptions: "AI governance exceptions",
};

function PolicyEditor({ policy, onSaved }: { policy: RetentionPolicy; onSaved: () => void }) {
  const [days, setDays] = useState(policy.days?.toString() ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ReturnType<typeof describeError> | null>(null);
  const inputId = `ret-${policy.object_type}`;

  async function save(value: number | null) {
    setBusy(true);
    setError(null);
    try {
      await api.saveRetention(policy.object_type, value);
      onSaved();
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="inline-form" onSubmit={(e: FormEvent) => { e.preventDefault(); save(Number(days)); }}>
      <label className="sr-only" htmlFor={inputId}>Days to keep {LABEL[policy.object_type] ?? policy.object_type}</label>
      <input id={inputId} type="number" min={1} step={1} required value={days} className="input-days"
             onChange={(e) => setDays(e.target.value)} />
      <span className="muted">days</span>
      <button type="submit" className="button" disabled={busy}>Save</button>
      {policy.days !== null && <button type="button" className="link-button" disabled={busy} onClick={() => save(null)}>Unset</button>}
      {error && <span className="error-text" role="alert"><ErrorText error={error} /></span>}
    </form>
  );
}

export function Retention() {
  const [policies, reload] = useLoad(api.retention);
  const columns: Column<RetentionPolicy>[] = [
    { key: "type", header: "Record type", value: (p) => LABEL[p.object_type] ?? p.object_type },
    { key: "days", header: "Current policy", value: (p) => p.days, numeric: true,
      render: (p) => (p.days === null ? <span className="muted">Not set (site decision)</span> : `${p.days} days`) },
    { key: "edit", header: "Change", value: () => null,
      render: (p) => <PolicyEditor key={`${p.object_type}-${p.days}`} policy={p} onSaved={reload} /> },
  ];
  return (
    <Page title="Retention">
      <p className="lede">
        How long ARGUS keeps what it stores. ARGUS ships no retention periods; each one is a site decision. Until a
        period is set for a record type, no expiry is applied to it. A change applies to records written afterwards;
        existing records keep the expiry they were written with.
      </p>
      <Result load={policies} retry={reload}>
        {(rows) => (
          <DataTable caption="Retention policies" columns={columns} rows={rows} rowKey={(p) => p.object_type}
                     empty={<p>The server reports no record types with a retention policy.</p>} />
        )}
      </Result>
    </Page>
  );
}
