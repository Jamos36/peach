import { api, type SecretReferences } from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Result, useLoad } from "../components/Load";
import { Chip, Page } from "../components/ui";

type Ref = SecretReferences["references"][number];

const COLUMNS: Column<Ref>[] = [
  { key: "name", header: "Reference name", value: (r) => r.name, render: (r) => <code>{r.name}</code> },
  { key: "present", header: "Mounted file", value: (r) => (r.present ? "present" : "missing"),
    render: (r) => (r.present ? <Chip tone="ok">Present</Chip> : <Chip tone="danger">Missing</Chip>) },
  { key: "used", header: "Used by", value: (r) => r.used_by.join(", ") || null,
    render: (r) => r.used_by.length ? r.used_by.join(", ") : <span className="muted">Not referenced</span> },
];

export function Secrets() {
  const [refs, reload] = useLoad(api.secrets);
  return (
    <Page title="Secret references">
      <p className="lede">
        Credentials are files mounted in the server's secrets directory (<code>ARGUS_SECRETS_DIR</code>). Sources and
        model providers refer to them by file name. ARGUS lists names only; it never displays, accepts or stores
        credential values.
      </p>
      <Result load={refs} retry={reload}>
        {(r) => (
          <>
            {r.directory === "missing" && (
              <p className="notice notice-error" role="status">The secrets directory is not mounted on the server.</p>
            )}
            <DataTable caption="Secret references" columns={COLUMNS} rows={r.references} rowKey={(x) => x.name}
                       initialSort={{ key: "name", dir: "ascending" }}
                       empty={<p>No secret file is mounted and no setting references one. Ops mounts credential files; see the deployment guide.</p>} />
          </>
        )}
      </Result>
    </Page>
  );
}
