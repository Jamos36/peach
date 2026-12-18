import { Link } from "react-router";
import type { ModuleState } from "../api/client";
import { Page, StatusBadge } from "../components/ui";

/** Shown instead of a page whose module is not available. Never renders the page content. */
export function Unavailable({ moduleId, state }: { moduleId: string; state: ModuleState | undefined }) {
  return (
    <Page title="Module unavailable">
      <section className="panel" aria-labelledby="unavail-module">
        <dl className="facts">
          <dt id="unavail-module">Module</dt>
          <dd><code>{moduleId}</code></dd>
          <dt>Status</dt>
          <dd><StatusBadge status={state?.status ?? "unknown"} /></dd>
          {state?.reason && (<><dt>Reason</dt><dd>{state.reason}</dd></>)}
          {state && state.missing_capabilities.length > 0 && (
            <><dt>Missing capabilities</dt><dd>{state.missing_capabilities.map((c) => <code key={c}>{c}</code>)}</dd></>
          )}
        </dl>
        {state ? (
          state.analyses.length > 0 && (
            <>
              <h2>Affected analyses</h2>
              <ul className="plain-list">{state.analyses.map((a) => <li key={a}>{a}</li>)}</ul>
            </>
          )
        ) : (
          <p>The server does not report this module, so its pages stay closed.</p>
        )}
        <p className="next-step"><Link to="/settings/modules">Review modules</Link></p>
      </section>
    </Page>
  );
}
