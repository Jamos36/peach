import { api, type DeploymentDiagnostics } from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Result, useLoad } from "../components/Load";
import { Chip, Page } from "../components/ui";

type Row = [string, string];
const CONTRACT_COLS: Column<Row>[] = [
  { key: "name", header: "Contract", value: (r) => r[0], render: (r) => <code>{r[0]}</code> },
  { key: "version", header: "Schema version", value: (r) => Number(r[1]), numeric: true },
];
const CAP_COLS: Column<Row>[] = [
  { key: "cap", header: "Capability", value: (r) => r[0], render: (r) => <code>{r[0]}</code> },
  { key: "mods", header: "Would be provided by", value: (r) => r[1] },
];

type Mount = DeploymentDiagnostics["mounts"][number];
const yesNo = (ok: boolean, yes: string, no: string, tone: "danger" | "off" = "danger") =>
  ok ? <Chip tone="ok">{yes}</Chip> : <Chip tone={tone}>{no}</Chip>;
const MOUNT_COLS: Column<Mount>[] = [
  { key: "name", header: "Setting", value: (m) => m.name, render: (m) => <code>{m.name}</code> },
  { key: "path", header: "Path", value: (m) => m.path, render: (m) => <code>{m.path}</code> },
  { key: "exists", header: "Exists", value: (m) => String(m.exists), render: (m) => yesNo(m.exists, "Yes", "Missing") },
  { key: "read", header: "Readable", value: (m) => String(m.readable), render: (m) => yesNo(m.readable, "Yes", "No") },
  { key: "write", header: "Writable", value: (m) => String(m.writable), render: (m) => yesNo(m.writable, "Yes", "No", "off") },
];
const CA_LABEL = { not_configured: "Not configured", present: "Present", missing: "Configured file missing" } as const;

function Deployment({ d }: { d: DeploymentDiagnostics }) {
  return (
    <>
      <dl className="facts">
        <dt>Database schema</dt>
        <dd>
          Version {d.schema_version} of {d.schema_expected}{" "}
          {d.schema_version === d.schema_expected ? <Chip tone="ok">Current</Chip> : <Chip tone="danger">Migrations pending</Chip>}
        </dd>
        <dt>Internal CA bundle</dt>
        <dd>
          {d.ca_bundle === "present" ? <Chip tone="ok">Present</Chip> : <Chip tone="warn">Missing trust configuration</Chip>}{" "}
          <span className="muted">{CA_LABEL[d.ca_bundle]} (<code>ARGUS_CA_BUNDLE</code>)</span>
        </dd>
        <dt>Egress allowlist</dt>
        <dd>
          {d.egress_allowlist_entries} entries; plain HTTP allowed for {d.egress_http_allowlist_entries}
          {d.egress_allowlist_entries === 0 && <span className="muted"> (all outbound connections are denied)</span>}
        </dd>
        <dt>Modules</dt>
        <dd>{Object.entries(d.module_status).map(([s, n]) => `${n} ${s.replace("_", " ")}`).join(", ")}</dd>
        <dt>Enabled optional modules</dt>
        <dd>{d.enabled_modules.length ? d.enabled_modules.map((m) => <code key={m}>{m}</code>) : <span className="muted">None</span>}</dd>
      </dl>
      <h3>Mounts</h3>
      <DataTable caption="Mounted directories" columns={MOUNT_COLS} rows={d.mounts} rowKey={(m) => m.name}
                 empty={<p>The server reports no mounts.</p>} />
    </>
  );
}

export function Diagnostics() {
  const [health, retryHealth] = useLoad(api.health);
  const [version, retryVersion] = useLoad(api.version);
  const [caps, retryCaps] = useLoad(api.capabilities);
  const [deployment, retryDeployment] = useLoad(api.diagnostics);
  return (
    <Page title="Diagnostics">
      <section className="panel" aria-labelledby="diag-server">
        <h2 id="diag-server">Server</h2>
        <dl className="facts">
          <dt>Health</dt>
          <dd><Result load={health} retry={retryHealth}>{(h) => h.status}</Result></dd>
          <dt>Version</dt>
          <dd><Result load={version} retry={retryVersion}>{(v) => `${v.app_version} (API ${v.api_version})`}</Result></dd>
        </dl>
      </section>
      <section className="panel" aria-labelledby="diag-deploy">
        <h2 id="diag-deploy">Deployment</h2>
        <Result load={deployment} retry={retryDeployment}>{(d) => <Deployment d={d} />}</Result>
      </section>
      <section className="panel" aria-labelledby="diag-contracts">
        <h2 id="diag-contracts">Contracts</h2>
        <Result load={version} retry={retryVersion}>
          {(v) => (
            <DataTable caption="Contract schema versions" columns={CONTRACT_COLS} rowKey={(r) => r[0]}
                       rows={Object.entries(v.contracts).map(([k, n]): Row => [k, String(n)])}
                       empty={<p>The server reports no contract versions.</p>} />
          )}
        </Result>
      </section>
      <section className="panel" aria-labelledby="diag-caps">
        <h2 id="diag-caps">Capabilities</h2>
        <Result load={caps} retry={retryCaps}>
          {(c) => (
            <>
              <h3>Available</h3>
              {c.available.length ? (
                <ul className="chips">{c.available.map((a) => <li key={a}><code>{a}</code></li>)}</ul>
              ) : (
                <p>The server reports no available capabilities.</p>
              )}
              <h3>Unavailable</h3>
              <DataTable caption="Unavailable capabilities" columns={CAP_COLS} rowKey={(r) => r[0]}
                         rows={Object.entries(c.unavailable).map(([k, m]): Row => [k, m.join(", ")])}
                         filterLabel="Filter capabilities"
                         empty={<p>Every declared capability is available.</p>} />
            </>
          )}
        </Result>
      </section>
    </Page>
  );
}
