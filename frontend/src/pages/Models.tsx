import { useState, type FormEvent, type ReactNode } from "react";
import { useSearchParams } from "react-router";
import { api, describeError, type ModelProvider, type ModelProviderView, type SecretReferences } from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Result, useLoad, type Load } from "../components/Load";
import { CheckChips, Chip, ErrorText, Page, SecretRef } from "../components/ui";
import { SecretPicker } from "./Sources";

const KIND_LABEL: Record<ModelProvider["kind"], string> = { openai_compatible: "OpenAI-compatible", rest: "Configurable REST" };

const pairs = (o: Record<string, string>) => Object.entries(o).map(([k, v]) => `${k} = ${v}`).join("\n");

function parsePairs(text: string): Record<string, string> | string {
  const out: Record<string, string> = {};
  for (const [i, raw] of text.split("\n").entries()) {
    const line = raw.trim();
    if (!line) continue;
    const eq = line.indexOf("=");
    if (eq < 1 || !line.slice(eq + 1).trim()) return `Line ${i + 1} needs the form task = model.`;
    out[line.slice(0, eq).trim()] = line.slice(eq + 1).trim();
  }
  return out;
}

export function Models() {
  const [models, reload] = useLoad(api.models);
  const [secrets] = useLoad(api.secrets);
  const [params, setParams] = useSearchParams();
  const [saved, setSaved] = useState<ModelProviderView | null>(null);
  const selected = params.get("provider");

  const columns: Column<ModelProviderView>[] = [
    { key: "id", header: "Provider", value: (v) => v.config.id,
      render: (v) => <button type="button" className="link-button" onClick={() => setParams({ provider: v.config.id })}>{v.config.id}</button> },
    { key: "kind", header: "Type", value: (v) => KIND_LABEL[v.config.kind] },
    { key: "url", header: "Endpoint", value: (v) => v.config.base_url, render: (v) => <code>{v.config.base_url}</code> },
    { key: "secret", header: "Secret reference", value: (v) => v.config.secret_ref,
      render: (v) => <SecretRef name={v.config.secret_ref} state={v.secret} /> },
    { key: "tasks", header: "Task assignments", value: (v) => Object.keys(v.config.assignments).join(", ") || null,
      render: (v) => Object.keys(v.config.assignments).length
        ? Object.entries(v.config.assignments).map(([t, m]) => <div key={t}><code>{t}</code> → {m}</div>)
        : <span className="muted">None</span> },
    { key: "classes", header: "Allowed data classes", value: (v) => v.config.allowed_data_classes.join(", ") || null,
      render: (v) => v.config.allowed_data_classes.join(", ") || <span className="muted">None</span> },
    { key: "checks", header: "Configuration checks", value: (v) => v.checks.map((c) => c.code).join(" ") || null,
      render: (v) => <CheckChips checks={v.checks} /> },
  ];

  return (
    <Page title="Models">
      <p className="lede">
        Internal model endpoints and which model serves each task. Settings are stored here; the inference module
        uses them and no endpoint is contacted when saving, so every provider reads <em>Not tested</em>.
      </p>
      {saved && (
        <section className="notice" role="status" aria-labelledby="model-saved">
          <p id="model-saved"><Chip tone="off">Saved</Chip> <Chip tone="off">Not tested</Chip> Provider <code>{saved.config.id}</code> saved.</p>
          {saved.checks.length > 0 && <CheckChips checks={saved.checks} detailed />}
        </section>
      )}
      <Result load={models} retry={reload}>
        {(rows) => {
          const editing = rows.find((v) => v.config.id === selected) ?? null;
          return (
            <>
              <DataTable caption="Model providers" columns={columns} rows={rows} rowKey={(v) => v.config.id}
                         initialSort={{ key: "id", dir: "ascending" }}
                         empty={<p>No model provider is configured. Analyses that need a model stay unavailable until one is added.</p>} />
              {editing && <p><button type="button" className="link-button" onClick={() => setParams({})}>Add a new provider instead</button></p>}
              <ModelForm key={editing?.config.id ?? "new"} editing={editing?.config ?? null} secrets={secrets}
                         onSaved={(v) => { setSaved(v); setParams({ provider: v.config.id }); reload(); }} />
            </>
          );
        }}
      </Result>
    </Page>
  );
}

function ModelForm({ editing, secrets, onSaved }: {
  editing: ModelProvider | null; secrets: Load<SecretReferences>;
  onSaved: (v: ModelProviderView) => void;
}) {
  const [id, setId] = useState(editing?.id ?? "");
  const [kind, setKind] = useState<ModelProvider["kind"]>(editing?.kind ?? "openai_compatible");
  const [baseUrl, setBaseUrl] = useState(editing?.base_url ?? "");
  const [secretRef, setSecretRef] = useState(editing?.secret_ref ?? "");
  const [assignments, setAssignments] = useState(editing ? pairs(editing.assignments) : "");
  const [classes, setClasses] = useState(editing?.allowed_data_classes.join(", ") ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ReactNode>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    const parsed = parsePairs(assignments);
    if (typeof parsed === "string") return setError(parsed);
    setBusy(true);
    setError(null);
    try {
      onSaved(await api.saveModel({
        id, kind, base_url: baseUrl, secret_ref: secretRef || null, assignments: parsed,
        allowed_data_classes: classes.split(",").map((s) => s.trim()).filter(Boolean),
      }));
    } catch (err) {
      setError(<ErrorText error={describeError(err)} />);
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="panel form" onSubmit={submit} aria-labelledby="model-form-title">
      <h2 id="model-form-title">{editing ? `Edit ${editing.id}` : "Add a model provider"}</h2>
      <div className="form-grid">
        <div className="field">
          <label htmlFor="mdl-id">Provider ID</label>
          <input id="mdl-id" required pattern="[A-Za-z0-9_.\-]+" maxLength={64} value={id} readOnly={Boolean(editing)}
                 onChange={(e) => setId(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor="mdl-kind">Type</label>
          <select id="mdl-kind" value={kind} onChange={(e) => setKind(e.target.value as ModelProvider["kind"])}>
            {Object.entries(KIND_LABEL).map(([k, l]) => <option key={k} value={k}>{l}</option>)}
          </select>
        </div>
        <div className="field field-wide">
          <label htmlFor="mdl-url">Base URL</label>
          <input id="mdl-url" type="url" required value={baseUrl} aria-describedby="mdl-url-hint" onChange={(e) => setBaseUrl(e.target.value)} />
          <span id="mdl-url-hint" className="hint">Internal endpoint only. Credentials and query strings are refused; use a secret reference.</span>
        </div>
        <SecretPicker id="mdl-secret" value={secretRef} onChange={setSecretRef} secrets={secrets} />
        <div className="field">
          <label htmlFor="mdl-classes">Allowed data classes</label>
          <input id="mdl-classes" value={classes} aria-describedby="mdl-classes-hint" onChange={(e) => setClasses(e.target.value)} />
          <span id="mdl-classes-hint" className="hint">Comma-separated, as approved for this route by the site.</span>
        </div>
        <div className="field field-wide">
          <label htmlFor="mdl-tasks">Task assignments</label>
          <textarea id="mdl-tasks" rows={3} spellCheck={false} value={assignments} aria-describedby="mdl-tasks-hint"
                    onChange={(e) => setAssignments(e.target.value)} />
          <span id="mdl-tasks-hint" className="hint">One <code>task = model</code> per line.</span>
        </div>
      </div>
      {error && <p className="error-text" role="alert">{error}</p>}
      <div className="form-actions">
        <button type="submit" className="button button-primary" disabled={busy}>{busy ? "Saving…" : "Save provider"}</button>
      </div>
    </form>
  );
}
