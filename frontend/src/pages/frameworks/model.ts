// Text, glyph and pattern for each coverage dimension (13C). Every indicator carries a text label and a glyph; the
// tone (colour) and pattern only repeat what the text says. Unknown stays unknown and is never shown as zero.

import type { Cell } from "../../api/frameworks";

export type Dimension = "availability" | "implementation" | "validation" | "observation" | "confirmation";
export type Tone = "ok" | "warn" | "danger" | "off";
/** Background/border treatment repeating the state without colour (see styles.css .fw-ind[data-pattern]). */
export type Pattern = "solid" | "dotted" | "hatched" | "outline";

export interface Indicator {
  /** Machine value for tests and styling. */
  value: string;
  glyph: string;
  label: string;
  detail: string | null;
  tone: Tone;
  pattern: Pattern;
}

export const DIMENSIONS: { id: Dimension; label: string; help: string }[] = [
  { id: "availability", label: "Data availability", help: "Could a configured source observe it now (site data-source mapping, live source status)." },
  { id: "implementation", label: "Rule implementation", help: "Mapping rules and detection rules naming the technique." },
  { id: "validation", label: "Validation", help: "Replays and shadow runs of those detection rules." },
  { id: "observation", label: "Observation", help: "Findings in your cases with an accepted mapping." },
  { id: "confirmation", label: "Analyst confirmation", help: "Accepted, rejected and pending analyst decisions." },
];

const REASON: Record<string, string> = {
  config_unset: "no approved data-source mapping",
  no_data_source_mapping: "technique not in the data-source mapping",
  no_source_declared: "no source declared for its observations",
  module_unavailable: "module unavailable",
  permission_missing: "requires rules.read",
  disconnected: "disconnected",
  not_contacted: "not contacted yet",
  not_configured: "not configured",
};

export const reasonText = (r: string | null): string | null =>
  r === null ? null : REASON[r] ?? (r.startsWith("module_") ? `module ${r.slice(7).replace(/_/g, " ")}` : r.replace(/_/g, " "));

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

export function indicator(cell: Cell, dim: Dimension): Indicator {
  switch (dim) {
    case "availability": {
      const a = cell.availability;
      const detail = a.state === "unknown" || a.state === "unavailable" ? reasonText(a.reason)
        : a.uncovered.length > 0 ? `no available source for ${a.uncovered.join(", ")}` : null;
      return {
        available: { value: "available", glyph: "●", label: "Available", detail, tone: "ok", pattern: "solid" },
        degraded: { value: "degraded", glyph: "◐", label: "Degraded", detail: detail ?? "a source is disconnected", tone: "warn", pattern: "dotted" },
        unknown: { value: "unknown", glyph: "?", label: "Unknown", detail, tone: "off", pattern: "hatched" },
        unavailable: { value: "unavailable", glyph: "○", label: "Unavailable", detail, tone: "danger", pattern: "outline" },
      }[a.state] as Indicator;
    }
    case "implementation": {
      const i = cell.implementation;
      const n = Object.values(i.counts).reduce((s, x) => s + x, 0);
      return {
        approved: { value: "approved", glyph: "●", label: "Approved rule", detail: plural(n, "rule"), tone: "ok", pattern: "solid" },
        unapproved: { value: "unapproved", glyph: "◐", label: "Not approved", detail: plural(n, "rule"), tone: "warn", pattern: "dotted" },
        none: { value: "none", glyph: "○", label: "No rule", detail: null, tone: "off", pattern: "outline" },
        unknown: { value: "unknown", glyph: "?", label: "Unknown", detail: reasonText(i.reason), tone: "off", pattern: "hatched" },
      }[i.state] as Indicator;
    }
    case "validation": {
      const v = cell.validation;
      const counts = v.replays === null ? null : `${plural(v.replays, "replay")}, ${plural(v.shadow_runs ?? 0, "shadow run")}`;
      return {
        validated: { value: "validated", glyph: "●", label: "Validated", detail: counts, tone: "ok", pattern: "solid" },
        not_validated: { value: "not_validated", glyph: "◐", label: "Not validated", detail: counts, tone: "warn", pattern: "dotted" },
        no_detection_rules: { value: "no_detection_rules", glyph: "○", label: "No detection rule", detail: null, tone: "off", pattern: "outline" },
        unknown: { value: "unknown", glyph: "?", label: "Unknown", detail: reasonText(v.reason), tone: "off", pattern: "hatched" },
      }[v.state] as Indicator;
    }
    case "observation": {
      const o = cell.observation;
      return o.findings > 0
        ? { value: "observed", glyph: "●", label: plural(o.findings, "finding"), detail: `in ${plural(o.cases, "case")}`, tone: "ok", pattern: "solid" }
        : { value: "not_observed", glyph: "○", label: "Not observed", detail: "in your cases", tone: "off", pattern: "outline" };
    }
    case "confirmation": {
      const c = cell.confirmation;
      const total = c.accepted + c.rejected + c.pending;
      const detail = `${c.accepted} accepted · ${c.rejected} rejected · ${c.pending} pending`;
      if (total === 0) return { value: "none", glyph: "○", label: "No decisions", detail: null, tone: "off", pattern: "outline" };
      if (c.accepted > 0) return { value: "accepted", glyph: "●", label: "Accepted", detail, tone: "ok", pattern: "solid" };
      if (c.rejected > 0) return { value: "rejected", glyph: "✕", label: "Rejected only", detail, tone: "danger", pattern: "dotted" };
      return { value: "pending", glyph: "◐", label: "Pending", detail, tone: "warn", pattern: "hatched" };
    }
  }
}

/** One accessible sentence for a cell under one dimension. */
export function cellLabel(cell: Cell, dim: Dimension): string {
  const ind = indicator(cell, dim);
  const name = DIMENSIONS.find((d) => d.id === dim)!.label;
  return `${cell.external_id} ${cell.name}. ${name}: ${ind.label}${ind.detail ? `, ${ind.detail}` : ""}`;
}
