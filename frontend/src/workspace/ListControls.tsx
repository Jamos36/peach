// Shared filters for the investigations, findings and selections lists (02C): a case, an optional status and the
// table's text filter, all savable as a named view. Restoring a view goes through the server recheck first.

import { useCallback, useId, useState } from "react";
import { api } from "../api/client";
import { useLoad } from "../components/Load";
import type { ListName, ViewFilters } from "./api";
import { SavedViews } from "./SavedViews";

export interface ListFilters {
  case_id?: string;
  status?: string;
  text?: string;
}

/** The filter state of a list. `apply` replaces it wholesale (a restored view never merges with old filters). */
export function useListFilters(): [ListFilters, (patch: ListFilters) => void, (f: ListFilters) => void] {
  const [f, setF] = useState<ListFilters>({});
  const patch = useCallback((p: ListFilters) => setF((cur) => ({ ...cur, ...p })), []);
  return [f, patch, setF];
}

export function matchesListFilters(f: ListFilters, caseId: string, status: string | null): boolean {
  return (!f.case_id || f.case_id === caseId) && (!f.status || f.status === status);
}

export function ListControls({ list, filters, onChange, onApply, statusKey = "status", statuses }: {
  list: ListName;
  filters: ListFilters;
  onChange: (patch: ListFilters) => void;
  onApply: (f: ListFilters) => void;
  /** The saved-view field the status select maps to (investigations use "state"). */
  statusKey?: "status" | "state";
  statuses?: { value: string; label: string }[];
}) {
  const ids = useId();
  const [cases] = useLoad(api.cases);
  const view: ViewFilters = { case_id: filters.case_id, text: filters.text,
    ...(statusKey === "state" ? { state: filters.status } : { status: filters.status }) };
  const apply = (v: ViewFilters) =>
    onApply({ case_id: v.case_id ?? undefined, status: v[statusKey] ?? undefined, text: v.text ?? undefined });
  return (
    <div className="list-controls">
      <form className="inline-form" aria-label="Filters" onSubmit={(e) => e.preventDefault()}>
        <label htmlFor={`${ids}-case`}>Case</label>
        <select id={`${ids}-case`} value={filters.case_id ?? ""} onChange={(e) => onChange({ case_id: e.target.value || undefined })}>
          <option value="">All my cases</option>
          {cases.state === "ok" && cases.value.map((c) => <option key={c.case_id} value={c.case_id}>{c.title}</option>)}
          {/* a restored case filter shows even before (or without) the case list */}
          {filters.case_id && !(cases.state === "ok" && cases.value.some((c) => c.case_id === filters.case_id)) &&
            <option value={filters.case_id}>{filters.case_id}</option>}
        </select>
        {statuses && (
          <>
            <label htmlFor={`${ids}-status`}>{statusKey === "state" ? "State" : "Status"}</label>
            <select id={`${ids}-status`} value={filters.status ?? ""} onChange={(e) => onChange({ status: e.target.value || undefined })}>
              <option value="">Any</option>
              {statuses.map((s) => <option key={s.value} value={s.value}>{s.label}</option>)}
            </select>
          </>
        )}
      </form>
      <SavedViews list={list} filters={view} onApply={apply} />
    </div>
  );
}
