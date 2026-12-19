// Multi-resolution timeline model (10B): level of detail by zoom span, UTC bins, coverage cells and breadcrumbs.
// Pure functions. A cell is a gap (not covered), a partial gap, covered with an unknown count, a measured count or
// a measured zero; these never collapse into one another. Nothing here invents a value.

import type { EventRow, Interval } from "../../api/client";
import type { Summary, SummaryWindow, TimelineDay } from "../../api/analysis";

export const SECOND = 1000;
export const MINUTE = 60 * SECOND;
export const HOUR = 60 * MINUTE;
export const DAY = 24 * HOUR;
/** Shortest visible span: ten seconds. */
export const MIN_SPAN = 10 * SECOND;

export type Level = "year" | "month" | "day" | "hour" | "minute" | "second";
/** Where a level's data comes from: stored monthly or daily roll-ups, or a live, bounded read of the visible day. */
export type DataLevel = "monthly" | "daily" | "live";

export const DATA_OF: Record<Level, DataLevel> = {
  year: "monthly", month: "monthly", day: "daily", hour: "live", minute: "live", second: "live",
};

export const LEVEL_TEXT: Record<Level, string> = {
  year: "years", month: "months", day: "days", hour: "hours", minute: "minutes", second: "seconds",
};

export interface View {
  start: number; // ms, UTC
  end: number; // ms, exclusive
}

/** Bin size for the visible span. Live levels (hours and finer) only for spans of one day or less. */
export function levelFor(span: number): Level {
  if (span > 3 * 366 * DAY) return "year";
  if (span > 92 * DAY) return "month";
  if (span > DAY) return "day";
  if (span > 6 * HOUR) return "hour";
  if (span > 10 * MINUTE) return "minute";
  return "second";
}

export function floorTo(t: number, level: Level): number {
  const d = new Date(t);
  if (level === "year") return Date.UTC(d.getUTCFullYear(), 0, 1);
  if (level === "month") return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), 1);
  const size = level === "day" ? DAY : level === "hour" ? HOUR : level === "minute" ? MINUTE : SECOND;
  return Math.floor(t / size) * size;
}

export function nextOf(t: number, level: Level): number {
  const d = new Date(t);
  if (level === "year") return Date.UTC(d.getUTCFullYear() + 1, 0, 1);
  if (level === "month") return Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 1);
  return t + (level === "day" ? DAY : level === "hour" ? HOUR : level === "minute" ? MINUTE : SECOND);
}

export interface Bin {
  start: number;
  end: number;
}

/** UTC bins covering the view, clipped to the view. */
export function binsOf(view: View, level: Level): Bin[] {
  const out: Bin[] = [];
  for (let t = floorTo(view.start, level); t < view.end; t = nextOf(t, level))
    out.push({ start: Math.max(t, view.start), end: Math.min(nextOf(t, level), view.end) });
  return out;
}

export function clampView(v: View, run: View): View {
  const span = Math.min(Math.max(v.end - v.start, MIN_SPAN), run.end - run.start);
  const start = Math.min(Math.max(v.start, run.start), run.end - span);
  return { start, end: start + span };
}

/** Halve (in) or double (out) the span around `focus`. */
export function zoomView(v: View, run: View, focus: number, dir: "in" | "out"): View {
  const span = v.end - v.start;
  const next = dir === "in" ? Math.max(MIN_SPAN, span / 2) : span * 2;
  const f = Math.min(Math.max(focus, v.start), v.end);
  const ratio = span > 0 ? (f - v.start) / span : 0.5;
  return clampView({ start: Math.round(f - next * ratio), end: Math.round(f - next * ratio + next) }, run);
}

export function panView(v: View, run: View, dir: -1 | 1): View {
  const step = Math.max(Math.round((v.end - v.start) / 4), SECOND);
  return clampView({ start: v.start + dir * step, end: v.end + dir * step }, run);
}

/** UTC days ("YYYY-MM-DD") touched by [start, end). */
export function daysTouched(v: View): string[] {
  const out: string[] = [];
  for (let t = floorTo(v.start, "day"); t < v.end; t += DAY) out.push(new Date(t).toISOString().slice(0, 10));
  return out;
}

export const iso = (t: number) => new Date(t).toISOString().replace(".000Z", "Z");

/** Request window of a stored roll-up level, snapped outward to whole months or days and clipped to the run. */
export function rollupWindow(v: View, level: "monthly" | "daily", run: View): View {
  const unit = level === "monthly" ? "month" : "day";
  return { start: Math.max(floorTo(v.start, unit), run.start), end: Math.min(nextOf(floorTo(v.end - 1, unit), unit), run.end) };
}

// Cells ---------------------------------------------------------------------------------------------------------

export type CellState = "counted" | "zero" | "gap" | "partial_gap" | "unknown";

export interface Cell {
  source: string;
  start: number;
  end: number;
  state: CellState;
  /** Measured events (counted / zero), or events read so far at live levels (then `lowerBound`). */
  events: number | null;
  lowerBound: boolean;
  /** Built from finer stored values (e.g. years from months, months from days). */
  aggregated: boolean;
  reason: string | null;
}

export const CELL_TEXT: Record<CellState, string> = {
  counted: "measured",
  zero: "measured zero (covered, no events)",
  gap: "no coverage (gap, not zero)",
  partial_gap: "partly covered (gap inside)",
  unknown: "covered, count not known",
};

export function isGapState(s: CellState): boolean {
  return s === "gap" || s === "partial_gap";
}

/** One stored summary's per-source count as a cell. */
export function summaryCell(s: Summary, source: string): Cell {
  const start = Date.parse(s.period.start), end = Date.parse(s.period.end);
  const c = s.sources.find((x) => x.source_id === source);
  const base = { source, start, end, lowerBound: false, aggregated: false };
  if (!c) return { ...base, state: "unknown", events: null, reason: "source_not_reported" };
  if (c.events !== null) return { ...base, state: c.events === 0 ? "zero" : "counted", events: c.events, reason: null };
  if (c.reason === "not_committed") return { ...base, state: c.windows === 0 ? "gap" : "partial_gap", events: null, reason: c.reason };
  return { ...base, state: "unknown", events: null, reason: c.reason };
}

/** A /timeline day (all subjects of the run) as a cell. */
export function dayCell(d: TimelineDay): Cell {
  const start = Date.parse(`${d.day}T00:00:00Z`);
  const base = { source: d.source_id, start, end: start + DAY, lowerBound: false, aggregated: false };
  if (d.state === "not_committed") return { ...base, state: "gap", events: null, reason: "not_committed" };
  if (d.state === "partly_committed") return { ...base, state: "partial_gap", events: null, reason: "partly_committed" };
  if (d.events === null) return { ...base, state: "unknown", events: null, reason: d.count_note ?? d.state };
  return { ...base, state: d.events === 0 ? "zero" : "counted", events: d.events, reason: d.state === "incomplete" ? "incomplete" : null };
}

/** Combine finer cells into one bin. A gap anywhere keeps the bin a gap (all) or partial gap (some); an unknown
 * part keeps the count unknown; otherwise the measured counts add up. A missing part is unknown. */
export function combine(source: string, bin: Bin, parts: Cell[], expected: number): Cell {
  const base = { source, start: bin.start, end: bin.end, lowerBound: false, aggregated: true };
  if (parts.length === 0) return { ...base, state: "unknown", events: null, reason: "not_reported" };
  const gaps = parts.filter((p) => isGapState(p.state));
  if (gaps.length === parts.length && parts.length >= expected && gaps.every((g) => g.state === "gap"))
    return { ...base, state: "gap", events: null, reason: "not_committed" };
  if (gaps.length > 0) return { ...base, state: "partial_gap", events: null, reason: "gap_inside" };
  if (parts.length < expected || parts.some((p) => p.state === "unknown"))
    return { ...base, state: "unknown", events: null, reason: parts.length < expected ? "not_reported" : parts.find((p) => p.state === "unknown")!.reason };
  const sum = parts.reduce((a, p) => a + (p.events ?? 0), 0);
  return { ...base, state: sum === 0 ? "zero" : "counted", events: sum, reason: null };
}

/** Number of finer units of `unit` inside a bin (calendar days or months). */
export function unitsIn(bin: Bin, unit: "day" | "month"): number {
  let n = 0;
  for (let t = floorTo(bin.start, unit); t < bin.end; t = nextOf(t, unit)) n++;
  return n;
}

/** Cells of every source for the bins of an aggregate level from finer cells (summaries or timeline days). */
export function aggregateCells(bins: Bin[], sources: string[], fine: Cell[], fineUnit: "day" | "month", exact: boolean): Cell[] {
  const out: Cell[] = [];
  for (const s of sources) {
    const mine = fine.filter((c) => c.source === s);
    for (const b of bins) {
      const parts = mine.filter((c) => c.start < b.end && c.end > b.start);
      if (exact && parts.length === 1 && parts[0]!.start <= b.start && parts[0]!.end >= b.end) {
        out.push({ ...parts[0]!, start: b.start, end: b.end });
        continue;
      }
      out.push(combine(s, b, parts, unitsIn(b, fineUnit)));
    }
  }
  return out;
}

/** Share of [start, end) covered by committed windows of `source` (state other than not_committed). */
export function coveredShare(windows: SummaryWindow[], source: string, start: number, end: number): number {
  const spans = windows
    .filter((w) => w.source_id === source && w.state !== "not_committed")
    .map((w) => [Math.max(Date.parse(w.start), start), Math.min(Date.parse(w.end), end)] as const)
    .filter(([a, b]) => b > a)
    .sort((x, y) => x[0] - y[0]);
  let covered = 0, cur = start;
  for (const [a, b] of spans) {
    const lo = Math.max(a, cur);
    if (b > lo) { covered += b - lo; cur = b; }
  }
  return end > start ? covered / (end - start) : 0;
}

export interface LiveDay {
  source: string;
  day: string;
  /** Coverage of the day for this subject: windows from the daily summary, or the run-wide day state. */
  windows: SummaryWindow[] | null;
  dayState: TimelineDay["state"] | null;
  events: EventRow[];
  /** The whole day was read (no further page and not truncated). */
  complete: boolean;
  /** Not requested: the day is not covered for this source. */
  skipped: boolean;
}

/** Live-level cells: coverage from committed windows (or the day state), counts from the events read. */
export function liveCells(bins: Bin[], days: LiveDay[]): Cell[] {
  const out: Cell[] = [];
  for (const d of days) {
    const d0 = Date.parse(`${d.day}T00:00:00Z`);
    for (const b of bins) {
      if (b.end <= d0 || b.start >= d0 + DAY) continue;
      const base = { source: d.source, start: b.start, end: b.end, aggregated: false };
      const share = d.windows ? coveredShare(d.windows, d.source, b.start, b.end)
        : d.dayState === "not_committed" ? 0 : d.dayState === "partly_committed" ? 0.5 : d.dayState ? 1 : -1;
      const n = d.events.filter((e) => { const t = Date.parse(e.timestamp); return t >= b.start && t < b.end; }).length;
      if (share === 0) out.push({ ...base, state: "gap", events: null, lowerBound: false, reason: "not_committed" });
      else if (share < 0) out.push({ ...base, state: "unknown", events: n || null, lowerBound: n > 0, reason: "coverage_not_reported" });
      else if (share < 1) out.push({ ...base, state: "partial_gap", events: n || null, lowerBound: n > 0, reason: "gap_inside" });
      else if (!d.complete) out.push({ ...base, state: n === 0 ? "unknown" : "counted", events: n || null, lowerBound: n > 0, reason: "more_pages" });
      else out.push({ ...base, state: n === 0 ? "zero" : "counted", events: n, lowerBound: false, reason: null });
    }
  }
  return out;
}

export function cellText(c: Cell): string {
  const when = binLabel({ start: c.start, end: c.end });
  const count = c.events === null ? "" : c.lowerBound ? `, at least ${c.events} events read` : `, ${c.events} events`;
  return `${when} ${c.source}: ${CELL_TEXT[c.state]}${count}${c.aggregated ? " (aggregated)" : ""}${c.reason && c.state !== "counted" && c.state !== "zero" ? ` [${c.reason}]` : ""}`;
}

// Labels and breadcrumbs ---------------------------------------------------------------------------------------

export function binLabel(b: Bin, level?: Level): string {
  const s = new Date(b.start).toISOString();
  const lv = level ?? levelFor(b.end - b.start);
  if (lv === "year") return s.slice(0, 4);
  if (lv === "month") return s.slice(0, 7);
  if (lv === "day") return s.slice(0, 10);
  if (lv === "hour") return `${s.slice(0, 10)} ${s.slice(11, 16)}`;
  if (lv === "minute") return `${s.slice(0, 10)} ${s.slice(11, 16)}`;
  return `${s.slice(0, 10)} ${s.slice(11, 19)}`;
}

/** Short tick label for the time axis: below a day the breadcrumb already names the date, so only the time shows. */
export function axisLabel(b: Bin, level: Level): string {
  const s = new Date(b.start).toISOString();
  if (level === "hour" || level === "minute") return s.slice(11, 16);
  if (level === "second") return s.slice(11, 19);
  return binLabel(b, level);
}

/** Every k-th bin, with k chosen so each label (11px axis text, about 6.6 units per character) fits its slot. */
export function axisTicks(bins: Bin[], level: Level, width: number): Bin[] {
  if (bins.length === 0) return bins;
  const need = axisLabel(bins[0]!, level).length * 6.6 + 8;
  const step = Math.max(1, Math.ceil(need / (width / bins.length)));
  return bins.filter((_, i) => i % step === 0);
}

export interface Crumb {
  label: string;
  view: View;
}

/** Breadcrumbs from the whole run down through each calendar unit (year, month, day, hour) containing the view. */
export function breadcrumbs(v: View, run: View): Crumb[] {
  const out: Crumb[] = [{ label: "Whole run", view: run }];
  for (const u of ["year", "month", "day", "hour"] as Level[]) {
    const a = floorTo(v.start, u), b = nextOf(a, u);
    if (v.end > b) break; // the view spans more than one of these units
    const view = { start: Math.max(a, run.start), end: Math.min(b, run.end) };
    if (view.start === run.start && view.end === run.end) continue;
    out.push({ label: binLabel({ start: a, end: b }, u), view });
    if (view.start === v.start && view.end === v.end) break;
  }
  return out;
}

export function spanText(ms: number): string {
  if (ms >= 365 * DAY) return `${(ms / (365.25 * DAY)).toFixed(1)} years`;
  if (ms >= 2 * DAY) return `${Math.round(ms / DAY)} days`;
  if (ms >= 2 * HOUR) return `${Math.round(ms / HOUR)} hours`;
  if (ms >= 2 * MINUTE) return `${Math.round(ms / MINUTE)} minutes`;
  return `${Math.round(ms / SECOND)} seconds`;
}

export function intervalView(i: Interval): View {
  return { start: Date.parse(i.start), end: Date.parse(i.end) };
}
