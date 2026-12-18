import { Link } from "react-router";
import { api, describeError, type ModuleState } from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { useLoad } from "../components/Load";
import { ErrorText, Page, StatusBadge } from "../components/ui";
import { STATUS_LABEL, useModules } from "../modules";

const BASE_COLUMNS: Column<ModuleState>[] = [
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
  const [settings] = useLoad(api.moduleSettings);
  const enabled = settings.state === "ok" ? new Set(settings.value.enabled) : null;
  const columns: Column<ModuleState>[] = [
    ...BASE_COLUMNS.slice(0, 3),
    { key: "enabled", header: "Enabled in settings",
      value: (m) => (m.kind === "mandatory" ? "always" : enabled ? (enabled.has(m.id) ? "yes" : "no") : null),
      render: (m) => (m.kind === "mandatory" ? "Always" : enabled ? (enabled.has(m.id) ? "Yes" : "No") : <span className="unknown">Not reported</span>) },
    ...BASE_COLUMNS.slice(3),
  ];
  return (
    <Page title="Modules">
      <p className="lede">
        Optional modules are enabled in server settings (<code>ARGUS_ENABLED_MODULES</code>), not from this page.
        Changing the list takes effect after ARGUS restarts, and the module's implementation must be installed. A
        module that is not available hides its pages, and its analyses are unavailable.
      </p>
      {settings.state === "error" && (
        <p className="error-text" role="alert">Enabled modules could not be read: <ErrorText error={describeError(settings.error)} /></p>
      )}
      <DataTable caption="Modules reported by the server" columns={columns} rows={data.modules} rowKey={(m) => m.id}
                 initialSort={{ key: "id", dir: "ascending" }} filterLabel="Filter modules"
                 empty={<p>The server reports no modules. Check <Link to="/diagnostics">diagnostics</Link>.</p>} />
    </Page>
  );
}
