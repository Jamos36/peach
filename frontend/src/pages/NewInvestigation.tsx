import { Link } from "react-router";
import { investigationBlocker, useModules } from "../modules";
import { EmptyState, Page, SetupActions } from "../components/ui";

export function NewInvestigation() {
  const blocker = investigationBlocker(useModules());
  return (
    <Page title="New investigation">
      {blocker ? (
        <EmptyState title="An investigation cannot start yet">
          <p>{blocker}</p>
          <SetupActions />
        </EmptyState>
      ) : (
        <EmptyState title="Launching is not available in this build">
          <p>
            The server reports a source and the run capability, but it does not expose an investigation launch
            endpoint yet. No scope has been sent and no query has run.
          </p>
          <p><Link to="/investigations">Back to investigations</Link></p>
        </EmptyState>
      )}
    </Page>
  );
}
