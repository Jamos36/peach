import { useCan } from "../auth";
import { useEffect, type ReactNode } from "react";
import { Link } from "react-router";
import type { Check, CheckCode, Connection, ModuleStatus, SecretState } from "../api/client";
import { investigationBlocker, sourceModules, STATUS_LABEL, useModules } from "../modules";
import { Icon } from "./Icon";

export function Page({ title, actions, children }: { title: string; actions?: ReactNode; children: ReactNode }) {
  useEffect(() => {
    document.title = `${title} · ARGUS`;
  }, [title]);
  return (
    <>
      <div className="page-header">
        <h1 tabIndex={-1}>{title}</h1>
        {actions}
      </div>
      {children}
    </>
  );
}

export function StatusBadge({ status }: { status: ModuleStatus | "unknown" }) {
  return <span className={`badge badge-${status}`}>{status === "unknown" ? "Not reported" : STATUS_LABEL[status]}</span>;
}

/** The New Investigation action. Disabled, with the reason and a fix, when the server reports a blocker. */
export function NewInvestigationAction() {
  const blocker = investigationBlocker(useModules());
  const canLaunch = useCan("investigations.write");
  if (!blocker && !canLaunch) return null; // 21B: nothing to offer a role that cannot launch
  if (!blocker)
    return (
      <Link className="button button-primary" to="/investigations/new">
        <Icon name="plus" /> New Investigation
      </Link>
    );
  return (
    <span className="action-blocked">
      <button type="button" className="button button-primary" aria-disabled="true" aria-describedby="new-inv-why"
              onClick={(e) => e.preventDefault()}>
        <Icon name="plus" /> New Investigation
      </button>
      <span id="new-inv-why" className="action-reason">
        {blocker} <Link to="/setup/sources">Configure a source</Link>
      </span>
    </span>
  );
}

/** Real next steps derived from what the server reports. Never shows counts. */
export function SetupActions() {
  const data = useModules();
  const sourcesReady = sourceModules(data).some((m) => m.status === "available");
  return (
    <ol className="setup-steps">
      <li data-done={sourcesReady}>
        <Link to="/setup/sources">Configure a source</Link>
        <span>{sourcesReady ? "A source module is available." : "No source is available. Investigations need at least one authorized source."}</span>
      </li>
      <li data-done={data.unavailable_analyses.length === 0}>
        <Link to="/settings/modules">Enable modules</Link>
        <span>
          {data.unavailable_analyses.length === 0
            ? "Every analysis the server knows is available."
            : `Unavailable analyses: ${data.unavailable_analyses.join(", ")}.`}
        </span>
      </li>
      <li>
        <Link to="/diagnostics">Check diagnostics</Link>
        <span>Server health, version and capabilities.</span>
      </li>
    </ol>
  );
}

export function EmptyState({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="empty-state" aria-labelledby="empty-title">
      <h2 id="empty-title">{title}</h2>
      {children}
    </section>
  );
}

/** A failure as code and safe message (plus invalid field paths). Never a response body or submitted value. */
export function ErrorText({ error }: { error: { code: string; message: string; fields: string[] } }) {
  return (
    <>
      <code className="error-code">{error.code}</code> {error.message}
      {error.fields.length > 0 && <> (check: {error.fields.map((f) => f.replace(/^body\./, "")).join(", ")})</>}
    </>
  );
}

type Tone = "ok" | "warn" | "danger" | "off";

export function Chip({ tone, title, children }: { tone: Tone; title?: string; children: ReactNode }) {
  return <span className={`badge badge-${tone}`} title={title}>{children}</span>;
}

export function formatTime(iso: string): string {
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

/** Saved (stored, not tested since) is never shown as connected. */
export function ConnectionChip({ connection: c }: { connection: Connection }) {
  if (c.state === "saved")
    return <span className="chip-row"><Chip tone="off">Saved</Chip><Chip tone="off">Not tested</Chip></span>;
  if (c.state === "connected")
    return <Chip tone="ok">Connected {c.checked_at ? formatTime(c.checked_at) : ""}</Chip>;
  const label = c.state === "failed" ? "Failed" : "Unavailable";
  return (
    <span className="chip-row">
      <Chip tone={c.state === "failed" ? "danger" : "warn"}>{label}: {c.code}</Chip>
      <span className="chip-note">{c.message}</span>
    </span>
  );
}

const CHECK_LABEL: Record<CheckCode, string> = {
  missing_trust_configuration: "Missing trust configuration",
  not_allowlisted: "Not allowlisted",
  plain_http_not_allowed: "Plain HTTP not allowed",
  credentials_in_url: "Credentials in URL",
  invalid_url: "Invalid URL",
  secret_missing: "Secret file missing",
};

export function CheckChips({ checks, detailed }: { checks: Check[]; detailed?: boolean }) {
  if (checks.length === 0) return <span className="muted">None</span>;
  return (
    <ul className="check-list">
      {checks.map((c) => (
        <li key={c.code + c.message}>
          <Chip tone="warn" title={c.message}>{CHECK_LABEL[c.code] ?? c.code}</Chip>
          {detailed && <span className="chip-note">{c.message}</span>}
        </li>
      ))}
    </ul>
  );
}

/** A secret reference by name with whether the mounted file exists. The value itself never reaches the browser. */
export function SecretRef({ name, state }: { name: string | null; state: SecretState }) {
  if (!name) return <span className="muted">None</span>;
  return (
    <span className="chip-row">
      <code>{name}</code>
      {state === "present" ? <Chip tone="ok">File present</Chip> : <Chip tone="danger">File missing</Chip>}
    </span>
  );
}
