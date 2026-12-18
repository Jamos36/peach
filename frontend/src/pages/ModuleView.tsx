import { findModule, useModules } from "../modules";
import { Page, StatusBadge } from "../components/ui";

/** Landing page for an available analysis module that has no dedicated view in this interface build. */
export function ModuleView({ moduleId, title }: { moduleId: string; title: string }) {
  const m = findModule(useModules(), moduleId);
  return (
    <Page title={title}>
      <section className="panel">
        <dl className="facts">
          <dt>Module</dt><dd><code>{moduleId}</code> {m?.version}</dd>
          <dt>Status</dt><dd><StatusBadge status={m?.status ?? "unknown"} /></dd>
          {m && m.analyses.length > 0 && (<><dt>Analyses</dt><dd>{m.analyses.join(", ")}</dd></>)}
        </dl>
        <p>This interface build has no view for this module yet.</p>
      </section>
    </Page>
  );
}
