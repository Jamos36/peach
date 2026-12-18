import { useEffect, type ReactNode } from "react";
import { Link } from "react-router";
import type { ModuleStatus } from "../api/client";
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
