// Hand-rolled SVG day timeline (10A). One track per source: bars only for measured counts on covered days,
// hatched "no coverage" for gaps (never a zero-height bar), a baseline tick for a measured zero, hollow bars
// for aggregate-only days, a deviation strip, change-point rules with hint chips and ranked-window bands.

import { useRef, useState, type KeyboardEvent, type PointerEvent } from "react";
import type { CandidateView, ChangePoint, Deviation, TimelineDay } from "../../api/analysis";
import { changeText, clampRange, dayText, deviationText, fmt, HINT_TEXT, isGap, LABEL_GLYPH, utcDay, zoom, type ViewRange } from "./model";

const W = 960;
const LEFT = 92;
const RIGHT = 8;
const TOP = 24; // change-point chips
const TRACK = 72;
const STRIP = 22; // deviation strip under each track
const GAP_Y = 14;
const AXIS = 22;

interface Props {
  axis: string[];
  sources: string[];
  days: Map<string, TimelineDay>; // `${source}|${day}`
  deviations: Map<string, Deviation>; // `${source}|${day}` for the chosen series
  series: string;
  changes: ChangePoint[];
  candidates: CandidateView[];
  selected: string | null;
  range: ViewRange;
  focus: number;
  onRange: (r: ViewRange) => void;
  onFocus: (i: number) => void;
  onCandidate: (c: CandidateView) => void;
  onOpenDay: (day: string) => void;
}

export function TimelineChart(p: Props) {
  const { axis, sources, range } = p;
  const n = axis.length;
  const visible = axis.slice(range.from, range.to + 1);
  const colW = (W - LEFT - RIGHT) / visible.length;
  const x = (i: number) => LEFT + (i - range.from) * colW;
  const height = TOP + sources.length * (TRACK + STRIP + GAP_Y) + AXIS;
  const svgRef = useRef<SVGSVGElement>(null);
  const [brush, setBrush] = useState<{ a: number; b: number } | null>(null);
  const [readout, setReadout] = useState<string | null>(null);

  const counts = sources.flatMap((s) => visible.map((d) => p.days.get(`${s}|${d}`)?.events ?? null)).filter((v): v is number => v !== null);
  const maxCount = Math.max(0, ...counts);
  const zs = sources.flatMap((s) => visible.map((d) => p.deviations.get(`${s}|${d}`)?.robust_z ?? null)).filter((v): v is number => v !== null);
  const maxZ = Math.max(0, ...zs.map(Math.abs));

  function indexAt(clientX: number): number {
    const box = svgRef.current?.getBoundingClientRect();
    if (!box || box.width === 0) return p.focus;
    const vx = ((clientX - box.left) / box.width) * W;
    return Math.min(range.to, Math.max(range.from, range.from + Math.floor((vx - LEFT) / colW)));
  }

  function onKey(e: KeyboardEvent) {
    const move = (i: number) => {
      const f = Math.min(n - 1, Math.max(0, i));
      p.onFocus(f);
      const span = range.to - range.from;
      if (f < range.from) p.onRange(clampRange({ from: f, to: f + span }, n));
      else if (f > range.to) p.onRange(clampRange({ from: f - span, to: f }, n));
    };
    if (e.key === "ArrowRight") move(p.focus + 1);
    else if (e.key === "ArrowLeft") move(p.focus - 1);
    else if (e.key === "Home") move(range.from);
    else if (e.key === "End") move(range.to);
    else if (e.key === "+" || e.key === "=") p.onRange(zoom(range, n, p.focus, "in"));
    else if (e.key === "-" || e.key === "_") p.onRange(zoom(range, n, p.focus, "out"));
    else if (e.key === "0") p.onRange({ from: 0, to: n - 1 });
    else if (e.key === "Enter") p.onOpenDay(axis[p.focus]!);
    else return;
    e.preventDefault();
  }

  function onPointerDown(e: PointerEvent) {
    if (e.button !== 0) return;
    const i = indexAt(e.clientX);
    setBrush({ a: i, b: i });
  }
  function onPointerMove(e: PointerEvent) {
    if (brush) setBrush({ ...brush, b: indexAt(e.clientX) });
  }
  function onPointerUp() {
    if (!brush) return;
    const [a, b] = brush.a <= brush.b ? [brush.a, brush.b] : [brush.b, brush.a];
    setBrush(null);
    if (b > a) p.onRange({ from: a, to: b });
    else p.onFocus(a);
  }

  const focusDay = axis[p.focus];
  const focusText = focusDay
    ? sources.map((s) => {
        const d = p.days.get(`${s}|${focusDay}`);
        const dev = p.deviations.get(`${s}|${focusDay}`);
        return [d ? dayText(d) : `${focusDay} ${s}: not reported`, dev ? `${p.series} ${deviationText(dev)}` : null].filter(Boolean).join("; ");
      }).join(" | ")
    : "";
  const dayIndex = new Map(axis.map((d, i) => [d, i]));

  return (
    <div className="tl">
      <div className="tl-chart" tabIndex={0} role="group" aria-roledescription="timeline"
           aria-label={`Daily timeline, ${visible[0]} to ${visible.at(-1)} UTC`} aria-describedby="tl-keys tl-readout"
           onKeyDown={onKey}>
        <svg ref={svgRef} viewBox={`0 0 ${W} ${height}`} className="tl-svg" aria-hidden="false" role="presentation"
             onPointerDown={onPointerDown} onPointerMove={onPointerMove} onPointerUp={onPointerUp}
             onPointerLeave={() => setBrush(null)}>
          <defs>
            <pattern id="tl-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
              <rect width="6" height="6" className="tl-hatch-bg" />
              <line x1="0" y1="0" x2="0" y2="6" className="tl-hatch-line" />
            </pattern>
          </defs>

          {p.candidates.map((cv) => {
            const c = cv.candidate;
            const a = dayIndex.get(utcDay(c.period.start));
            const b = dayIndex.get(utcDay(new Date(Date.parse(c.period.end) - 1).toISOString()));
            if (a === undefined || b === undefined || b < range.from || a > range.to) return null;
            const lo = Math.max(a, range.from), hi = Math.min(b, range.to);
            const isSel = p.selected === c.candidate_id;
            return (
              <g key={c.candidate_id} className="tl-band" data-kind="candidate" data-rank={c.rank} data-selected={isSel}
                 onPointerDown={(e) => e.stopPropagation()} onClick={() => p.onCandidate(cv)}>
                <title>{`Ranked window #${c.rank}: ${utcDay(c.period.start)} to ${utcDay(new Date(Date.parse(c.period.end) - 1).toISOString())}`}</title>
                <rect x={x(lo)} y={TOP - 4} width={(hi - lo + 1) * colW} height={height - TOP - AXIS + 4} />
                <text x={x(lo) + 3} y={height - AXIS - 4} className="tl-band-label">#{c.rank}</text>
              </g>
            );
          })}

          {sources.map((s, si) => {
            const y0 = TOP + si * (TRACK + STRIP + GAP_Y);
            const base = y0 + TRACK;
            const mid = base + STRIP / 2;
            return (
              <g key={s} data-source={s}>
                <text x={LEFT - 6} y={y0 + 12} className="tl-track-label" textAnchor="end">{s}</text>
                <text x={LEFT - 6} y={y0 + 26} className="tl-axis-note" textAnchor="end">{counts.length ? `max ${maxCount}` : "no counts"}</text>
                <text x={LEFT - 6} y={mid + 4} className="tl-axis-note" textAnchor="end">{p.series}</text>
                <line x1={LEFT} x2={W - RIGHT} y1={base} y2={base} className="tl-baseline" />
                {visible.map((day, k) => {
                  const i = range.from + k;
                  const d = p.days.get(`${s}|${day}`);
                  const cx = x(i);
                  const pad = Math.min(2, colW * 0.15);
                  if (!d) return null;
                  if (isGap(d))
                    return (
                      <g key={day} data-kind="gap" data-day={day} data-state={d.state}>
                        <title>{dayText(d)}</title>
                        <rect x={cx + pad} y={y0} width={colW - 2 * pad} height={TRACK} fill="url(#tl-hatch)" className="tl-gap" />
                        {colW >= 44 && <text x={cx + colW / 2} y={y0 + TRACK / 2} textAnchor="middle" className="tl-gap-label">{d.state === "partly_committed" ? "partial" : "no coverage"}</text>}
                      </g>
                    );
                  if (d.events === null)
                    return (
                      <g key={day} data-kind="uncounted" data-day={day}>
                        <title>{dayText(d)}</title>
                        <rect x={cx + pad} y={y0} width={colW - 2 * pad} height={TRACK} className="tl-uncounted" />
                      </g>
                    );
                  const h = maxCount > 0 ? (d.events / maxCount) * (TRACK - 4) : 0;
                  return (
                    <g key={day} data-kind={d.events === 0 ? "zero" : "bar"} data-day={day} data-examined={d.examined_by ?? "unknown"} data-state={d.state}>
                      <title>{dayText(d)}</title>
                      {d.events === 0
                        ? <line x1={cx + pad} x2={cx + colW - pad} y1={base - 1} y2={base - 1} className="tl-zero" />
                        : <rect x={cx + pad} y={base - h} width={colW - 2 * pad} height={h}
                                className={`tl-bar${d.examined_by === "aggregate" ? " tl-bar-agg" : ""}${d.state === "incomplete" ? " tl-bar-incomplete" : ""}`} />}
                      {d.examined_by === "aggregate" && colW >= 10 && <text x={cx + colW / 2} y={y0 + 10} textAnchor="middle" className="tl-agg-mark">A</text>}
                    </g>
                  );
                })}
                {visible.map((day, k) => {
                  const dev = p.deviations.get(`${s}|${day}`);
                  if (!dev || dev.label === "excluded_gap" || dev.label === "unavailable") return null;
                  const cx = x(range.from + k) + colW / 2;
                  if (dev.label === "scored" && dev.robust_z !== null) {
                    const len = maxZ > 0 ? (dev.robust_z / maxZ) * (STRIP / 2 - 1) : 0;
                    return (
                      <g key={day} data-kind="deviation" data-label="scored" data-day={day}>
                        <title>{`${day} ${p.series}: ${deviationText(dev)}`}</title>
                        <line x1={cx} x2={cx} y1={mid} y2={mid - len} className={dev.robust_z >= 0 ? "tl-z-up" : "tl-z-down"} />
                        {colW >= 40 && <text x={cx + 3} y={mid + 4} className="tl-z-text">z {fmt(dev.robust_z)}</text>}
                      </g>
                    );
                  }
                  return (
                    <g key={day} data-kind="deviation" data-label={dev.label} data-day={day}>
                      <title>{`${day} ${p.series}: ${deviationText(dev)}`}</title>
                      <text x={cx} y={mid + 4} textAnchor="middle" className="tl-glyph">{LABEL_GLYPH[dev.label] ?? "?"}</text>
                    </g>
                  );
                })}
              </g>
            );
          })}

          {p.changes.map((c, k) => {
            const i = dayIndex.get(c.day);
            if (i === undefined || i < range.from || i > range.to) return null;
            const cx = x(i);
            const text = changeText(c);
            const ctx = c.context.map((e) => `${e.kind} ${e.type} ${utcDay(e.at)}${e.detail ? ` (${e.detail})` : ""}; source: ${e.authority}`);
            const full = [text, ...(ctx.length ? ["Context: " + ctx.join(" | ")] : ["No context records."])].join(". ");
            return (
              <g key={`${c.source_id}|${c.day}|${c.feature}|${c.key}|${k}`} className="tl-change" data-kind="change" data-hint={c.classification_hint}
                 tabIndex={0} role="img" aria-label={`Change point ${c.day}: ${full}`}
                 onFocus={() => setReadout(`Change point ${c.day}: ${full}`)} onMouseEnter={() => setReadout(`Change point ${c.day}: ${full}`)}
                 onBlur={() => setReadout(null)}>
                <line x1={cx} x2={cx} y1={TOP - 6} y2={height - AXIS} className="tl-change-rule" />
                <rect x={cx + 2} y={2} width={colW >= 60 ? 128 : 16} height={16} rx={3} className={`tl-chip tl-chip-${c.classification_hint}`} />
                <text x={cx + 6} y={14} className="tl-chip-text">{colW >= 60 ? HINT_TEXT[c.classification_hint] : HINT_TEXT[c.classification_hint][0]!.toUpperCase()}</text>
              </g>
            );
          })}

          {focusDay && p.focus >= range.from && p.focus <= range.to && (
            <rect x={x(p.focus)} y={TOP - 2} width={colW} height={height - TOP - AXIS + 2} className="tl-focus" data-kind="focus" />
          )}
          {brush && (
            <rect x={x(Math.min(brush.a, brush.b))} y={TOP - 2} width={(Math.abs(brush.b - brush.a) + 1) * colW}
                  height={height - TOP - AXIS + 2} className="tl-brush" />
          )}

          {visible.map((day, k) => {
            const every = Math.ceil(visible.length / 12);
            if (k % every !== 0) return null;
            return <text key={day} x={x(range.from + k) + 2} y={height - 6} className="tl-axis">{visible.length <= 14 ? day.slice(5) : day}</text>;
          })}
        </svg>
      </div>
      <p id="tl-keys" className="hint">
        Keys: Left and Right move the focus day, + and - zoom around it, 0 shows the whole run, Enter opens the day's events.
        Drag across days to zoom to them. Times are UTC.
      </p>
      <p id="tl-readout" className="tl-readout" aria-live="polite">{readout ?? focusText}</p>
    </div>
  );
}
