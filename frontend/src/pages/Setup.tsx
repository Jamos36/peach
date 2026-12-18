import { Link } from "react-router";
import { Page } from "../components/ui";

/** Shown while the server answers `setup_required`: only the local operator can finish first-run setup. */
export function SetupRequired({ onRetry }: { onRetry: () => void }) {
  return (
    <Page title="Setup required">
      <section className="panel">
        <p>This ARGUS server has no administrator yet. Until one exists it answers only setup and health requests.</p>
        <h2>Create the first administrator</h2>
        <ol className="numbered">
          <li>Open ARGUS in a browser running on the server host itself. Remote browsers cannot create the first administrator.</li>
          <li>Create the administrator account there.</li>
          <li>Return here and check again.</li>
        </ol>
        <p><button type="button" className="button" onClick={onRetry}>Check again</button></p>
      </section>
    </Page>
  );
}

/** /setup once the server no longer requires first-run setup. */
export function SetupStatus() {
  return (
    <Page title="Setup">
      <section className="panel">
        <p>The server does not report pending first-run setup.</p>
        <ul className="plain-list">
          <li><Link to="/setup/sources">Sources</Link></li>
          <li><Link to="/settings/modules">Modules</Link></li>
          <li><Link to="/diagnostics">Diagnostics</Link></li>
        </ul>
      </section>
    </Page>
  );
}
