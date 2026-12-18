// Multi-resolution explorer (10B): synchronized tracks on one UTC time axis from years to seconds, a linked table
// for the visible window, drill-down with breadcrumbs, and three separate layers: observed facts (source counts,
// coverage, events and measured statistics), hypotheses (computed rankings and model reviews, labeled) and analyst
// notes. A coverage gap is hatched at every level; a measured zero is a baseline tick; unknown is a dashed outline.

import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent, type PointerEvent, type ReactNode } from "react";
import {
  analysis, type Annotation, type CandidateView, type ChangePoint, type CorrelationView, type Deviation, type EventRef,
  type TimelineView,
} from "../../api/analysis";
import { commands as commandsApi, type CommandRow } from "../../api/commands";
import { describeError, type EventRow, type Investigation } from "../../api/client";
import { ErrorText } from "../../components/ui";
import { SourceJump } from "./EvidenceDrawer";
import { ComparePanel, NotesPanel } from "./ExplorerPanels";
import {
  binLabel, breadcrumbs, CELL_TEXT, cellText, clampView, DAY, intervalView, isGapState, LEVEL_TEXT, MIN_SPAN,
  panView, spanText, zoomView, type Bin, type Cell, type View,
} from "./lod";
import { changeText, deviationText, HINT_TEXT } from "./model";
import { useLevelData } from "./useLevelData";
import { BookmarkButton } from "../../workspace/Bookmarks";
import { postLink, useLinkMessages } from "../../workspace/linked";

const W = 960;
const LEFT = 120;
const RIGHT = 8;
const PLOT = W - LEFT - RIGHT;

export type Layer = "observed" | "hypothesis" | "note";
export const LAYER_TEXT: Record<Layer, string> = {
  observed: "Observed facts",
  hypothesis: "Hypotheses (computed or model output)",
  note: "Analyst notes",
};

export interface ExplorerProps {
  run: Investigation;
  subject: string;
  timeline: TimelineView;
  deviations: Deviation[];
  changes: ChangePoint[];
  candidates: CandidateView[];
  commandsOn: boolean;
  /** Controlled view (subject comparison keeps two explorers on one window); uncontrolled when absent. */
  view?: View;
  onView?: (v: View) => void;
  compact?: boolean;
  /** Uncontrolled start window (a bookmarked time window, 02C). */
  initialView?: View;
}

interface TrackProps {
  name: string; label: string; layer: Layer; height?: number; on: boolean; cursorX: number | null;
  onPointer: (ev: PointerEvent<SVGSVGElement>) => void; children: ReactNode;
}

function Track({ name, label, layer, height = 30, on, cursorX, onPointer, children }: TrackProps) {
  if (!on) return null;
  return (
    <svg viewBox={`0 0 ${W} ${height}`} className={`ex-track ex-layer-${layer}`} data-track={name} data-layer={layer}
         role="presentation" onPointerMove={onPointer}>
      <text x={LEFT - 6} y={Math.min(height / 2 + 4, 16)} textAnchor="end" className="tl-track-label">{label}</text>
      <line x1={LEFT} x2={W - RIGHT} y1={height - 0.5} y2={height - 0.5} className="ex-rule" />
      {children}
      {cursorX !== null && <line x1={cursorX} x2={cursorX} y1={0} y2={height} className="ex-cursor" data-kind="cursor" data-x={cursorX.toFixed(1)} />}
    </svg>
  );
}

export function Explorer(p: ExplorerProps) {
  const job = p.run.job_id;
  const runView = useMemo(() => intervalView(p.timeline.interval), [p.timeline.interval]);
  const [ownView, setOwnView] = useState<View>(() => (p.initialView ? clampView(p.initialView, runView) : runView));
  const view = p.view ?? ownView;
  const setView = useCallback((v: View) => {
    const c = clampView(v, runView);
    if (p.onView) p.onView(c);
    else setOwnView(c);
  }, [p, runView]);
  const [cursor, setCursor] = useState<number | null>(null);
  const [chartOn, setChartOn] = useState(true);

  // Linked windows (02C): a standalone explorer shares its time window and cursor (ids and times only) with a
  // linked tab on the same run and subject, and follows the partner's. A value just received is not echoed back.
  const linkable = !p.view && !p.compact;
  const received = useRef<string | null>(null);
  useLinkMessages((m) => {
    if (!linkable || m.type !== "view" || m.job_id !== job || m.subject !== p.subject) return;
    const v = clampView({ start: m.start, end: m.end }, runView);
    received.current = `${v.start}|${v.end}|${m.cursor}`;
    setOwnView(v);
    setCursor(m.cursor);
  });
  useEffect(() => {
    if (!linkable) return;
    const key = `${ownView.start}|${ownView.end}|${cursor}`;
    if (received.current === key) return;
    received.current = null;
    postLink({ type: "view", job_id: job, subject: p.subject, start: ownView.start, end: ownView.end, cursor });
  }, [linkable, job, p.subject, ownView, cursor]);
  const [layers, setLayers] = useState<Record<Layer, boolean>>({ observed: true, hypothesis: true, note: true });
  const [selectedEvent, setSelectedEvent] = useState<EventRow | null>(null);
  const [chains, setChains] = useState<{ state: "loading" } | { state: "ok"; value: CorrelationView } | { state: "error"; error: unknown } | null>(null);
  const [showCommands, setShowCommands] = useState(false);

  const sources = p.timeline.source_ids;
  const data = useLevelData({ job, subject: p.subject, subjects: p.run.plan.subject_ids, sources, run: runView, view, days: p.timeline.days });
  const span = view.end - view.start;
  const x = (t: number) => LEFT + ((t - view.start) / span) * PLOT;
  const timeAt = (frac: number) => view.start + frac * span;
  const crumbs = breadcrumbs(view, runView);

  // Analyst notes (case-scoped, small): loaded once per subject.
  const [notes, setNotes] = useState<Annotation[] | null>(null);
  const [notesError, setNotesError] = useState<unknown>(null);
  const reloadNotes = useCallback(() => {
    analysis.annotations(job, { subject: p.subject }).then((v) => { setNotes(v.annotations); setNotesError(null); }, setNotesError);
  }, [job, p.subject]);
  useEffect(reloadNotes, [reloadNotes]);

  // Command flags (11B), live levels only and only when asked for.
  const [cmds, setCmds] = useState<Record<string, CommandRow[] | string>>({});
  const liveDays = data.dataLevel === "live" ? [...new Set(data.live.map((d) => d.day))] : [];
  useEffect(() => {
    if (!showCommands || !p.commandsOn) return;
    for (const day of liveDays) {
      if (cmds[day] !== undefined) continue;
      setCmds((m) => ({ ...m, [day]: "loading" }));
      commandsApi.page(job, { subject: p.subject, window: day, limit: 100 }).then(
        (pg) => setCmds((m) => ({ ...m, [day]: pg.state === "available" ? pg.commands : pg.state })),
        (e: unknown) => setCmds((m) => ({ ...m, [day]: describeError(e).code })));
    }
  }, [showCommands, p.commandsOn, liveDays.join(","), job, p.subject]);

  const inView = (a: number, b: number) => b > view.start && a < view.end;
  const devs = p.deviations.filter((d) => d.subject_ref === p.subject && inView(Date.parse(d.period.start), Date.parse(d.period.start) + DAY));
  const chg = p.changes.filter((c) => c.subject_ref === p.subject && inView(Date.parse(`${c.day}T00:00:00Z`), Date.parse(`${c.day}T00:00:00Z`) + 1));
  const cands = p.candidates.filter((c) => c.candidate.subject_ref === p.subject && inView(Date.parse(c.candidate.period.start), Date.parse(c.candidate.period.end)));
  const visibleNotes = (notes ?? []).filter((n) => inView(Date.parse(n.start), n.end ? Date.parse(n.end) : Date.parse(n.start) + 1));
  const chainObs = chains?.state === "ok" && chains.value.correlation
    ? chains.value.correlation.chains.flatMap((c) => c.observations.map((o) => ({ chain: c.chain_id, o }))).filter(({ o }) => inView(Date.parse(o.at), Date.parse(o.at) + 1))
    : [];
  const cmdRows = Object.values(cmds).flatMap((v) => (Array.isArray(v) ? v : [])).filter((c) => inView(Date.parse(c.timestamp), Date.parse(c.timestamp) + 1));

  const binAt = (t: number) => data.bins.find((b) => t >= b.start && t < b.end) ?? null;
  const cursorBin = cursor !== null ? binAt(cursor) : null;

  function drill(b: Bin) {
    if (data.level === "second") return;
    setView({ start: b.start, end: b.end }); // clamped to at least MIN_SPAN inside the run
    setCursor(null);
  }
  function onKey(e: KeyboardEvent) {
    const cur = cursorBin ?? data.bins[0];
    if (!cur) return;
    const i = data.bins.indexOf(cur);
    const moveTo = (b: Bin | undefined) => b && setCursor((b.start + b.end) / 2);
    if (e.key === "ArrowRight") { if (i === data.bins.length - 1) setView(panView(view, runView, 1)); else moveTo(data.bins[i + 1]); }
    else if (e.key === "ArrowLeft") { if (i <= 0) setView(panView(view, runView, -1)); else moveTo(data.bins[i - 1]); }
    else if (e.key === "+" || e.key === "=") setView(zoomView(view, runView, cursor ?? (view.start + view.end) / 2, "in"));
    else if (e.key === "-" || e.key === "_") setView(zoomView(view, runView, cursor ?? (view.start + view.end) / 2, "out"));
    else if (e.key === "0") setView(runView);
    else if (e.key === "Enter") drill(cur);
    else if (e.key === "Backspace" || e.key === "Escape") { const up = crumbs.at(-2); if (up) setView(up.view); }
    else return;
    e.preventDefault();
  }

  const svgPointer = (ev: PointerEvent<SVGSVGElement>) => {
    const box = ev.currentTarget.getBoundingClientRect();
    if (box.width === 0) return;
    const vx = ((ev.clientX - box.left) / box.width) * W;
    if (vx < LEFT) return;
    setCursor(timeAt(Math.min(1, Math.max(0, (vx - LEFT) / PLOT))));
  };

  async function loadChains(e: EventRow) {
    setSelectedEvent(e);
    setChains({ state: "loading" });
    const ref: EventRef = { source_id: e.link.source_id, source_event_id: e.link.source_event_id, raw_locator: e.link.raw_locator };
    try {
      setChains({ state: "ok", value: await analysis.correlation(job, ref, 300, 300) });
    } catch (err) {
      setChains({ state: "error", error: err });
    }
  }

  const counts = data.cells.map((c) => c.events ?? 0);
  const maxCount = Math.max(0, ...counts);
  const ticks = data.bins.length <= 14 ? data.bins : data.bins.filter((_, i) => i % Math.ceil(data.bins.length / 12) === 0);
  const cursorX = cursor !== null && cursor >= view.start && cursor < view.end ? x(cursor) : null;
  const idp = `ex-${p.subject.replace(/[^A-Za-z0-9_-]/g, "_")}`;

  const tp = { cursorX, onPointer: svgPointer };
  const TRACK_H = 64;
  const cellMark = (c: Cell) => {
    const x0 = x(c.start), w = Math.max(x(c.end) - x0, 1);
    const pad = Math.min(1, w * 0.15);
    const title = cellText(c);
    const common = { "data-start": new Date(c.start).toISOString(), "data-state": c.state, onClick: () => drill({ start: c.start, end: c.end }) };
    if (isGapState(c.state))
      return (
        <g key={`${c.start}`} data-kind={c.state === "gap" ? "gap" : "partial-gap"} {...common} className="ex-cell">
          <title>{title}</title>
          <rect x={x0 + pad} y={2} width={w - 2 * pad} height={TRACK_H - 4} fill={`url(#${idp}-hatch)`} className="tl-gap" />
          {c.events !== null && <text x={x0 + 3} y={14} className="tl-axis-note">≥{c.events}</text>}
          {w >= 60 && <text x={x0 + w / 2} y={TRACK_H / 2 + 4} textAnchor="middle" className="tl-gap-label">{c.state === "gap" ? "no coverage" : "partial"}</text>}
        </g>
      );
    if (c.state === "unknown")
      return (
        <g key={`${c.start}`} data-kind="unknown" {...common} className="ex-cell">
          <title>{title}</title>
          <rect x={x0 + pad} y={2} width={w - 2 * pad} height={TRACK_H - 4} className="tl-uncounted" />
          {c.events !== null && <text x={x0 + 3} y={14} className="tl-axis-note">≥{c.events}</text>}
        </g>
      );
    if (c.state === "zero")
      return (
        <g key={`${c.start}`} data-kind="zero" {...common} className="ex-cell">
          <title>{title}</title>
          <rect x={x0} y={2} width={w} height={TRACK_H - 4} className="ex-hit" />
          <line x1={x0 + pad} x2={x0 + w - pad} y1={TRACK_H - 2} y2={TRACK_H - 2} className="tl-zero" />
        </g>
      );
    const h = maxCount > 0 ? ((c.events ?? 0) / maxCount) * (TRACK_H - 8) : 0;
    return (
      <g key={`${c.start}`} data-kind="bar" data-events={c.events ?? ""} data-lower-bound={c.lowerBound} data-aggregated={c.aggregated} {...common} className="ex-cell">
        <title>{title}</title>
        <rect x={x0} y={2} width={w} height={TRACK_H - 4} className="ex-hit" />
        <rect x={x0 + pad} y={TRACK_H - 1 - h} width={w - 2 * pad} height={h} className={`tl-bar${c.lowerBound ? " ex-lower" : ""}${c.aggregated ? " ex-agg" : ""}`} />
      </g>
    );
  };

  const readout = cursor !== null
    ? [`${binLabel(cursorBin ?? { start: cursor, end: cursor + 1 }, data.level)} UTC`,
       ...data.cells.filter((c) => cursor >= c.start && cursor < c.end).map((c) => `${c.source}: ${CELL_TEXT[c.state]}${c.events !== null ? ` ${c.lowerBound ? "≥" : ""}${c.events}` : ""}`),
       ...visibleNotes.filter((n) => Math.abs(Date.parse(n.start) - cursor) < span / 60 || (n.end && cursor >= Date.parse(n.start) && cursor < Date.parse(n.end))).map((n) => `note: ${n.text}`)].join(" · ")
    : "Move over the tracks to read every track at one time.";

  return (
    <section className="explorer" aria-label={`Explorer for ${p.subject}`}>
      <nav aria-label="Drill-down" className="ex-crumbs">
        <ol>
          {crumbs.map((c, i) => {
            const current = c.view.start === view.start && c.view.end === view.end;
            return (
              <li key={`${c.label}-${i}`}>
                {current ? <span aria-current="location">{c.label}</span>
                  : <button type="button" className="link-button" onClick={() => setView(c.view)}>{c.label}</button>}
              </li>
            );
          })}
          {!crumbs.some((c) => c.view.start === view.start && c.view.end === view.end) &&
            <li><span aria-current="location">{binLabel({ start: view.start, end: view.start + 1 }, data.level)} to {binLabel({ start: view.end - 1, end: view.end }, data.level)}</span></li>}
        </ol>
      </nav>

      <div className="inline-form ex-controls">
        <button type="button" className="button" onClick={() => setView(panView(view, runView, -1))} disabled={view.start <= runView.start}>Earlier</button>
        <button type="button" className="button" onClick={() => setView(zoomView(view, runView, cursor ?? (view.start + view.end) / 2, "in"))} disabled={span <= MIN_SPAN}>Zoom in</button>
        <button type="button" className="button" onClick={() => setView(zoomView(view, runView, cursor ?? (view.start + view.end) / 2, "out"))} disabled={span >= runView.end - runView.start}>Zoom out</button>
        <button type="button" className="button" onClick={() => setView(panView(view, runView, 1))} disabled={view.end >= runView.end}>Later</button>
        <BookmarkButton kind="window" targetId={job} label={`${p.subject} · ${spanText(span)} from ${new Date(view.start).toISOString().slice(0, 16).replace("T", " ")} UTC`}
                        window={{ start: new Date(view.start).toISOString(), end: new Date(view.end).toISOString(), subject: p.subject }} />
        <span className="view-toggle" role="group" aria-label="Explorer view">
          <button type="button" className="button" aria-pressed={chartOn} onClick={() => setChartOn(true)}>Chart and table</button>
          <button type="button" className="button" aria-pressed={!chartOn} onClick={() => setChartOn(false)}>Table only</button>
        </span>
        <span className="ex-resolution" role="status" data-level={data.level} data-origin={data.origin}>
          <strong>{spanText(span)}</strong> shown in <strong>{LEVEL_TEXT[data.level]}</strong>
          {" · "}{data.origin === "live" ? "live read of the visible day (bounded pages)"
            : data.origin === "summaries" ? (data.aggregated ? "aggregated from stored monthly summaries" : `stored ${data.dataLevel} summaries`)
            : "aggregated from the run's daily counts"}
          {data.loading && <span aria-busy="true"> · loading…</span>}
        </span>
      </div>

      <fieldset className="ex-layers">
        <legend>Layers</legend>
        {(Object.keys(LAYER_TEXT) as Layer[]).map((l) => (
          <label key={l} className={`ex-layer-key ex-layer-${l}`}>
            <input type="checkbox" checked={layers[l]} onChange={(e) => setLayers((m) => ({ ...m, [l]: e.target.checked }))} /> {LAYER_TEXT[l]}
          </label>
        ))}
        {p.commandsOn && data.dataLevel === "live" && (
          <label><input type="checkbox" checked={showCommands} onChange={(e) => setShowCommands(e.target.checked)} /> Command flags (live read)</label>
        )}
      </fieldset>

      {data.notes.length > 0 && <ul className="plain-list hint">{data.notes.map((n) => <li key={n}>{n}</li>)}</ul>}

      <div className="ex-tracks tl-chart" hidden={!chartOn} tabIndex={0} role="group" aria-roledescription="timeline"
           aria-label={`Explorer timeline, ${binLabel({ start: view.start, end: view.start + 1 }, data.level)} to ${binLabel({ start: view.end - 1, end: view.end }, data.level)} UTC, ${LEVEL_TEXT[data.level]}`}
           aria-describedby={`${idp}-keys ${idp}-readout`} onKeyDown={onKey} onPointerLeave={() => setCursor(null)}>
        <svg width="0" height="0" aria-hidden="true" style={{ position: "absolute" }}>
          <defs>
            <pattern id={`${idp}-hatch`} width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
              <rect width="6" height="6" className="tl-hatch-bg" />
              <line x1="0" y1="0" x2="0" y2="6" className="tl-hatch-line" />
            </pattern>
          </defs>
        </svg>

        {sources.map((s) => (
          <Track key={s} {...tp} name={`source:${s}`} label={s} layer="observed" on={layers.observed} height={TRACK_H}>
            {cursorBin && <rect x={x(cursorBin.start)} y={0} width={Math.max(x(cursorBin.end) - x(cursorBin.start), 1)} height={TRACK_H} className="ex-cursor-bin" />}
            {data.cells.filter((c) => c.source === s).map(cellMark)}
            <text x={LEFT - 6} y={30} textAnchor="end" className="tl-axis-note">{data.origin === "live" ? "events read" : maxCount ? `max ${maxCount}` : "no counts"}</text>
          </Track>
        ))}

        <Track {...tp} name="deviations" label="Deviations" layer="observed" on={layers.observed}>
          {devs.map((d, i) => {
            const t = Date.parse(d.period.start);
            const cx = x(t) + Math.max(x(t + DAY) - x(t), 2) / 2;
            return (
              <g key={i} data-kind="deviation" data-label={d.label}>
                <title>{`${d.period.start.slice(0, 10)} ${d.feature}${d.key ? `:${d.key}` : ""}: ${deviationText(d)}`}</title>
                <circle cx={cx} cy={15} r={d.label === "scored" ? 4 : 3} className={d.label === "scored" ? "ex-dev-scored" : "ex-dev-other"} />
              </g>
            );
          })}
          {devs.length === 0 && <text x={LEFT + 4} y={19} className="tl-axis-note">none stored in this window</text>}
        </Track>

        <Track {...tp} name="changes" label="Change points" layer="observed" on={layers.observed}>
          {chg.map((c, i) => {
            const cx = x(Date.parse(`${c.day}T00:00:00Z`));
            return (
              <g key={i} data-kind="change" data-hint={c.classification_hint}>
                <title>{`${c.day}: ${changeText(c)}`}</title>
                <line x1={cx} x2={cx} y1={2} y2={28} className="tl-change-rule" />
                <text x={cx + 3} y={12} className="tl-chip-text">{HINT_TEXT[c.classification_hint]}</text>
              </g>
            );
          })}
          {chg.length === 0 && <text x={LEFT + 4} y={19} className="tl-axis-note">none in this window</text>}
        </Track>

        {chains && (
          <Track {...tp} name="chains" label="Linked chains" layer="observed" on={layers.observed}>
            {chainObs.map(({ chain, o }) => (
              <g key={`${chain}-${o.obs_id}`} data-kind="chain-observation">
                <title>{`${o.at} ${o.source_ids.join(", ")} (chain ${chain})`}</title>
                <rect x={x(Date.parse(o.at)) - 3} y={11} width={6} height={8} className="ex-chain" />
              </g>
            ))}
            {chains.state !== "ok" || !chains.value.correlation ? <text x={LEFT + 4} y={19} className="tl-axis-note">{chains.state === "loading" ? "reading…" : chains.state === "error" ? describeError(chains.error).code : chains.value.state}</text> : null}
          </Track>
        )}

        {showCommands && p.commandsOn && data.dataLevel === "live" && (
          <Track {...tp} name="commands" label="Command flags" layer="observed" on={layers.observed}>
            {cmdRows.map((c, i) => (
              <g key={i} data-kind="command" data-flagged={c.parsed.indicators.length > 0}>
                <title>{`${c.timestamp} ${c.shape}${c.parsed.indicators.length ? `: ${c.parsed.indicators.map((f) => f.code).join(", ")}` : ""}`}</title>
                <line x1={x(Date.parse(c.timestamp))} x2={x(Date.parse(c.timestamp))} y1={c.parsed.indicators.length ? 4 : 12} y2={26} className={c.parsed.indicators.length ? "ex-cmd-flag" : "ex-cmd"} />
              </g>
            ))}
            {Object.values(cmds).filter((v) => typeof v === "string").map((v, i) => <text key={i} x={LEFT + 4} y={19} className="tl-axis-note">{String(v)}</text>)}
          </Track>
        )}

        <Track {...tp} name="hypotheses" label="Hypotheses" layer="hypothesis" on={layers.hypothesis}>
          {cands.map((cv) => {
            const c = cv.candidate;
            const a = Math.max(x(Date.parse(c.period.start)), LEFT), b = Math.min(x(Date.parse(c.period.end)), W - RIGHT);
            const reviewed = cv.review.state === "complete" && cv.review.draft;
            return (
              <g key={c.candidate_id} data-kind="ranked-window" data-rank={c.rank} data-reviewed={!!reviewed}>
                <title>{`Ranked window #${c.rank} (computed ranking, not a finding)${reviewed ? `; model review: ${cv.review.draft!.claims.length} claims, ${cv.review.draft!.unverified.length} unverified (model output, unverified)` : ""}`}</title>
                <rect x={a} y={6} width={Math.max(b - a, 2)} height={18} className="ex-hypo" />
                <text x={a + 3} y={19} className="ex-hypo-text">#{c.rank}{reviewed ? " · model review" : ""}</text>
              </g>
            );
          })}
          {cands.length === 0 && <text x={LEFT + 4} y={19} className="tl-axis-note">none in this window</text>}
        </Track>

        <Track {...tp} name="notes" label="Analyst notes" layer="note" on={layers.note}>
          {visibleNotes.map((n) => {
            const a = Math.max(x(Date.parse(n.start)), LEFT);
            const b = n.end ? Math.min(x(Date.parse(n.end)), W - RIGHT) : a;
            return (
              <g key={n.annotation_id} data-kind="note" data-note={n.annotation_id}>
                <title>{`Analyst note by ${n.author_name ?? n.author}: ${n.text}`}</title>
                {n.end ? <rect x={a} y={8} width={Math.max(b - a, 2)} height={14} className="ex-note" />
                  : <path d={`M${a} 6 l5 8 l-5 8 l-5 -8 z`} className="ex-note" />}
              </g>
            );
          })}
          {notes === null && !notesError && <text x={LEFT + 4} y={19} className="tl-axis-note">loading…</text>}
        </Track>

        <svg viewBox={`0 0 ${W} 18`} className="ex-track" role="presentation" onPointerMove={svgPointer}>
          {ticks.map((b) => <text key={b.start} x={x(b.start) + 2} y={13} className="tl-axis">{binLabel(b, data.level)}</text>)}
        </svg>
      </div>
      <p id={`${idp}-keys`} className="hint" hidden={!chartOn}>
        Keys: Left and Right move the cursor one {data.level} (past the edge they pan), + and - zoom around it, Enter drills into it,
        Backspace goes up one level, 0 shows the whole run. Click a period to drill into it. Times are UTC.
      </p>
      <p id={`${idp}-readout`} className="tl-readout" aria-live="polite" data-testid="ex-readout">{readout}</p>
      {chartOn ? <ExplorerLegend idp={idp} /> : <p className="hint">Chart hidden. The table below lists every period (or event) of the visible window with its coverage and counts.</p>}

      {data.origin === "live"
        ? <EventTable rows={data.events} cursor={cursor} onCursor={setCursor} selected={selectedEvent} onChains={loadChains}
                      more={data.more} onMore={data.loadMore} />
        : <PeriodTable cells={data.cells} level={data.level} cursorBin={cursorBin} onCursor={setCursor} onDrill={drill} notes={visibleNotes} />}
      {chains?.state === "ok" && chains.value.correlation && (
        <p className="hint">{chains.value.correlation.chains.length} chain(s) within ±5 minutes of the selected event. {chains.value.correlation.statement}</p>
      )}
      {chains?.state === "error" && <p className="error-text"><ErrorText error={describeError(chains.error)} /></p>}

      {!p.compact && (
        <div className="ex-panels">
          <NotesPanel job={job} subject={p.subject} sources={sources} view={view} cursor={cursor} notes={visibleNotes} error={notesError} onChanged={reloadNotes} />
          <ComparePanel job={job} subject={p.subject} sources={sources} run={runView} view={view} days={p.timeline.days} changes={p.changes.filter((c) => c.subject_ref === p.subject)} />
        </div>
      )}
    </section>
  );
}

function ExplorerLegend({ idp }: { idp: string }) {
  return (
    <ul className="tl-legend" aria-label="Explorer legend">
      <li><svg width="14" height="12" aria-hidden="true"><rect width="14" height="12" className="tl-bar" /></svg> measured count</li>
      <li><svg width="14" height="12" aria-hidden="true"><rect width="14" height="12" className="tl-bar ex-lower" /></svg> events read so far (more pages: at least)</li>
      <li><svg width="14" height="12" aria-hidden="true"><line x1="0" x2="14" y1="11" y2="11" className="tl-zero" /></svg> measured zero (covered, no events)</li>
      <li><svg width="14" height="12" aria-hidden="true"><rect width="14" height="12" fill={`url(#${idp}-hatch)`} className="tl-gap" /></svg> no coverage: a gap, never zero</li>
      <li><svg width="14" height="12" aria-hidden="true"><rect width="14" height="12" className="tl-uncounted" /></svg> covered, count unknown</li>
      <li><span className="ex-swatch ex-layer-observed" /> observed: source counts, events, coverage, measured statistics</li>
      <li><span className="ex-swatch ex-layer-hypothesis" /> hypothesis: computed ranking or model review, not a fact</li>
      <li><span className="ex-swatch ex-layer-note" /> analyst note: never changes evidence</li>
    </ul>
  );
}

function PeriodTable({ cells, level, cursorBin, onCursor, onDrill, notes }: {
  cells: Cell[]; level: ReturnType<typeof useLevelData>["level"]; cursorBin: Bin | null; onCursor: (t: number) => void;
  onDrill: (b: Bin) => void; notes: Annotation[];
}) {
  const noteCount = (c: Cell) => notes.filter((n) => Date.parse(n.start) < c.end && (n.end ? Date.parse(n.end) : Date.parse(n.start) + 1) > c.start).length;
  return (
    <div className="table-scroll ex-table">
      <table className="data-table">
        <caption>Visible periods ({LEVEL_TEXT[level]}), linked to the tracks</caption>
        <thead><tr><th>Period (UTC)</th><th>Source</th><th>Coverage</th><th className="num">Events</th><th className="num">Notes</th><th>Drill</th></tr></thead>
        <tbody>
          {cells.length === 0 && <tr><td colSpan={6} className="muted">Nothing to show yet.</td></tr>}
          {cells.map((c) => {
            const current = cursorBin !== null && cursorBin.start === c.start;
            return (
              <tr key={`${c.source}|${c.start}`} aria-selected={current} className={current ? "is-current" : undefined}
                  onPointerEnter={() => onCursor((c.start + c.end) / 2)} data-state={c.state}>
                <td className="nowrap tabular">{binLabel(c, level)}</td>
                <td>{c.source}</td>
                <td>{CELL_TEXT[c.state]}{c.aggregated && <span className="muted"> (aggregated)</span>}</td>
                <td className="num">{c.events === null ? <span className="unknown">{isGapState(c.state) ? "gap" : "unknown"}</span> : c.events}</td>
                <td className="num">{noteCount(c) || ""}</td>
                <td>{level !== "second" && <button type="button" className="link-button" onClick={() => onDrill(c)}>Open {binLabel(c, level)}</button>}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function EventTable({ rows, cursor, onCursor, selected, onChains, more, onMore }: {
  rows: EventRow[]; cursor: number | null; onCursor: (t: number) => void; selected: EventRow | null;
  onChains: (e: EventRow) => void; more: { source: string; day: string }[]; onMore: (s: string, d: string) => void;
}) {
  return (
    <div className="table-scroll ex-table">
      <table className="data-table">
        <caption>Events in the visible window (read live, not stored), linked to the tracks</caption>
        <thead><tr><th>Time (UTC)</th><th>Source</th><th>Subject ref</th><th>Action</th><th>Resource</th><th>Outcome</th><th>Source link</th><th>Context</th></tr></thead>
        <tbody>
          {rows.length === 0 && <tr><td colSpan={8} className="muted">No events read in this window. A hatched track is a coverage gap; a baseline tick is a measured zero.</td></tr>}
          {rows.map((e, i) => {
            const t = Date.parse(e.timestamp);
            const near = cursor !== null && Math.abs(t - cursor) < 1000;
            return (
              <tr key={`${e.link.source_id}|${e.link.raw_locator ?? e.link.source_event_id ?? i}|${i}`} onPointerEnter={() => onCursor(t)}
                  aria-selected={selected === e || near} className={selected === e || near ? "is-current" : undefined}>
                <td className="nowrap tabular">{e.timestamp.replace("T", " ").replace(/(\+00:00|Z)$/, "")}</td>
                <td>{e.link.source_id}</td>
                <td>{e.subject_ref ?? <span className="unknown">none</span>}</td>
                <td>{e.action ?? <span className="unknown">none</span>}</td>
                <td>{e.resource ?? <span className="unknown">none</span>}</td>
                <td>{e.outcome ?? <span className="unknown">none</span>}</td>
                <td><SourceJump link={e.link} /></td>
                <td><button type="button" className="link-button" onClick={() => onChains(e)}>Chains ±5 min</button></td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {more.map((m) => (
        <button key={`${m.source}|${m.day}`} type="button" className="button" onClick={() => onMore(m.source, m.day)}>
          More events: {m.source} {m.day}
        </button>
      ))}
      {rows.length > 0 && <p className="hint">{rows.length} events read in the visible window. Pages are bounded; counts marked “at least” are not totals.</p>}
    </div>
  );
}

