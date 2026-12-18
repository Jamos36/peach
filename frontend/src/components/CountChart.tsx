// A small bar chart of server-measured counts with a table alternative (02C). The chart is one image with a full
// text description; the table lists the same figures. Only counts present in the data are drawn: nothing is
// padded with invented zeros or totals.

import { useId, useState } from "react";

export interface CountRow {
  key: string;
  label: string;
  count: number;
}

export function CountChart({ title, rows, unit }: { title: string; rows: CountRow[]; unit: string }) {
  const [mode, setMode] = useState<"chart" | "table">("chart");
  const id = useId();
  if (rows.length === 0) return null;
  const max = Math.max(...rows.map((r) => r.count), 1);
  const summary = `${title}: ${rows.map((r) => `${r.label} ${r.count} ${unit}`).join(", ")}.`;
  return (
    <figure className="count-chart" aria-labelledby={`${id}-t`}>
      <div className="count-chart-head">
        <figcaption id={`${id}-t`}>{title}</figcaption>
        <span className="view-toggle" role="group" aria-label={`${title}: view`}>
          <button type="button" className="button" aria-pressed={mode === "chart"} onClick={() => setMode("chart")}>Chart</button>
          <button type="button" className="button" aria-pressed={mode === "table"} onClick={() => setMode("table")}>Table</button>
        </span>
      </div>
      <p id={`${id}-d`} className="sr-only">Bar length is proportional to the count. The table view lists the same counts.</p>
      {mode === "chart" ? (
        <div className="count-bars" role="img" aria-label={summary} aria-describedby={`${id}-d`}>
          {rows.map((r) => (
            <div key={r.key} className="count-bar-row" aria-hidden="true">
              <span className="count-bar-label">{r.label}</span>
              <span className="count-bar-track"><span className="count-bar" style={{ width: `${(r.count / max) * 100}%` }} /></span>
              <span className="count-bar-value">{r.count}</span>
            </div>
          ))}
        </div>
      ) : (
        <table className="data-table compact count-table">
          <caption className="sr-only">{title}</caption>
          <thead><tr><th scope="col">{title}</th><th scope="col" className="num">{unit[0]!.toUpperCase() + unit.slice(1)}</th></tr></thead>
          <tbody>
            {rows.map((r) => <tr key={r.key}><td>{r.label}</td><td className="num">{r.count}</td></tr>)}
          </tbody>
        </table>
      )}
    </figure>
  );
}

/** Count rows by a label, in first-seen order. Measured over the given rows only. */
export function countBy<T>(rows: T[], key: (r: T) => string, label: (k: string) => string = (k) => k): CountRow[] {
  const m = new Map<string, number>();
  for (const r of rows) m.set(key(r), (m.get(key(r)) ?? 0) + 1);
  return [...m].map(([k, count]) => ({ key: k, label: label(k), count }));
}
