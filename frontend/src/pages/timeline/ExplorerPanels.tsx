// Explorer side panels (10B): analyst notes (their own layer; never evidence), date comparison of two windows and
// side-by-side comparison of two subjects of the same run.

import { useState, type FormEvent } from "react";
import {
  analysis, type Annotation, type BeforeAfterView, type ChangePoint, type SubjectComparisonView, type Summary, type TimelineDay,
} from "../../api/analysis";
import { describeError } from "../../api/client";
import { ErrorText } from "../../components/ui";
import {
  aggregateCells, binLabel, CELL_TEXT, combine, DAY, dayCell, iso, isGapState, summaryCell, type Cell, type View,
} from "./lod";
import { fmt, seriesKey } from "./model";

type Err = { code: string; message: string; fields: string[] } | null;

// Notes ------------------------------------------------------------------------------------------------------

export function NotesPanel({ job, subject, sources, view, cursor, notes, error, onChanged }: {
  job: string; subject: string; sources: string[]; view: View; cursor: number | null; notes: Annotation[]; error: unknown; onChanged: () => void;
}) {
  const [text, setText] = useState("");
  const [at, setAt] = useState<"window" | "cursor">("window");
  const [whole, setWhole] = useState(false);
  const [source, setSource] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<Err>(null);
  const [editing, setEditing] = useState<{ id: string; text: string; version: number } | null>(null);

  async function add(e: FormEvent) {
    e.preventDefault();
    if (!text.trim()) return;
    setBusy(true);
    setErr(null);
    try {
      const point = at === "cursor" && cursor !== null;
      await analysis.addAnnotation(job, {
        text, start: iso(Math.floor(point ? cursor! : view.start)), end: point ? null : iso(view.end),
        subject_ref: whole ? null : subject, source_id: source || null,
      });
      setText("");
      onChanged();
    } catch (x) {
      setErr(describeError(x));
    } finally {
      setBusy(false);
    }
  }
  async function act(fn: () => Promise<unknown>) {
    setErr(null);
    try {
      await fn();
      setEditing(null);
      onChanged();
    } catch (x) {
      setErr(describeError(x));
    }
  }

  return (
    <section className="ex-panel ex-layer-note" aria-labelledby="ex-notes-h">
      <h3 id="ex-notes-h" className="section-title">Analyst notes</h3>
      <p className="hint">Your own notes on a time point or window, kept with the case. They are never evidence and change no record, count or finding.</p>
      <p className="hint">Timeline notes can be edited and deleted; case notes are append-only (a correction is added as a new note).</p>
      <form className="stack" onSubmit={add}>
        <label className="field">Note
          <textarea value={text} onChange={(e) => setText(e.target.value)} maxLength={2000} rows={2} required />
        </label>
        <div className="inline-form">
          <label><input type="radio" name="ex-note-at" checked={at === "window"} onChange={() => setAt("window")} /> Visible window</label>
          <label><input type="radio" name="ex-note-at" checked={at === "cursor"} onChange={() => setAt("cursor")} disabled={cursor === null} /> Cursor time{cursor !== null ? ` (${iso(Math.floor(cursor))})` : ""}</label>
          <label><input type="checkbox" checked={whole} onChange={(e) => setWhole(e.target.checked)} /> Whole run, not only {subject}</label>
          <label>Source <select value={source} onChange={(e) => setSource(e.target.value)}>
            <option value="">all</option>
            {sources.map((s) => <option key={s}>{s}</option>)}
          </select></label>
          <button type="submit" className="button button-primary" disabled={busy || !text.trim()}>Add note</button>
        </div>
      </form>
      {err && <p className="error-text" role="alert"><ErrorText error={err} /></p>}
      {error ? <p className="error-text"><ErrorText error={describeError(error)} /></p> : null}
      <ul className="plain-list ex-note-list" aria-label="Notes in the visible window">
        {notes.length === 0 && <li className="muted">No notes in the visible window.</li>}
        {notes.map((n) => (
          <li key={n.annotation_id} data-note={n.annotation_id}>
            <span className="tabular">{n.start.replace("T", " ").slice(0, 19)}{n.end ? ` to ${n.end.replace("T", " ").slice(0, 19)}` : ""} UTC</span>
            {" "}<span className="muted">{n.subject_ref ?? "whole run"}{n.source_id ? `, ${n.source_id}` : ""} · {n.author_name ?? n.author}{n.version > 1 ? ` · edited` : ""}</span>
            {editing?.id === n.annotation_id ? (
              <form className="inline-form" onSubmit={(e) => { e.preventDefault(); void act(() => analysis.editAnnotation(job, n.annotation_id, editing.text, editing.version)); }}>
                <label className="sr-only" htmlFor={`edit-${n.annotation_id}`}>Edit note</label>
                <input id={`edit-${n.annotation_id}`} value={editing.text} maxLength={2000} onChange={(e) => setEditing({ ...editing, text: e.target.value })} />
                <button type="submit" className="button" disabled={!editing.text.trim()}>Save</button>
                <button type="button" className="link-button" onClick={() => setEditing(null)}>Cancel</button>
              </form>
            ) : (
              <>
                <p className="ex-note-text">{n.text}</p>
                <button type="button" className="link-button" onClick={() => setEditing({ id: n.annotation_id, text: n.text, version: n.version })}>Edit</button>{" "}
                <button type="button" className="link-button" onClick={() => void act(() => analysis.deleteAnnotation(job, n.annotation_id))}>Delete</button>
              </>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

// Date comparison ---------------------------------------------------------------------------------------------

interface WindowPick { from: string; to: string } // UTC days, inclusive

export interface WindowSummary {
  days: number;
  covered: number; // days with a measured count for every source
  gaps: number; // days with a gap in at least one source
  unknown: number; // covered days whose count is not known
  events: number | null; // sum of measured counts; null when any day is not measured
  measuredEvents: number; // sum over measured days only
}

/** Day-level statistics of one window over all sources. Gap days are counted, never filled. */
export function windowSummary(dayCells: Cell[], sources: string[], days: string[]): WindowSummary {
  let covered = 0, gaps = 0, unknown = 0, measured = 0;
  for (const d of days) {
    const t = Date.parse(`${d}T00:00:00Z`);
    const parts = dayCells.filter((c) => c.start <= t && c.end > t);
    const c = combine("all", { start: t, end: t + DAY }, parts, sources.length);
    if (isGapState(c.state)) gaps++;
    else if (c.state === "unknown") unknown++;
    else { covered++; measured += c.events ?? 0; }
  }
  return { days: days.length, covered, gaps, unknown, events: gaps === 0 && unknown === 0 ? measured : null, measuredEvents: measured };
}

function daysBetween(from: string, to: string): string[] {
  const out: string[] = [];
  for (let t = Date.parse(`${from}T00:00:00Z`); t <= Date.parse(`${to}T00:00:00Z`); t += DAY) out.push(new Date(t).toISOString().slice(0, 10));
  return out;
}

const dayOf = (t: number) => new Date(t).toISOString().slice(0, 10);

export function ComparePanel({ job, subject, sources, run, view, days, changes }: {
  job: string; subject: string; sources: string[]; run: View; view: View; days: TimelineDay[]; changes: ChangePoint[];
}) {
  const visible: WindowPick = { from: dayOf(view.start), to: dayOf(view.end - 1) };
  const [a, setA] = useState<WindowPick>(visible);
  const [b, setB] = useState<WindowPick>(visible);
  const [cp, setCp] = useState<number>(-1);
  const [result, setResult] = useState<{ a: WindowSummary; b: WindowSummary; origin: string; ba: BeforeAfterView | null; baError: Err } | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<Err>(null);
  const runFirst = dayOf(run.start), runLast = dayOf(run.end - 1);

  function aroundChange(i: number) {
    setCp(i);
    const c = changes[i];
    if (!c) return;
    const t = Date.parse(`${c.day}T00:00:00Z`);
    setA({ from: dayOf(Math.max(run.start, t - 14 * DAY)), to: dayOf(Math.max(run.start, t - DAY)) });
    setB({ from: c.day, to: dayOf(Math.min(run.end - 1, t + 13 * DAY)) });
  }

  async function stats(w: WindowPick): Promise<{ s: WindowSummary; origin: string }> {
    const list = daysBetween(w.from, w.to);
    try {
      const v = await analysis.summaries(job, { level: "daily", subject, from: `${w.from}T00:00:00Z`, to: iso(Date.parse(`${w.to}T00:00:00Z`) + DAY) });
      if (v.state === "available")
        return { s: windowSummary(v.summaries.flatMap((x: Summary) => sources.map((src) => summaryCell(x, src))), sources, list), origin: `stored daily summaries of ${subject}` };
    } catch { /* fall back below */ }
    const cells = aggregateCells(list.map((d) => ({ start: Date.parse(`${d}T00:00:00Z`), end: Date.parse(`${d}T00:00:00Z`) + DAY })), sources,
                                 days.map(dayCell), "day", true);
    return { s: windowSummary(cells, sources, list), origin: "the run's daily counts (all subjects)" };
  }

  async function compare(e: FormEvent) {
    e.preventDefault();
    setErr(null);
    if (a.from > a.to || b.from > b.to) { setErr({ code: "window_order", message: "Each window needs From on or before To.", fields: [] }); return; }
    setBusy(true);
    try {
      const [sa, sb] = await Promise.all([stats(a), stats(b)]);
      let ba: BeforeAfterView | null = null, baError: Err = null;
      const c = changes[cp];
      if (c) {
        try {
          ba = await analysis.compare(job, { feature: c.feature, key: c.key, subject, source: c.source_id, anchor: c.day,
            before: daysBetween(a.from, a.to).length, after: daysBetween(b.from, b.to).length });
        } catch (x) { baError = describeError(x); }
      }
      setResult({ a: sa.s, b: sb.s, origin: sa.origin, ba, baError });
    } finally {
      setBusy(false);
    }
  }

  const pick = (label: string, w: WindowPick, set: (w: WindowPick) => void) => (
    <fieldset className="inline-form">
      <legend>{label}</legend>
      <label>From <input type="date" aria-label={`${label} from`} value={w.from} min={runFirst} max={runLast} onChange={(e) => set({ ...w, from: e.target.value })} /></label>
      <label>To <input type="date" aria-label={`${label} to`} value={w.to} min={runFirst} max={runLast} onChange={(e) => set({ ...w, to: e.target.value })} /></label>
      <button type="button" className="link-button" onClick={() => set(visible)}>Use visible window</button>
    </fieldset>
  );
  const row = (k: string, fa: string | number, fb: string | number) => <tr key={k}><th scope="row">{k}</th><td className="num">{fa}</td><td className="num">{fb}</td></tr>;

  return (
    <section className="ex-panel" aria-labelledby="ex-cmp-h">
      <h3 id="ex-cmp-h" className="section-title">Compare two date windows</h3>
      <form className="stack" onSubmit={compare}>
        {changes.length > 0 && (
          <label>Around a change point{" "}
            <select value={cp} onChange={(e) => aroundChange(Number(e.target.value))}>
              <option value={-1}>none</option>
              {changes.map((c, i) => <option key={i} value={i}>{c.day} {c.source_id} {seriesKey(c)}</option>)}
            </select>
          </label>
        )}
        {pick("Window A", a, setA)}
        {pick("Window B", b, setB)}
        <div><button type="submit" className="button button-primary" disabled={busy}>Compare</button></div>
      </form>
      {err && <p className="error-text" role="alert"><ErrorText error={err} /></p>}
      {result && (
        <>
          <table className="data-table ex-compare" aria-label="Window comparison">
            <thead><tr><th>UTC days</th><th className="num">A: {a.from} to {a.to}</th><th className="num">B: {b.from} to {b.to}</th></tr></thead>
            <tbody>
              {row("Days", result.a.days, result.b.days)}
              {row("Measured days", result.a.covered, result.b.covered)}
              {row("Days with a coverage gap", result.a.gaps, result.b.gaps)}
              {row("Covered, count unknown", result.a.unknown, result.b.unknown)}
              {row("Events (all days measured)", result.a.events ?? "unknown", result.b.events ?? "unknown")}
              {row("Events on measured days", result.a.measuredEvents, result.b.measuredEvents)}
              {row("Per measured day", result.a.covered ? fmt(result.a.measuredEvents / result.a.covered) : "unknown", result.b.covered ? fmt(result.b.measuredEvents / result.b.covered) : "unknown")}
            </tbody>
          </table>
          <p className="hint">From {result.origin}. Gap days are counted, never filled; “unknown” is not zero.</p>
          {result.ba?.comparison && (
            <table className="data-table ex-compare" aria-label="Change point series comparison">
              <caption>{seriesKey(result.ba.comparison)} on {result.ba.comparison.source_id}, anchor {result.ba.comparison.anchor} ({result.ba.comparison.comparator})</caption>
              <thead><tr><th>Stored daily values</th><th className="num">Before</th><th className="num">After</th></tr></thead>
              <tbody>
                {row("Values used", result.ba.comparison.before.n, result.ba.comparison.after.n)}
                {row("Median", result.ba.comparison.before.median ?? "unknown", result.ba.comparison.after.median ?? "unknown")}
                {row("MAD", result.ba.comparison.before.mad ?? "unknown", result.ba.comparison.after.mad ?? "unknown")}
                {row("Gap days", result.ba.comparison.before.gaps.length, result.ba.comparison.after.gaps.length)}
                {row("Covered share", fmt(result.ba.comparison.before.covered_share), fmt(result.ba.comparison.after.covered_share))}
              </tbody>
            </table>
          )}
          {result.ba && !result.ba.comparison && <p className="muted">Series comparison: {result.ba.state}.</p>}
          {result.baError && <p className="error-text"><ErrorText error={result.baError} /></p>}
        </>
      )}
    </section>
  );
}

// Subject comparison ------------------------------------------------------------------------------------------

export function SubjectCompare({ job, subjects, sources }: { job: string; subjects: string[]; sources: string[] }) {
  const [a, setA] = useState(subjects[0] ?? "");
  const [b, setB] = useState(subjects[1] ?? "");
  const [level, setLevel] = useState<"monthly" | "daily">("monthly");
  const [res, setRes] = useState<SubjectComparisonView | null>(null);
  const [err, setErr] = useState<Err>(null);
  const [busy, setBusy] = useState(false);

  async function go(e: FormEvent) {
    e.preventDefault();
    setErr(null);
    setBusy(true);
    try {
      setRes(await analysis.compareSubjects(job, { subjects: [a, b], level }));
    } catch (x) {
      setErr(describeError(x));
    } finally {
      setBusy(false);
    }
  }
  const cellOf = (s: Summary) => combine("all", { start: Date.parse(s.period.start), end: Date.parse(s.period.end) }, sources.map((src) => summaryCell(s, src)), sources.length);
  const show = (s: Summary | undefined) => {
    if (!s) return <span className="unknown">not reported</span>;
    const c = cellOf(s);
    return <span data-state={c.state}>{c.events !== null ? c.events : <span className="unknown">{isGapState(c.state) ? "gap" : "unknown"}</span>} <span className="muted">{CELL_TEXT[c.state]}</span></span>;
  };
  const left = res?.subjects.find((x) => x.subject_ref === a), right = res?.subjects.find((x) => x.subject_ref === b);

  return (
    <section aria-labelledby="ex-subj-h">
      <h3 id="ex-subj-h" className="section-title">Compare two subjects of this run</h3>
      <p className="hint">Only the run's approved subjects can be compared. Counts are measured; gaps and unknown counts stay as they are.</p>
      <form className="inline-form" onSubmit={go}>
        <label>Subject A <select value={a} onChange={(e) => setA(e.target.value)}>{subjects.map((s) => <option key={s}>{s}</option>)}</select></label>
        <label>Subject B <select value={b} onChange={(e) => setB(e.target.value)}>{subjects.map((s) => <option key={s}>{s}</option>)}</select></label>
        <label>Periods <select value={level} onChange={(e) => setLevel(e.target.value as "monthly" | "daily")}>
          <option value="monthly">months</option><option value="daily">days</option>
        </select></label>
        <button type="submit" className="button button-primary" disabled={busy || !a || !b || a === b}>Compare</button>
      </form>
      {a === b && <p className="hint">Choose two different subjects.</p>}
      {err && <p className="error-text" role="alert"><ErrorText error={err} /></p>}
      {res && res.state !== "available" && <p className="muted">Comparison {res.state}{res.reason ? ` (${res.reason})` : ""}.</p>}
      {left && right && (
        <div className="table-scroll">
          <table className="data-table" aria-label="Subject comparison">
            <thead><tr><th>Period (UTC)</th><th>{a}</th><th>{b}</th></tr></thead>
            <tbody>
              <tr><th scope="row">Whole window</th><td>{show(left.rollup)}</td><td>{show(right.rollup)}</td></tr>
              {left.periods.map((p, i) => (
                <tr key={p.period.start}><th scope="row" className="nowrap tabular">{binLabel({ start: Date.parse(p.period.start), end: Date.parse(p.period.end) }, level === "monthly" ? "month" : "day")}</th>
                  <td>{show(p)}</td><td>{show(right.periods[i])}</td></tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
