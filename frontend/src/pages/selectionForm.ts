// Pure form logic for multi-subject selection (05B): the request sent to the server and labels for what the
// server recorded. The server re-checks and records everything; these checks only save a round trip.
import type { ExclusionReason, SelectionMethod, SelectionRequest } from "../api/client";

export type InputMode = "pasted" | "csv" | "random_sample" | "existing_case" | "template";

export const INPUT_MODES: { id: InputMode; label: string }[] = [
  { id: "pasted", label: "Paste IDs" },
  { id: "csv", label: "CSV upload" },
  { id: "random_sample", label: "Random eligible sample" },
  { id: "existing_case", label: "From another case" },
  { id: "template", label: "Template" },
];

export const METHOD_LABEL: Record<SelectionMethod, string> = {
  pasted: "Pasted IDs",
  csv: "CSV list",
  random_sample: "Random eligible sample",
  template: "Template",
  existing_case: "Existing case",
  external_alert: "External alert",
};

export const REASON_LABEL: Record<ExclusionReason, string> = {
  invalid_id: "Not an opaque ID (value not shown)",
  malformed_row: "Malformed CSV row",
  not_in_scope: "Outside the approved scope",
  unresolved_identity: "Not in the authoritative roster",
  unknown_tenure: "Unknown tenure",
  outside_tenure: "Tenure does not cover the as-of date",
  ineligible: "Does not match the eligibility filters",
  invalid_roster_row: "Roster row without a usable ID",
};

/** Client-side cap matching the server's CSV bound (bytes). */
export const MAX_CSV_BYTES = 1_000_000;

export interface SelectionValues {
  mode: InputMode;
  scopeId: string;
  text: string;
  csvColumn: string;
  rosterId: string;
  asOf: string;
  sampleSize: string;
  seed: string;
  /** attribute -> comma-separated allowed values */
  filters: Record<string, string>;
  templateId: string;
  sourceCaseId: string;
}

export const emptySelection = (): SelectionValues => ({
  mode: "pasted", scopeId: "", text: "", csvColumn: "", rosterId: "", asOf: "", sampleSize: "", seed: "",
  filters: {}, templateId: "", sourceCaseId: "",
});

const DAY = /^\d{4}-\d{2}-\d{2}$/;
const WHOLE = /^\d+$/;

/** The selection request, or the first problem as a sentence. */
export function buildSelection(v: SelectionValues, templateIsRandom = false): SelectionRequest | string {
  const base: SelectionRequest = { method: v.mode };
  if (v.scopeId) base.scope_id = v.scopeId;
  const seed = v.seed.trim();
  if (seed && (!WHOLE.test(seed) || !Number.isSafeInteger(Number(seed)))) return "The seed must be a whole number.";
  switch (v.mode) {
    case "pasted":
      if (!v.text.trim()) return "Paste at least one subject ID.";
      return { ...base, text: v.text };
    case "csv":
      if (!v.text) return "Choose a CSV file.";
      return { ...base, text: v.text, ...(v.csvColumn.trim() ? { csv_column: v.csvColumn.trim() } : {}) };
    case "random_sample": {
      if (!v.rosterId) return "Choose a roster.";
      if (!DAY.test(v.asOf)) return "Enter the as-of date.";
      const n = v.sampleSize.trim();
      if (!WHOLE.test(n) || Number(n) < 1 || Number(n) > 1000) return "Enter a sample size from 1 to 1000.";
      const filters: Record<string, string[]> = {};
      for (const [k, raw] of Object.entries(v.filters)) {
        const values = raw.split(",").map((x) => x.trim()).filter(Boolean);
        if (values.length) filters[k] = values;
      }
      return { ...base, roster_id: v.rosterId, as_of: v.asOf, sample_size: Number(n), filters,
               ...(seed ? { seed: Number(seed) } : {}) };
    }
    case "existing_case":
      if (!v.sourceCaseId) return "Choose the case to reuse subjects from.";
      return { ...base, source_case_id: v.sourceCaseId };
    case "template":
      if (!v.templateId) return "Choose a template.";
      if (templateIsRandom && !DAY.test(v.asOf)) return "Enter the as-of date.";
      return { ...base, template_id: v.templateId, ...(templateIsRandom ? { as_of: v.asOf } : {}),
               ...(seed ? { seed: Number(seed) } : {}) };
  }
}
