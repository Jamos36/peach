import { Link } from "react-router";
import type { ModuleState } from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { EmptyState, Page, StatusBadge } from "../components/ui";
import { sourceModules, STATUS_LABEL, useModules } from "../modules";

const COLUMNS: Column<ModuleState>[] = [
  { key: "id", header: "Source type", value: (m) => m.id,
    render: (m) => (m.status === "available" ? <Link to={`/setup/sources/${m.id}`}>{m.id}</Link> : <code>{m.id}</code>) },
  { key: "status", header: "Status", value: (m) => STATUS_LABEL[m.status], render: (m) => <StatusBadge status={m.status} /> },
  { key: "analyses", header: "Retrieval", value: (m) => m.analyses.join(", ") || null },
  { key: "reason", header: "Reason", value: (m) => m.reason },
];

export function Sources() {
  const sources = sourceModules(useModules());
  const ready = sources.some((m) => m.status === "available");
  return (
    <Page title="Sources">
      {!ready && (
        <EmptyState title="No source is available">
          <p>ARGUS reads existing monitoring records in place. To connect one:</p>
          <ol className="numbered">
            <li>Install the source module for your record store and list it in <code>ARGUS_ENABLED_MODULES</code> on the server.</li>
            <li>Restart ARGUS and confirm its status below or on <Link to="/settings/modules">Modules</Link>.</li>
            <li>Open the source to configure its connection.</li>
          </ol>
        </EmptyState>
      )}
      <h2 className="section-title">Source types</h2>
      <DataTable caption="Source modules reported by the server" columns={COLUMNS} rows={sources}
                 rowKey={(m) => m.id} initialSort={{ key: "id", dir: "ascending" }}
                 empty={<p>The server reports no source modules. Check <Link to="/diagnostics">diagnostics</Link>.</p>} />
    </Page>
  );
}

export function SourceDetail({ module }: { module: ModuleState }) {
  return (
    <Page title={`Source: ${module.id}`}>
      <section className="panel">
        <dl className="facts">
          <dt>Status</dt><dd><StatusBadge status={module.status} /></dd>
          <dt>Version</dt><dd>{module.version}</dd>
          <dt>Retrieval</dt><dd>{module.analyses.join(", ")}</dd>
        </dl>
        <p>Connection settings for this source cannot be edited from this interface build. No connection has been tested.</p>
        <p><Link to="/setup/sources">Back to sources</Link></p>
      </section>
    </Page>
  );
}
