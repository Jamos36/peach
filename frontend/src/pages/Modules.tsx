import { Link } from "react-router";
import type { ModuleState } from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Page, StatusBadge } from "../components/ui";
import { STATUS_LABEL, useModules } from "../modules";

const COLUMNS: Column<ModuleState>[] = [
  { key: "id", header: "Module", value: (m) => m.id, render: (m) => <code>{m.id}</code> },
  { key: "kind", header: "Kind", value: (m) => m.kind },
  { key: "status", header: "Status", value: (m) => STATUS_LABEL[m.status], render: (m) => <StatusBadge status={m.status} /> },
  { key: "version", header: "Version", value: (m) => m.version },
  { key: "analyses", header: "Affected analyses", value: (m) => m.analyses.join(", ") || null,
    render: (m) => m.analyses.join(", ") || <span className="muted">None declared</span> },
  { key: "reason", header: "Reason", value: (m) => m.reason ?? (m.missing_capabilities.join(", ") || null),
    render: (m) => [m.reason, m.missing_capabilities.join(", ")].filter(Boolean).join(": ") || <span className="muted">—</span> },
];

export function ModulesPage() {
  const data = useModules();
  return (
    <Page title="Modules">
      <p className="lede">
        The operator enables optional modules in server settings (<code>ARGUS_ENABLED_MODULES</code>) and supplies
        their implementation. A module that is not available hides its pages, and its analyses are unavailable.
      </p>
      <DataTable caption="Modules reported by the server" columns={COLUMNS} rows={data.modules} rowKey={(m) => m.id}
                 initialSort={{ key: "id", dir: "ascending" }} filterLabel="Filter modules"
                 empty={<p>The server reports no modules. Check <Link to="/diagnostics">diagnostics</Link>.</p>} />
    </Page>
  );
}
