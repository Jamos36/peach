// Read-only estimate panel shared by single- and multi-subject launches. Measured figures only; unknown stays unknown.
import { useId, type ReactNode } from "react";
import type { EstimateView } from "../api/client";
import { Chip } from "../components/ui";

const BYTES = new Intl.NumberFormat(undefined);

function Measured({ value, unit }: { value: number | null; unit?: string }) {
  if (value === null) return <span className="unknown">Unknown</span>;
  return <span className="tabular">{BYTES.format(value)}{unit ? ` ${unit}` : ""}</span>;
}

const FIGURE_LABEL: Record<string, string> = { rows: "rows", transfer_bytes: "transfer bytes", queries: "queries" };

/** Read-only estimate of one source (05A); `title` names it when several sources are estimated (21B). */
export function EstimatePanel({ view, title = "Estimate", children }: { view: EstimateView; title?: string; children?: ReactNode }) {
  const id = useId();
  return (
    <section className="panel" aria-labelledby={id}>
      <h2 id={id}>{title} {view.test && <Chip tone="off">Test run</Chip>}</h2>
      <dl className="facts">
        <dt>Rows</dt><dd><Measured value={view.rows} /></dd>
        <dt>Transfer</dt><dd><Measured value={view.transfer_bytes} unit="bytes" /></dd>
        <dt>Queries</dt><dd><Measured value={view.queries} /></dd>
        <dt>UTC day windows</dt><dd className="tabular">{view.windows}</dd>
        <dt>Measured by</dt><dd>{view.basis.join("; ")}</dd>
      </dl>
      {view.unknown.length > 0 && (
        <p className="unknowns">
          Not measured by this source: {view.unknown.map((u) => FIGURE_LABEL[u] ?? u).join(", ")}. They stay
          unknown; the run does not assume a value.
        </p>
      )}
      {view.truncated && <p className="unknowns">A read bound cut the count short, so the row total is unknown.</p>}
      {view.warnings.length > 0 && (
        <ul className="check-list">
          {view.warnings.map((w) => (
            <li key={w.code}><Chip tone="warn">{w.code}</Chip> <span className="chip-note">{w.message}</span></li>
          ))}
        </ul>
      )}
      {children}
    </section>
  );
}
