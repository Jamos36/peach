// Framework coverage (13C): a drillable ATT&CK / ATLAS matrix with data availability, rule implementation,
// validation, observation and analyst confirmation shown separately, a table alternative with every dimension in
// its own column, and a drill panel per technique. Values are the server's; nothing here merges dimensions.

import { useCallback, useId } from "react";
import { Link, useSearchParams } from "react-router";
import {
  frameworks, type Cell, type CellDetail, type FrameworkName, type FrameworkVersions, type Matrix, type SourceAvailability,
} from "../../api/frameworks";
import { DataTable, type Column } from "../../components/DataTable";
import { Result, useLoad } from "../../components/Load";
import { EmptyState, Page, formatTime } from "../../components/ui";
import { cellLabel, DIMENSIONS, indicator, reasonText, type Dimension } from "./model";

const FW_LABEL: Record<FrameworkName, string> = { attack: "ATT&CK", atlas: "ATLAS" };
const FRAMEWORKS: FrameworkName[] = ["attack", "atlas"];

export function Indicator({ cell, dim }: { cell: Cell; dim: Dimension }) {
  const ind = indicator(cell, dim);
  return (
    <span className="fw-ind" data-dim={dim} data-value={ind.value} data-tone={ind.tone} data-pattern={ind.pattern}>
      <span className="fw-glyph" aria-hidden="true">{ind.glyph}</span>
      <span className="fw-label">{ind.label}</span>
      {ind.detail && <span className="fw-detail">{ind.detail}</span>}
    </span>
  );
}

export function FrameworksPage() {
  const [list, retry] = useLoad(frameworks.list);
  return (
    <Page title="Frameworks">
      <p className="muted fw-intro">
        Each dimension is reported on its own and never combined into a score. Importing a framework adds knowledge
        only; source status changes data availability only and never rewrites findings.
      </p>
      <Result load={list} retry={retry}>{(l) => <Coverage list={l} />}</Result>
    </Page>
  );
}

function Coverage({ list }: { list: Record<FrameworkName, FrameworkVersions> }) {
  const [params, setParams] = useSearchParams();
  const imported = FRAMEWORKS.filter((f) => list[f].versions.length > 0);
  const fwParam = params.get("framework") as FrameworkName | null;
  const fw = fwParam && imported.includes(fwParam) ? fwParam : imported[0];
  const ids = { fw: useId(), version: useId(), dim: useId() };
  if (!fw)
    return (
      <EmptyState title="No framework imported">
        <p>Import an operator-supplied ATT&CK or ATLAS snapshot to see coverage. Until then there is nothing to map.</p>
      </EmptyState>
    );
  const version = params.get("version");
  const view = params.get("view") === "table" ? "table" : "grid";
  const dim = (DIMENSIONS.some((d) => d.id === params.get("dim")) ? params.get("dim") : "availability") as Dimension;
  const update = (next: Record<string, string | null>) =>
    setParams((p) => {
      const out = new URLSearchParams(p);
      for (const [k, v] of Object.entries(next)) if (v === null) out.delete(k); else out.set(k, v);
      return out;
    });
  const active = list[fw].active;

  return (
    <>
      <div className="fw-controls">
        <label htmlFor={ids.fw}>Framework</label>
        <select id={ids.fw} value={fw} onChange={(e) => update({ framework: e.target.value, version: null, technique: null })}>
          {imported.map((f) => <option key={f} value={f}>{FW_LABEL[f]}</option>)}
        </select>
        <label htmlFor={ids.version}>Version</label>
        <select id={ids.version} value={version ?? ""} onChange={(e) => update({ version: e.target.value || null, technique: null })}>
          <option value="">{active ? `${active.version} (active)` : "Active"}</option>
          {list[fw].versions.filter((v) => v.version !== active?.version).map((v) => (
            <option key={v.version} value={v.version}>{v.version}</option>
          ))}
        </select>
        <span className="fw-view" role="group" aria-label="View">
          <button type="button" className="button" aria-pressed={view === "grid"} onClick={() => update({ view: null })}>Matrix</button>
          <button type="button" className="button" aria-pressed={view === "table"} onClick={() => update({ view: "table" })}>Table</button>
        </span>
        {view === "grid" && (
          <>
            <label htmlFor={ids.dim}>Dimension</label>
            <select id={ids.dim} value={dim} onChange={(e) => update({ dim: e.target.value })}>
              {DIMENSIONS.map((d) => <option key={d.id} value={d.id}>{d.label}</option>)}
            </select>
          </>
        )}
      </div>
      <MatrixView fw={fw} version={version} view={view} dim={dim} technique={params.get("technique")}
                  select={(id) => update({ technique: id })} />
    </>
  );
}

function MatrixView({ fw, version, view, dim, technique, select }: {
  fw: FrameworkName; version: string | null; view: "grid" | "table"; dim: Dimension; technique: string | null;
  select: (id: string | null) => void;
}) {
  const fn = useCallback((s: AbortSignal) => frameworks.matrix(fw, version, s), [fw, version]);
  const [load, retry] = useLoad(fn);
  return (
    <Result load={load} retry={retry}>
      {(m) => (
        <>
          <Notes m={m} />
          <div className="fw-layout">
            <div className="fw-main">
              {view === "grid" ? <Grid m={m} dim={dim} technique={technique} select={select} />
                : <CellTable m={m} select={select} />}
              <UnmatchedList m={m} />
            </div>
            {technique && m.cells.some((c) => c.external_id === technique) && (
              <Drill fw={fw} version={version} id={technique} close={() => select(null)} />
            )}
          </div>
        </>
      )}
    </Result>
  );
}

function Notes({ m }: { m: Matrix }) {
  const s = m.snapshot;
  return (
    <ul className="fw-notes">
      <li>
        {FW_LABEL[s.framework]} {s.version} {m.active ? "(active)" : "(not the active version)"},{" "}
        <code title="Snapshot SHA-256">{s.sha256.slice(0, 12)}</code>
      </li>
      {m.coverage_config === "config_unset" && (
        <li>Data availability is unknown: the site has no approved data-source mapping (framework_coverage.json).</li>
      )}
      {m.rules_dimensions !== "available" && (
        <li>Rule implementation and validation are unknown: {reasonText(m.rules_dimensions)}.</li>
      )}
    </ul>
  );
}

function Legend({ dim }: { dim: Dimension }) {
  const d = DIMENSIONS.find((x) => x.id === dim)!;
  return <p className="chip-note fw-legend">{d.label}: {d.help} Each cell states its value in words; the symbol and shading repeat it.</p>;
}

function Grid({ m, dim, technique, select }: { m: Matrix; dim: Dimension; technique: string | null; select: (id: string) => void }) {
  const byId = new Map(m.cells.map((c) => [c.external_id, c]));
  const dimLabel = DIMENSIONS.find((d) => d.id === dim)!.label;
  if (m.cells.length === 0) return <p className="muted">This snapshot lists no techniques.</p>;
  return (
    <>
      <Legend dim={dim} />
      <div className="fw-grid" role="group" aria-label={`${FW_LABEL[m.snapshot.framework]} ${m.snapshot.version} matrix: ${dimLabel}`}>
        {m.tactics.map((t) => (
          <section key={t.external_id ?? "none"} className="fw-col" aria-label={t.external_id ? `${t.name} (${t.external_id})` : t.name}>
            <h3>{t.name}{t.external_id && <span className="fw-tid">{t.external_id}</span>}</h3>
            <ul>
              {t.techniques.map((id) => {
                const c = byId.get(id)!;
                return (
                  <li key={id} data-kind={c.kind}>
                    <button type="button" className="fw-cell" aria-pressed={technique === id} aria-label={cellLabel(c, dim)}
                            onClick={() => select(id)}>
                      <span className="fw-cell-head"><code>{id}</code> <span className="fw-name">{c.name}</span></span>
                      <Indicator cell={c} dim={dim} />
                    </button>
                  </li>
                );
              })}
            </ul>
          </section>
        ))}
      </div>
    </>
  );
}

function CellTable({ m, select }: { m: Matrix; select: (id: string) => void }) {
  const dimCol = (dim: Dimension): Column<Cell> => ({
    key: dim, header: DIMENSIONS.find((d) => d.id === dim)!.label,
    value: (c) => indicator(c, dim).label, render: (c) => <Indicator cell={c} dim={dim} />,
  });
  const columns: Column<Cell>[] = [
    { key: "id", header: "Technique", value: (c) => c.external_id,
      render: (c) => <button type="button" className="link-button" onClick={() => select(c.external_id)}>{c.external_id}</button> },
    { key: "name", header: "Name", value: (c) => c.name },
    { key: "tactics", header: "Tactics", value: (c) => c.tactics.join(", ") || null },
    ...DIMENSIONS.map((d) => dimCol(d.id)),
  ];
  return (
    <DataTable caption={`${FW_LABEL[m.snapshot.framework]} ${m.snapshot.version} coverage by technique`} columns={columns}
               rows={m.cells} rowKey={(c) => c.external_id} filterLabel="Filter techniques"
               onRowActivate={(c) => select(c.external_id)}
               empty={<p>This snapshot lists no techniques.</p>} />
  );
}

function UnmatchedList({ m }: { m: Matrix }) {
  if (m.unmatched.length === 0) return null;
  return (
    <section className="panel fw-unmatched" aria-labelledby="fw-unmatched">
      <h2 id="fw-unmatched">Recorded IDs not in this snapshot</h2>
      <p className="chip-note">Rules and findings keep the IDs they were recorded with; they are listed here, not moved.</p>
      <DataTable caption="Recorded IDs not in this snapshot" rows={m.unmatched} rowKey={(u) => u.external_id}
                 empty={null} columns={[
                   { key: "id", header: "ID", value: (u) => u.external_id },
                   { key: "status", header: "In this snapshot", value: (u) => u.retired ?? "absent" },
                   { key: "rules", header: "Rules", value: (u) => u.rules, numeric: true },
                   { key: "findings", header: "Findings", value: (u) => u.findings, numeric: true },
                 ]} />
    </section>
  );
}

// ---- drill ----------------------------------------------------------------------------------------------------

function Drill({ fw, version, id, close }: { fw: FrameworkName; version: string | null; id: string; close: () => void }) {
  const fn = useCallback((s: AbortSignal) => frameworks.cell(fw, id, version, s), [fw, id, version]);
  const [load, retry] = useLoad(fn);
  const headId = useId();
  return (
    <aside className="drawer fw-drill" aria-labelledby={headId}>
      <div className="drawer-head">
        <h2 id={headId}>{id}</h2>
        <button type="button" className="button" onClick={close}>Close</button>
      </div>
      <Result load={load} retry={retry}>{(d) => <DrillBody d={d} />}</Result>
    </aside>
  );
}

const SOURCE_COLUMNS: Column<SourceAvailability>[] = [
  { key: "source", header: "Source", value: (s) => s.name ?? s.source_id },
  { key: "state", header: "State", value: (s) => s.state,
    render: (s) => <>{s.state}{s.reason && <span className="chip-note"> ({reasonText(s.reason)})</span>}</> },
  { key: "observes", header: "Observes", value: (s) => s.observations.join(", ") },
  { key: "success", header: "Last success", value: (s) => s.last_success_at,
    render: (s) => s.last_success_at ? formatTime(s.last_success_at) : <span className="unknown">never</span> },
];

function DrillBody({ d }: { d: CellDetail }) {
  const c = d.cell;
  return (
    <div className="fw-drill-body">
      <section aria-label="Knowledge">
        <h3>Knowledge</h3>
        <p><strong>{c.name}</strong> ({c.kind}{c.parent ? ` of ${c.parent}` : ""}). Tactics: {c.tactics.join(", ") || "none in this snapshot"}.</p>
        <p className="chip-note fw-desc">{d.description}</p>
      </section>
      <section aria-label="Data availability">
        <h3>Data availability</h3>
        <Indicator cell={c} dim="availability" />
        {c.availability.required_any_of.length > 0 && (
          <p className="chip-note">Needs any of: {c.availability.required_any_of.join(", ")}</p>
        )}
        {d.sources.length > 0 && (
          <DataTable caption="Sources for this technique" columns={SOURCE_COLUMNS} rows={d.sources}
                     rowKey={(s) => s.source_id} empty={null} />
        )}
      </section>
      <section aria-label="Rule implementation">
        <h3>Rule implementation</h3>
        <Indicator cell={c} dim="implementation" />
        {d.rules.length > 0 && (
          <ul className="fw-list">
            {d.rules.map((r) => (
              <li key={`${r.kind}:${r.rule_id}`}>
                {r.kind === "mapping_rule" ? "Mapping rule" : "Detection rule"} <code>{r.rule_id}{r.revision ? `@${r.revision}` : ""}</code>{" "}
                {r.name}: {r.state.replace(/_/g, " ")}
              </li>
            ))}
          </ul>
        )}
      </section>
      <section aria-label="Validation">
        <h3>Validation</h3>
        <Indicator cell={c} dim="validation" />
        {d.validation.length > 0 && (
          <ul className="fw-list">
            {d.validation.map((v) => (
              <li key={`${v.rule_id}@${v.revision}`}>
                <code>{v.rule_id}@{v.revision}</code>: {v.replay_ids.length} replays
                {v.replay_ids.length > 0 && <> (<span>{v.replay_ids.join(", ")}</span>)</>}, {v.shadow_runs} shadow runs,{" "}
                {v.shadow_match_days} days with shadow matches
                {v.replays_unevaluated > 0 && `; ${v.replays_unevaluated} replays evaluated no run`}
                {v.shadow_inputs_unavailable > 0 && `; ${v.shadow_inputs_unavailable} shadow runs lacked inputs`}
              </li>
            ))}
          </ul>
        )}
      </section>
      <section aria-label="Observation">
        <h3>Observation</h3>
        <Indicator cell={c} dim="observation" />
        {d.findings.length > 0 && (
          <ul className="fw-list">
            {d.findings.map((f) => (
              <li key={`${f.finding_id}:${f.decision}`}>
                <Link to={`/findings/${encodeURIComponent(f.finding_id)}`}>{f.finding_id}</Link> v{f.version}: {f.decision}
                {!f.snapshot_matches && <span className="chip-note"> (mapped against {f.catalog_version})</span>}
              </li>
            ))}
          </ul>
        )}
      </section>
      <section aria-label="Analyst confirmation">
        <h3>Analyst confirmation</h3>
        <Indicator cell={c} dim="confirmation" />
      </section>
    </div>
  );
}
