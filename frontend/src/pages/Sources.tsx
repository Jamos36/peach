import { useState, type FormEvent, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router";
import {
  api,
  describeError,
  type ModuleState,
  type OptionValue,
  type SecretReferences,
  type SourceConfig,
  type SourceContact,
  type SourceView,
} from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Result, useLoad, type Load } from "../components/Load";
import { CheckChips, Chip, ConnectionChip, EmptyState, ErrorText, formatTime, Page, SecretRef, StatusBadge } from "../components/ui";
import { sourceModules, STATUS_LABEL, useModules } from "../modules";

const TYPE_COLUMNS: Column<ModuleState>[] = [
  { key: "id", header: "Source type", value: (m) => m.id,
    render: (m) => (m.status === "available" ? <Link to={`/setup/sources/${m.id}`}>{m.id}</Link> : <code>{m.id}</code>) },
  { key: "status", header: "Status", value: (m) => STATUS_LABEL[m.status], render: (m) => <StatusBadge status={m.status} /> },
  { key: "analyses", header: "Retrieval", value: (m) => m.analyses.join(", ") || null },
  { key: "reason", header: "Reason", value: (m) => m.reason },
];

/** Last success and last failure from tests and runs. A failure keeps the last successful date visible. */
export function ContactCell({ contact: c }: { contact?: SourceContact }) {
  if (!c || (!c.last_success_at && !c.last_failure_at)) return <Chip tone="off">No contact recorded</Chip>;
  const failing = c.last_failure_at !== null && (c.last_success_at === null || c.last_failure_at >= c.last_success_at);
  return (
    <span className="chip-row">
      {failing && <Chip tone="danger">Disconnected: {c.last_failure_code}</Chip>}
      <span className="chip-note">
        {c.last_success_at ? <>Last success {formatTime(c.last_success_at)}</> : <>Never succeeded</>}
        {c.last_failure_at && !failing && <>; last failure {formatTime(c.last_failure_at)} ({c.last_failure_code})</>}
      </span>
    </span>
  );
}

function sourceColumns(actions?: (v: SourceView) => ReactNode): Column<SourceView>[] {
  const cols: Column<SourceView>[] = [
    { key: "id", header: "Source", value: (v) => v.config.id,
      render: (v) => <Link to={`/setup/sources/${v.config.kind}?source=${encodeURIComponent(v.config.id)}`}>{v.config.id}</Link> },
    { key: "name", header: "Name", value: (v) => v.config.name, render: (v) => <span className="nowrap">{v.config.name}</span> },
    { key: "kind", header: "Type", value: (v) => v.config.kind, render: (v) => <code>{v.config.kind}</code> },
    { key: "secret", header: "Secret reference", value: (v) => v.config.secret_ref,
      render: (v) => <SecretRef name={v.config.secret_ref} state={v.secret} /> },
    { key: "connection", header: "Connection", value: (v) => v.connection.state,
      render: (v) => <ConnectionChip connection={v.connection} /> },
    { key: "contact", header: "Last contact", value: (v) => v.contact?.last_success_at ?? null,
      render: (v) => <ContactCell contact={v.contact} /> },
    { key: "checks", header: "Configuration checks", value: (v) => v.checks.map((c) => c.code).join(" ") || null,
      render: (v) => <CheckChips checks={v.checks} /> },
  ];
  if (actions) cols.push({ key: "actions", header: "Actions", value: () => null, render: actions });
  return cols;
}

export function Sources() {
  const types = sourceModules(useModules());
  const ready = types.some((m) => m.status === "available");
  const [sources, reload] = useLoad(api.sources);
  return (
    <Page title="Sources">
      {!ready && (
        <EmptyState title="No source is available">
          <p>ARGUS reads existing monitoring records in place. To connect one:</p>
          <ol className="numbered">
            <li>Install the source module for your record store and list it in <code>ARGUS_ENABLED_MODULES</code> on the server.</li>
            <li>Restart ARGUS and confirm its status below or on <Link to="/settings/modules">Modules</Link>.</li>
            <li>Open the source type to configure its connection.</li>
          </ol>
        </EmptyState>
      )}
      <h2 className="section-title">Configured sources</h2>
      <Result load={sources} retry={reload}>
        {(rows) => (
          <DataTable caption="Configured sources" columns={sourceColumns()} rows={rows} rowKey={(v) => v.config.id}
                     initialSort={{ key: "id", dir: "ascending" }} filterLabel="Filter sources"
                     empty={<p>No source is configured. Open an available source type below to add one.</p>} />
        )}
      </Result>
      <h2 className="section-title">Source types</h2>
      <DataTable caption="Source modules reported by the server" columns={TYPE_COLUMNS} rows={types}
                 rowKey={(m) => m.id} initialSort={{ key: "id", dir: "ascending" }}
                 empty={<p>The server reports no source modules. Check <Link to="/diagnostics">diagnostics</Link>.</p>} />
    </Page>
  );
}

// Options are typed "key = value" lines: true/false become booleans, plain numbers become numbers.
function parseOptions(text: string): Record<string, OptionValue> | string {
  const out: Record<string, OptionValue> = {};
  for (const [i, raw] of text.split("\n").entries()) {
    const line = raw.trim();
    if (!line) continue;
    const eq = line.indexOf("=");
    if (eq < 1) return `Line ${i + 1} needs the form key = value.`;
    const key = line.slice(0, eq).trim();
    const value = line.slice(eq + 1).trim();
    out[key] = value === "true" ? true : value === "false" ? false : /^-?\d+(\.\d+)?$/.test(value) ? Number(value) : value;
  }
  return out;
}

const formatOptions = (o: Record<string, OptionValue>) => Object.entries(o).map(([k, v]) => `${k} = ${v}`).join("\n");
const splitList = (text: string) => text.split(",").map((s) => s.trim()).filter(Boolean);

type Notice = { kind: "ok" | "error"; text: ReactNode } | null;

/** Secret reference picker: names of files mounted in the secrets directory. Values are never entered here. */
export function SecretPicker({ id, value, onChange, secrets }: {
  id: string; value: string; onChange: (v: string) => void; secrets: Load<SecretReferences>;
}) {
  const names = secrets.state === "ok" ? secrets.value.references.filter((r) => r.present).map((r) => r.name) : [];
  const missing = value && !names.includes(value);
  return (
    <div className="field">
      <label htmlFor={id}>Secret reference</label>
      <select id={id} value={value} onChange={(e) => onChange(e.target.value)} aria-describedby={`${id}-hint`}>
        <option value="">None</option>
        {names.map((n) => <option key={n} value={n}>{n}</option>)}
        {missing && <option value={value}>{value} (file missing)</option>}
      </select>
      <span id={`${id}-hint`} className="hint">
        Name of a credential file mounted in the server's secrets directory. ARGUS reads it when connecting;
        this interface never accepts or shows credential values.
        {secrets.state === "error" && <> Mounted files could not be listed: <ErrorText error={describeError(secrets.error)} /></>}
        {secrets.state === "ok" && secrets.value.directory === "missing" && <> The secrets directory is not mounted.</>}
      </span>
    </div>
  );
}

function SourceForm({ kind, editing, secrets, onSaved }: {
  kind: string; editing: SourceView | null; secrets: Load<SecretReferences>; onSaved: (id: string, notice: Notice) => void;
}) {
  const c = editing?.config;
  const [id, setId] = useState(c?.id ?? "");
  const [name, setName] = useState(c?.name ?? "");
  const [secretRef, setSecretRef] = useState(c?.secret_ref ?? "");
  const [scopes, setScopes] = useState(c?.scopes.join(", ") ?? "");
  const [options, setOptions] = useState(c ? formatOptions(c.options) : "");
  const [readOnly, setReadOnly] = useState(Boolean(c));
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    const parsed = parseOptions(options);
    if (typeof parsed === "string") return setNotice({ kind: "error", text: parsed });
    if (!readOnly) return setNotice({ kind: "error", text: "Confirm that the credential is read-only." });
    const cfg: SourceConfig = { id, kind, name, read_only: true, secret_ref: secretRef || null, scopes: splitList(scopes), options: parsed };
    setBusy(true);
    try {
      await api.saveSource(cfg);
      onSaved(id, { kind: "ok", text: "Saved. The connection has not been tested since this change." });
    } catch (err) {
      setNotice({ kind: "error", text: <ErrorText error={describeError(err)} /> });
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="panel form" onSubmit={submit} aria-labelledby="source-form-title">
      <h2 id="source-form-title">{editing ? `Edit ${editing.config.id}` : "Add a source"}</h2>
      <div className="form-grid">
        <div className="field">
          <label htmlFor="src-id">Source ID</label>
          <input id="src-id" required pattern="[A-Za-z0-9_.\-]+" maxLength={64} value={id} readOnly={Boolean(editing)}
                 onChange={(e) => setId(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor="src-name">Name</label>
          <input id="src-name" required value={name} onChange={(e) => setName(e.target.value)} />
        </div>
        <SecretPicker id="src-secret" value={secretRef} onChange={setSecretRef} secrets={secrets} />
        <div className="field">
          <label htmlFor="src-scopes">Read scopes</label>
          <input id="src-scopes" value={scopes} aria-describedby="src-scopes-hint" onChange={(e) => setScopes(e.target.value)} />
          <span id="src-scopes-hint" className="hint">Comma-separated. Write or administrative scopes are refused.</span>
        </div>
        <div className="field field-wide">
          <label htmlFor="src-options">Connection options</label>
          <textarea id="src-options" rows={4} value={options} spellCheck={false} aria-describedby="src-options-hint"
                    onChange={(e) => setOptions(e.target.value)} />
          <span id="src-options-hint" className="hint">
            One <code>key = value</code> per line, as documented for this source type. Put credentials in a secret
            file, never here or in a URL.
          </span>
        </div>
        <label className="check field-wide">
          <input type="checkbox" checked={readOnly} onChange={(e) => setReadOnly(e.target.checked)} />
          The referenced credential grants read-only access to these records.
        </label>
      </div>
      {notice?.kind === "error" && <p className="error-text" role="alert">{notice.text}</p>}
      <div className="form-actions">
        <button type="submit" className="button button-primary" disabled={busy}>{busy ? "Saving…" : "Save source"}</button>
      </div>
    </form>
  );
}

export function SourceDetail({ module }: { module: ModuleState }) {
  const [sources, reload] = useLoad(api.sources);
  const [secrets] = useLoad(api.secrets);
  const [params, setParams] = useSearchParams();
  const [notice, setNotice] = useState<Notice>(null);
  const [testing, setTesting] = useState<string | null>(null);
  const selected = params.get("source");

  async function test(id: string) {
    setTesting(id);
    setNotice(null);
    try {
      const v = await api.testSource(id);
      const c = v.connection;
      setNotice({ kind: c.state === "connected" ? "ok" : "error",
                  text: <>Connection test for <code>{id}</code>: <ConnectionChip connection={c} /></> });
    } catch (err) {
      setNotice({ kind: "error", text: <ErrorText error={describeError(err)} /> });
    } finally {
      setTesting(null);
      reload();
    }
  }

  const actions = (v: SourceView) => (
    <span className="chip-row">
      <button type="button" className="link-button" onClick={() => setParams({ source: v.config.id })}>Edit</button>
      <button type="button" className="link-button" disabled={testing !== null} onClick={() => test(v.config.id)}>
        {testing === v.config.id ? "Testing…" : "Test connection"}
      </button>
    </span>
  );

  return (
    <Page title={`Source: ${module.id}`}>
      <section className="panel">
        <dl className="facts">
          <dt>Status</dt><dd><StatusBadge status={module.status} /></dd>
          <dt>Version</dt><dd>{module.version}</dd>
          <dt>Retrieval</dt><dd>{module.analyses.join(", ")}</dd>
        </dl>
      </section>
      {notice && <p className={notice.kind === "ok" ? "notice" : "notice notice-error"} role="status">{notice.text}</p>}
      <Result load={sources} retry={reload}>
        {(all) => {
          const rows = all.filter((v) => v.config.kind === module.id);
          const editing = rows.find((v) => v.config.id === selected) ?? null;
          return (
            <>
              <h2 className="section-title">Configured {module.id} sources</h2>
              <DataTable caption={`Configured ${module.id} sources`} columns={sourceColumns(actions)} rows={rows}
                         rowKey={(v) => v.config.id} initialSort={{ key: "id", dir: "ascending" }}
                         empty={<p>No {module.id} source is configured yet. Add one below.</p>} />
              {editing && <p><button type="button" className="link-button" onClick={() => setParams({})}>Add a new source instead</button></p>}
              <SourceForm key={editing?.config.id ?? "new"} kind={module.id} editing={editing} secrets={secrets}
                          onSaved={(id, n) => { setNotice(n); setParams({ source: id }); reload(); }} />
            </>
          );
        }}
      </Result>
      <p><Link to="/setup/sources">Back to sources</Link></p>
    </Page>
  );
}
