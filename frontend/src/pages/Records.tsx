import { EmptyState, Page, SetupActions } from "../components/ui";

const KINDS = {
  investigations: {
    title: "Investigations",
    what: "Scoped reviews of authorized records: subjects, time range, sources, budgets and run status.",
  },
  findings: {
    title: "Findings",
    what: "Periods an analyst chose to retain, with their reasons and evidence links. A review with no findings is a valid result.",
  },
  alerts: {
    title: "Alerts",
    what: "Alerts raised manually by analysts in authorized production mode.",
  },
  cases: {
    title: "Cases",
    what: "Case files that group retained findings and explicitly retained evidence.",
  },
} as const;

/**
 * Record list pages. The server does not expose these record endpoints yet, so the page states that plainly
 * and offers real setup actions; it never shows sample rows or counts.
 */
export function Records({ kind }: { kind: keyof typeof KINDS }) {
  const k = KINDS[kind];
  return (
    <Page title={k.title}>
      <EmptyState title={`No ${kind} reported by this server`}>
        <p>{k.what}</p>
        <h3>Get ready</h3>
        <SetupActions />
      </EmptyState>
    </Page>
  );
}
