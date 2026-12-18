import { EmptyState, Page, SetupActions } from "../components/ui";

export function Overview() {
  return (
    <Page title="Overview">
      <EmptyState title="Prepare this deployment">
        <p>
          ARGUS reviews existing, authorized monitoring records where they already live. Connect a source and
          enable the analyses you need, then start an investigation from the top bar.
        </p>
        <SetupActions />
      </EmptyState>
    </Page>
  );
}
