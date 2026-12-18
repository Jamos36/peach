import { Link } from "react-router";
import type { ReactNode } from "react";
import { findModule, useModules } from "../modules";
import { Page, StatusBadge } from "../components/ui";

const inv = <Link to="/investigations">Investigations</Link>;

/** Where each analysis module's work happens (21B): these modules have no page of their own. */
const WHERE: Record<string, ReactNode> = {
  analytics: <>Deviations and change points appear on the Timeline tab of each investigation. Open one from {inv}.</>,
  discovery: <>Ranked periods, model review and the coverage policy appear on the Timeline and Coverage by day tabs of each investigation. Open one from {inv}.</>,
  correlation: <>Correlation chains and summaries appear in the Explorer and in Deep review of each investigation. Open one from {inv}.</>,
  commands: <>Parsed launches are reviewed on the Commands tab of each investigation. Open one from {inv}.</>,
  graph: <>The relationship graph is built on the Relationships tab of each investigation. Open one from {inv}.</>,
  assistant: <>Use the Assistant button in the top bar while a case, investigation or finding is open.</>,
  reports: <>Reports are previewed, signed off and exported in the Report section of each case. Open one from <Link to="/cases">Cases</Link>.</>,
};

/** Page of an available analysis module whose work lives inside investigations, cases or the assistant panel. */
export function ModuleView({ moduleId, title }: { moduleId: string; title: string }) {
  const m = findModule(useModules(), moduleId);
  return (
    <Page title={title}>
      <section className="panel">
        <p>{WHERE[moduleId] ?? "This interface build has no view for this module yet."}</p>
        <dl className="facts">
          <dt>Module</dt><dd><code>{moduleId}</code> {m?.version}</dd>
          <dt>Status</dt><dd><StatusBadge status={m?.status ?? "unknown"} /></dd>
          {m && m.analyses.length > 0 && (<><dt>Analyses</dt><dd>{m.analyses.join(", ")}</dd></>)}
        </dl>
      </section>
    </Page>
  );
}
