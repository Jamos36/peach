// Data for the visible window at its level of detail (10B). Only the visible window is requested: stored monthly
// or daily roll-ups for years, months and days; a bounded live page per source and UTC day for hours and finer
// (more pages on request). Uncovered source days are never read: they are gaps. Results are cached per request.

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { analysis, type SummariesView, type TimelineDay } from "../../api/analysis";
import { describeError, type EventPage, type EventRow } from "../../api/client";
import {
  aggregateCells, binsOf, DATA_OF, dayCell, daysTouched, iso, levelFor, liveCells, rollupWindow, summaryCell,
  type Bin, type Cell, type DataLevel, type Level, type LiveDay, type View,
} from "./lod";

export const LIVE_PAGE = 200;

type Entry<T> = { state: "loading" } | { state: "ok"; value: T } | { state: "error"; code: string };
interface Pages { events: EventRow[]; next: string | null; truncated: boolean; expired: string | null; loadingMore: boolean }

export interface LevelData {
  level: Level;
  dataLevel: DataLevel;
  bins: Bin[];
  cells: Cell[];
  /** summaries: per subject from stored roll-ups; timeline: run-wide daily counts (all subjects); live: read now. */
  origin: "summaries" | "timeline" | "live";
  aggregated: boolean;
  loading: boolean;
  notes: string[];
  events: EventRow[];
  live: LiveDay[];
  more: { source: string; day: string }[];
  loadMore: (source: string, day: string) => void;
}

export function useLevelData(p: {
  job: string; subject: string; subjects: string[]; sources: string[]; run: View; view: View; days: TimelineDay[];
}): LevelData {
  const { job, subject, sources, run, view } = p;
  const level = levelFor(view.end - view.start);
  const dataLevel = DATA_OF[level];
  const cache = useRef(new Map<string, Entry<unknown>>());
  const [, setTick] = useState(0);
  const bump = useCallback(() => setTick((t) => t + 1), []);

  const dayState = useMemo(() => new Map(p.days.map((d) => [`${d.source_id}|${d.day}`, d])), [p.days]);

  // Requests needed for this view --------------------------------------------------------------------------
  const rollup = dataLevel === "live" ? null : rollupWindow(view, dataLevel, run);
  const rollupKey = rollup ? `${dataLevel}|${subject}|${rollup.start}|${rollup.end}` : null;
  const liveDays = dataLevel === "live" ? daysTouched(view) : [];

  const fetchOnce = useCallback(<T,>(key: string, fn: () => Promise<T>) => {
    if (cache.current.has(key)) return;
    cache.current.set(key, { state: "loading" });
    fn().then(
      (value) => { cache.current.set(key, { state: "ok", value }); bump(); },
      (err: unknown) => { cache.current.set(key, { state: "error", code: describeError(err).code }); bump(); },
    );
  }, [bump]);

  const liveKey = liveDays.join(",");
  useEffect(() => {
    if (rollup && rollupKey) {
      fetchOnce(rollupKey, () => analysis.summaries(job, { level: dataLevel as "daily" | "monthly", subject, from: iso(rollup.start), to: iso(rollup.end) }));
      return;
    }
    for (const day of liveDays) {
      const d0 = Date.parse(`${day}T00:00:00Z`);
      const lo = Math.max(d0, run.start), hi = Math.min(d0 + 86_400_000, run.end);
      fetchOnce(`daily|${subject}|${lo}|${hi}`, () => analysis.summaries(job, { level: "daily", subject, from: iso(lo), to: iso(hi) }));
      for (const s of sources) {
        if (dayState.get(`${s}|${day}`)?.state === "not_committed") continue; // a gap: nothing to read
        const key = `events|${s}|${day}`;
        if (cache.current.has(key)) continue;
        cache.current.set(key, { state: "loading" });
        analysis.events(job, { source: s, window: day, limit: LIVE_PAGE }).then(
          (pg) => { cache.current.set(key, { state: "ok", value: pages(pg) }); bump(); },
          (err: unknown) => { cache.current.set(key, { state: "error", code: describeError(err).code }); bump(); },
        );
      }
    }
  }, [job, subject, rollupKey, liveKey, sources.join(","), dayState]);

  const loadMore = useCallback((source: string, day: string) => {
    const key = `events|${source}|${day}`;
    const e = cache.current.get(key) as Entry<Pages> | undefined;
    if (e?.state !== "ok" || !e.value.next || e.value.loadingMore) return;
    const prev = e.value;
    cache.current.set(key, { state: "ok", value: { ...prev, loadingMore: true } });
    bump();
    analysis.events(job, { source, window: day, cursor: prev.next!, limit: LIVE_PAGE }).then(
      (pg) => { const n = pages(pg); cache.current.set(key, { state: "ok", value: { ...n, events: [...prev.events, ...n.events] } }); bump(); },
      () => { cache.current.set(key, { state: "ok", value: { ...prev, loadingMore: false } }); bump(); },
    );
  }, [job, bump]);

  // Cells ----------------------------------------------------------------------------------------------------
  const bins = binsOf(view, level);
  const notes: string[] = [];
  const get = <T,>(key: string) => cache.current.get(key) as Entry<T> | undefined;

  if (dataLevel !== "live") {
    const e = rollupKey ? get<SummariesView>(rollupKey) : undefined;
    const fineUnit = dataLevel === "monthly" ? "month" : "day";
    if (!e || e.state === "loading")
      return { level, dataLevel, bins, cells: [], origin: "summaries", aggregated: false, loading: true, notes, events: [], live: [], more: [], loadMore };
    if (e.state === "ok" && e.value.state === "available") {
      const fine = e.value.summaries.flatMap((s) => sources.map((src) => summaryCell(s, src)));
      const exact = level === "month" || level === "day";
      if (e.value.window_clipped) notes.push("Window clipped to the run interval.");
      return { level, dataLevel, bins, cells: aggregateCells(bins, sources, fine, fineUnit, exact), origin: "summaries",
               aggregated: level === "year", loading: false, notes, events: [], live: [], more: [], loadMore };
    }
    notes.push(e.state === "error"
      ? `Per-subject summaries are not available (${e.code}); showing the run's daily counts for all subjects.`
      : `Per-subject summaries are ${e.value.state}${e.value.reason ? ` (${e.value.reason})` : ""}; showing the run's daily counts for all subjects.`);
    const fine = p.days.map(dayCell).filter((c) => c.end > view.start && c.start < view.end);
    return { level, dataLevel, bins, cells: aggregateCells(bins, sources, fine, "day", level === "day"), origin: "timeline",
             aggregated: level !== "day", loading: false, notes, events: [], live: [], more: [], loadMore };
  }

  // Live: hours, minutes, seconds of at most two UTC days.
  let loading = false;
  const live: LiveDay[] = [];
  const more: { source: string; day: string }[] = [];
  const directIds = new Set(p.subjects);
  const all: EventRow[] = [];
  for (const day of liveDays) {
    const d0 = Date.parse(`${day}T00:00:00Z`);
    const sum = get<SummariesView>(`daily|${subject}|${Math.max(d0, run.start)}|${Math.min(d0 + 86_400_000, run.end)}`);
    if (!sum || sum.state === "loading") loading = true;
    const windows = sum?.state === "ok" && sum.value.state === "available" ? sum.value.summaries.flatMap((s) => s.windows) : null;
    if (sum && sum.state !== "loading" && !windows && !notes.some((n) => n.startsWith("Subject coverage")))
      notes.push("Subject coverage windows are not available; coverage shown is the run's day state.");
    for (const s of sources) {
      const ds = dayState.get(`${s}|${day}`)?.state ?? null;
      if (ds === "not_committed") {
        live.push({ source: s, day, windows, dayState: ds, events: [], complete: true, skipped: true });
        continue;
      }
      const e = get<Pages>(`events|${s}|${day}`);
      if (!e || e.state === "loading") { loading = true; live.push({ source: s, day, windows, dayState: ds, events: [], complete: false, skipped: false }); continue; }
      if (e.state === "error") {
        notes.push(`${s} ${day}: live read failed (${e.code}).`);
        live.push({ source: s, day, windows, dayState: ds, events: [], complete: false, skipped: false });
        continue;
      }
      if (e.value.expired) notes.push(`${s} ${day}: ${e.value.expired}; records can no longer be read.`);
      if (e.value.next) more.push({ source: s, day });
      all.push(...e.value.events);
      live.push({ source: s, day, windows, dayState: ds, events: e.value.events, complete: !e.value.next && !e.value.truncated && !e.value.expired, skipped: false });
    }
  }
  // Filter to the subject when the source reports approved subject ids directly; otherwise say so.
  const direct = all.length > 0 && all.every((e) => e.subject_ref !== null && directIds.has(e.subject_ref));
  const mine = (rows: EventRow[]) => (direct && p.subjects.length > 1 ? rows.filter((e) => e.subject_ref === subject) : rows);
  if (!direct && all.length > 0 && p.subjects.length > 1) notes.push("Live events carry source subject references; showing all subjects of the run.");
  const scoped = live.map((d) => ({ ...d, events: mine(d.events) }));
  const visible = scoped.flatMap((d) => d.events).filter((e) => { const t = Date.parse(e.timestamp); return t >= view.start && t < view.end; })
    .sort((a, b) => a.timestamp.localeCompare(b.timestamp));
  return { level, dataLevel, bins, cells: liveCells(bins, scoped), origin: "live", aggregated: false, loading, notes,
           events: visible, live: scoped, more, loadMore };
}

function pages(pg: EventPage): Pages {
  return { events: pg.events, next: pg.next_cursor, truncated: pg.truncated, expired: pg.state === "expired" ? pg.reason ?? "expired" : null, loadingMore: false };
}
