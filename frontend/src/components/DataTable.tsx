import { useId, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";

export interface Column<T> {
  key: string;
  header: string;
  /** Sort and filter value. null sorts last and reads as unknown. */
  value: (row: T) => string | number | null;
  render?: (row: T) => ReactNode;
  numeric?: boolean;
}

interface Props<T> {
  caption: string;
  columns: Column<T>[];
  rows: T[];
  rowKey: (row: T) => string;
  /** Shown when `rows` is empty. Required so every table states what to do next. */
  empty: ReactNode;
  initialSort?: { key: string; dir: "ascending" | "descending" };
  filterLabel?: string;
  onRowActivate?: (row: T) => void;
  /** Controlled text filter (saved views, 02C); internal state when absent. */
  filter?: string;
  onFilterChange?: (text: string) => void;
}

const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

function compare(a: string | number | null, b: string | number | null): number {
  if (a === b) return 0;
  if (a === null) return 1;
  if (b === null) return -1;
  if (typeof a === "number" && typeof b === "number") return a - b;
  return collator.compare(String(a), String(b));
}

export function DataTable<T>({ caption, columns, rows, rowKey, empty, initialSort, filterLabel, onRowActivate, ...p }: Props<T>) {
  const [sort, setSort] = useState(initialSort ?? null);
  const [ownFilter, setOwnFilter] = useState("");
  const filter = p.filter ?? ownFilter;
  const setFilter = p.onFilterChange ?? setOwnFilter;
  const [active, setActive] = useState(0);
  const bodyRef = useRef<HTMLTableSectionElement>(null);
  const filterId = useId();

  const visible = useMemo(() => {
    const needle = filter.trim().toLowerCase();
    let out = needle
      ? rows.filter((r) => columns.some((c) => String(c.value(r) ?? "").toLowerCase().includes(needle)))
      : rows;
    const col = sort && columns.find((c) => c.key === sort.key);
    if (sort && col) {
      const sign = sort.dir === "ascending" ? 1 : -1;
      out = [...out].sort((a, b) => {
        const va = col.value(a), vb = col.value(b);
        // Unknown values stay last in both directions.
        if (va === null || vb === null) return compare(va, vb);
        return sign * compare(va, vb);
      });
    }
    return out;
  }, [rows, columns, sort, filter]);

  const current = Math.min(active, Math.max(visible.length - 1, 0));

  function toggle(key: string) {
    setSort((s) => ({ key, dir: s?.key === key && s.dir === "ascending" ? "descending" : "ascending" }));
  }

  function focusRow(i: number) {
    const next = Math.max(0, Math.min(i, visible.length - 1));
    setActive(next);
    bodyRef.current?.querySelectorAll<HTMLTableRowElement>("tr")[next]?.focus();
  }

  function onKey(e: KeyboardEvent<HTMLTableRowElement>, i: number, row: T) {
    const moves: Record<string, number> = { ArrowDown: i + 1, ArrowUp: i - 1, Home: 0, End: visible.length - 1 };
    const target = moves[e.key];
    if (target !== undefined) {
      e.preventDefault();
      focusRow(target);
    } else if (e.key === "Enter" && onRowActivate && e.target === e.currentTarget) {
      onRowActivate(row);
    }
  }

  return (
    <div className="table-block">
      {filterLabel && rows.length > 0 && (
        <div className="table-toolbar">
          <label htmlFor={filterId}>{filterLabel}</label>
          <input id={filterId} type="search" value={filter} onChange={(e) => setFilter(e.target.value)} />
        </div>
      )}
      {rows.length === 0 ? (
        <div className="table-empty">{empty}</div>
      ) : (
        <div className="table-scroll">
          <table className="data-table">
            <caption className="sr-only">{caption}</caption>
            <thead>
              <tr>
                {columns.map((c) => (
                  <th key={c.key} scope="col" aria-sort={sort?.key === c.key ? sort.dir : undefined}
                      className={c.numeric ? "num" : undefined}>
                    <button type="button" className="sort" onClick={() => toggle(c.key)}>
                      {c.header}
                      <span className="sort-mark" aria-hidden="true" data-dir={sort?.key === c.key ? sort.dir : "none"} />
                    </button>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody ref={bodyRef}>
              {visible.map((row, i) => (
                <tr key={rowKey(row)} tabIndex={i === current ? 0 : -1} onFocus={() => setActive(i)}
                    onKeyDown={(e) => onKey(e, i, row)}>
                  {columns.map((c) => (
                    <td key={c.key} className={c.numeric ? "num" : undefined}>
                      {c.render ? c.render(row) : (c.value(row) ?? <span className="unknown">unknown</span>)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
          {visible.length === 0 && (
            <p className="table-empty" role="status">
              No rows match “{filter}”.{" "}
              <button type="button" className="link-button" onClick={() => setFilter("")}>Clear filter</button>
            </p>
          )}
        </div>
      )}
    </div>
  );
}
