// Pure timeline helpers (10A): UTC day axis, zoom ranges, deviation series and label text.
// Nothing here invents a value: unknown stays null and gaps stay gaps.

import type { ChangePoint, Deviation, Hint, Label, TimelineDay } from "../../api/analysis";

const DAY_MS = 86_400_000;

/** UTC day ("YYYY-MM-DD") of an ISO time. */
export function utcDay(iso: string): string {
  return new Date(iso).toISOString().slice(0, 10);
}

export function addDays(day: string, n: number): string {
  return new Date(Date.parse(`${day}T00:00:00Z`) + n * DAY_MS).toISOString().slice(0, 10);
}

/** Days of a half-open [start, end) interval: every UTC day it touches. */
export function daysOf(start: string, end: string): string[] {
  const out: string[] = [];
  const last = utcDay(new Date(Date.parse(end) - 1).toISOString());
  for (let d = utcDay(start); d <= last; d = addDays(d, 1)) out.push(d);
  return out;
}

/** Inclusive index range [from, to] into the run's day axis. */
export interface ViewRange {
  from: number;
  to: number;
}

export function clampRange(r: ViewRange, n: number): ViewRange {
  const span = Math.min(Math.max(r.to - r.from, 0), n - 1);
  const from = Math.min(Math.max(r.from, 0), n - 1 - span);
  return { from, to: from + span };
}

/** Halve (in) or double (out) the visible span around `focus`; one day to the full interval. */
export function zoom(r: ViewRange, n: number, focus: number, dir: "in" | "out"): ViewRange {
  const span = r.to - r.from + 1;
  const next = dir === "in" ? Math.max(1, Math.floor(span / 2)) : Math.min(n, span * 2);
  const from = Math.round(focus - (next - 1) / 2);
  return clampRange({ from, to: from + next - 1 }, n);
}

export const LABEL_TEXT: Record<Label, string> = {
  scored: "scored z",
  flat_baseline: "flat",
  limited_support: "limited support",
  cold_start: "cold start",
  excluded_gap: "gap (excluded)",
  unavailable: "not measurable",
};

/** Short marker glyph for unscored labels. */
export const LABEL_GLYPH: Partial<Record<Label, string>> = { flat_baseline: "F", limited_support: "L", cold_start: "C" };

export const HINT_TEXT: Record<Hint, string> = {
  telemetry_change: "telemetry change",
  activity_change: "activity change",
  access_change_context: "access change context",
  undetermined: "undetermined",
};

export function seriesKey(d: { feature: string; key: string | null }): string {
  return d.key ? `${d.feature}:${d.key}` : d.feature;
}

export function seriesOptions(devs: Deviation[]): string[] {
  return [...new Set(devs.map(seriesKey))].sort((a, b) => (a === "events" ? -1 : b === "events" ? 1 : a.localeCompare(b)));
}

/** One deviation per (source, day) for the chosen subject and series. */
export function deviationIndex(devs: Deviation[], series: string, subject: string | null): Map<string, Deviation> {
  const out = new Map<string, Deviation>();
  for (const d of devs) {
    if (seriesKey(d) !== series || (subject && d.subject_ref !== subject)) continue;
    for (const src of d.source_ids) out.set(`${src}|${utcDay(d.period.start)}`, d);
  }
  return out;
}

export function deviationText(d: Deviation): string {
  if (d.label === "scored" && d.robust_z !== null) return `z ${fmt(d.robust_z)}`;
  const abs = d.abs_change !== null ? `, change ${fmt(d.abs_change)}` : "";
  return `${LABEL_TEXT[d.label]}${d.label === "excluded_gap" || d.label === "unavailable" ? "" : abs}`;
}

export function changeText(c: ChangePoint): string {
  return `${seriesKey(c)} level shift (${HINT_TEXT[c.classification_hint]}), change ${fmt(c.abs_change)}` +
    (c.effect !== null ? `, effect ${fmt(c.effect)}` : ", effect undefined (flat windows)");
}

export function fmt(n: number): string {
  return Number.isInteger(n) ? String(n) : n.toFixed(Math.abs(n) >= 10 ? 1 : 2);
}

export const COVERAGE_TEXT: Record<TimelineDay["state"], string> = {
  examined: "Examined",
  incomplete: "Incomplete",
  partly_committed: "Partly committed (gap)",
  not_committed: "No coverage (gap)",
};

export function isGap(d: TimelineDay): boolean {
  return d.state === "not_committed" || d.state === "partly_committed";
}

export function examinedText(d: TimelineDay): string | null {
  if (d.examined_by === "aggregate") return "aggregate counts only";
  if (d.examined_by === "mixed") return "partly aggregate counts";
  if (d.examined_by === "detailed") return d.detailed_fallback ? "detailed (fallback scan)" : "detailed";
  return null;
}

/** Plain-text day summary used by the chart's focus readout and titles. */
export function dayText(d: TimelineDay): string {
  const parts = [`${d.day} ${d.source_id}: ${COVERAGE_TEXT[d.state]}`];
  if (!isGap(d)) parts.push(d.events === null ? "count not known per day" : `${d.events} events`);
  const how = examinedText(d);
  if (how) parts.push(how);
  if (d.truncated) parts.push("truncated");
  return parts.join(", ");
}
