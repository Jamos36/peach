import { useCallback, useEffect, useState, type ReactNode } from "react";
import { api, ApiError } from "../api/client";
import { DataTable, type Column } from "../components/DataTable";
import { Page } from "../components/ui";

type Load<T> = { state: "loading" } | { state: "ok"; value: T } | { state: "error"; message: string };

function useLoad<T>(fn: (signal: AbortSignal) => Promise<T>): [Load<T>, () => void] {
  const [load, setLoad] = useState<Load<T>>({ state: "loading" });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const ctrl = new AbortController();
    setLoad({ state: "loading" });
    fn(ctrl.signal).then(
      (value) => setLoad({ state: "ok", value }),
      (err: unknown) => {
        if (ctrl.signal.aborted) return;
        const message = err instanceof ApiError ? `${err.code}: ${err.message}` : (err as Error).message;
        setLoad({ state: "error", message });
      },
    );
    return () => ctrl.abort();
  }, [fn, attempt]);
  return [load, useCallback(() => setAttempt((a) => a + 1), [])];
}

function Result<T>({ load, retry, children }: { load: Load<T>; retry: () => void; children: (v: T) => ReactNode }) {
  if (load.state === "loading") return <p className="muted" aria-busy="true">Checking…</p>;
  if (load.state === "error")
    return (
      <p className="error-text" role="alert">
        {load.message} <button type="button" className="link-button" onClick={retry}>Retry</button>
      </p>
    );
  return <>{children(load.value)}</>;
}

type Row = [string, string];
const CONTRACT_COLS: Column<Row>[] = [
  { key: "name", header: "Contract", value: (r) => r[0], render: (r) => <code>{r[0]}</code> },
  { key: "version", header: "Schema version", value: (r) => Number(r[1]), numeric: true },
];
const CAP_COLS: Column<Row>[] = [
  { key: "cap", header: "Capability", value: (r) => r[0], render: (r) => <code>{r[0]}</code> },
  { key: "mods", header: "Would be provided by", value: (r) => r[1] },
];

export function Diagnostics() {
  const [health, retryHealth] = useLoad(api.health);
  const [version, retryVersion] = useLoad(api.version);
  const [caps, retryCaps] = useLoad(api.capabilities);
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
