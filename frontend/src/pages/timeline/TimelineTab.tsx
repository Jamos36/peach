// Timeline tab (10A): one subject's daily tracks, overlays, ranked periods and the evidence drawer.

import { useCallback, useEffect, useMemo, useState } from "react";
import {
  analysis, type CandidatesView, type CandidateView, type ChangePoint, type ChangesView, type Deviation, type DeviationsView,
  type EventRef, type ReviewView, type TimelineDay, type TimelineView,
} from "../../api/analysis";
import { describeError, type Investigation } from "../../api/client";
import { DataTable, type Column } from "../../components/DataTable";
import { Result, useLoad, type Load } from "../../components/Load";
import { Chip, ErrorText } from "../../components/ui";
import { EvidenceDrawer, type DrawerTarget } from "./EvidenceDrawer";
import {
  COVERAGE_TEXT, daysOf, deviationIndex, deviationText, examinedText, HINT_TEXT, isGap, seriesOptions, zoom, type ViewRange,
} from "./model";
import { periodText, RankedPeriods } from "./RankedPeriods";
import { TimelineChart } from "./TimelineChart";

const STATE_TEXT: Record<string, string> = {
  not_run: "not run for this job",
  config_unset: "not configured on this server",
  expired: "expired under the retention policy",
  failed: "failed",
  changes_unset: "change points not configured",
};

function StateNote({ what, state, reason }: { what: string; state: string; reason?: string | null }) {
  if (state === "available") return null;
  return (
    <li><strong>{what}:</strong> {STATE_TEXT[state] ?? state} <code>{state}</code>{reason && <> <code>{reason}</code></>}</li>
  );
}

function LoadNote({ what, load }: { what: string; load: Load<unknown> }) {
  if (load.state !== "error") return null;
  const e = describeError(load.error);
  return <li><strong>{what}:</strong> <span className="error-text"><ErrorText error={e} /></span></li>;
}

export function TimelineTab({ run, initialSubject }: { run: Investigation; initialSubject?: string }) {
  const job = run.job_id;
  const [timeline, retry] = useLoad(useCallback((s: AbortSignal) => analysis.timeline(job, s), [job]));
  const [devs] = useLoad(useCallback((s: AbortSignal) => analysis.deviations(job, s), [job]));
  const [changes] = useLoad(useCallback((s: AbortSignal) => analysis.changes(job, s), [job]));
  const [cands] = useLoad(useCallback((s: AbortSignal) => analysis.candidates(job, s), [job]));
  return (
    <Result load={timeline} retry={retry}>
      {(t) => t.state === "expired"
        ? <p className="notice notice-muted" role="status">The run's retained daily counts have expired under the retention policy; the timeline can no longer be drawn.</p>
        : <Timeline run={run} t={t} devs={devs} changes={changes} cands={cands} initialSubject={initialSubject} />}
    </Result>
  );
}

function Timeline({ run, t, devs, changes, cands, initialSubject }: {
  run: Investigation; t: TimelineView; devs: Load<DeviationsView>; changes: Load<ChangesView>; cands: Load<CandidatesView>;
  initialSubject?: string;
}) {
  const axis = useMemo(() => daysOf(t.interval.start, t.interval.end), [t.interval.start, t.interval.end]);
  const n = axis.length;
  const [range, setRange] = useState<ViewRange>({ from: 0, to: n - 1 });
  const [focus, setFocus] = useState(0);
  const [mode, setMode] = useState<"chart" | "table">("chart");
  const [drawer, setDrawer] = useState<DrawerTarget | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [reviews, setReviews] = useState<Record<string, ReviewView>>({});

  const deviations = devs.state === "ok" && devs.value.state === "available" ? devs.value.deviations : [];
  const changeList = changes.state === "ok" && changes.value.state === "available" ? changes.value.changes : [];
  const candView: CandidatesView | null = cands.state === "ok" ? {
    ...cands.value, candidates: cands.value.candidates.map((cv) => reviews[cv.candidate.candidate_id] ? { ...cv, review: reviews[cv.candidate.candidate_id]! } : cv),
  } : null;
  const candidates = candView?.state === "available" ? candView.candidates : [];

  // 05C: a subject opened from the run's progress table is offered even before its analysis exists
  const subjects = useMemo(() => [...new Set([...(initialSubject ? [initialSubject] : []), ...deviations.map((d) => d.subject_ref),
                                              ...candidates.map((c) => c.candidate.subject_ref)])], [initialSubject, deviations, candidates]);
  const [subject, setSubject] = useState<string | null>(initialSubject ?? null);
  const subj = subject ?? subjects[0] ?? null;
  const options = useMemo(() => seriesOptions(deviations), [deviations]);
  const [seriesChoice, setSeries] = useState<string | null>(null);
  const series = seriesChoice ?? options[0] ?? "events";

  const dayMap = useMemo(() => new Map(t.days.map((d) => [`${d.source_id}|${d.day}`, d])), [t.days]);
  const devMap = useMemo(() => deviationIndex(deviations, series, subj), [deviations, series, subj]);
  const subjChanges = changeList.filter((c) => !subj || c.subject_ref === subj);
  const subjCands = candidates.filter((c) => !subj || c.candidate.subject_ref === subj);

  useEffect(() => setFocus((f) => Math.min(Math.max(f, range.from), range.to)), [range]);

  function windowDays(cv: CandidateView): string[] {
    return daysOf(cv.candidate.period.start, cv.candidate.period.end);
  }
  function showCandidate(cv: CandidateView) {
    const days = windowDays(cv);
    const a = axis.indexOf(days[0]!), b = axis.indexOf(days.at(-1)!);
    if (a >= 0 && b >= 0) {
      setRange({ from: Math.max(0, a - 1), to: Math.min(n - 1, b + 1) });
      setFocus(a);
    }
    setSelected(cv.candidate.candidate_id);
  }
  function openCandidate(cv: CandidateView) {
    setSelected(cv.candidate.candidate_id);
    setDrawer({ kind: "window", days: windowDays(cv), candidate: cv, label: `window #${cv.candidate.rank}, ${periodText(cv.candidate.period)}` });
  }
  function openCitation(cv: CandidateView, refs: EventRef[], label: string) {
    setSelected(cv.candidate.candidate_id);
    setDrawer({ kind: "citation", refs, candidate: cv, label: `${label} of window #${cv.candidate.rank}` });
  }
  function openDay(day: string) {
    setDrawer({ kind: "window", days: [day], candidate: null, label: `${day} UTC` });
  }
  // A drawer opened for a candidate keeps the latest review (claims become selectable once a review completes).
  const drawerTarget = drawer && drawer.candidate
    ? { ...drawer, candidate: candidates.find((c) => c.candidate.candidate_id === drawer.candidate!.candidate.candidate_id) ?? drawer.candidate } as DrawerTarget
    : drawer;

  const setDate = (which: "from" | "to", value: string) => {
    const i = axis.indexOf(value);
    if (i < 0) return;
    setRange(which === "from" ? { from: i, to: Math.max(i, range.to) } : { from: Math.min(i, range.from), to: i });
  };

  return (
    <div className="timeline-layout">
      <div className="timeline-main">
        <div className="inline-form timeline-controls">
          <label htmlFor="tl-from">From (UTC)</label>
          <input id="tl-from" type="date" value={axis[range.from]} min={axis[0]} max={axis.at(-1)} onChange={(e) => setDate("from", e.target.value)} />
          <label htmlFor="tl-to">to (UTC, inclusive)</label>
          <input id="tl-to" type="date" value={axis[range.to]} min={axis[0]} max={axis.at(-1)} onChange={(e) => setDate("to", e.target.value)} />
          <button type="button" className="button" onClick={() => setRange((r) => zoom(r, n, focus, "in"))} disabled={range.from === range.to}>Zoom in</button>
          <button type="button" className="button" onClick={() => setRange((r) => zoom(r, n, focus, "out"))} disabled={range.from === 0 && range.to === n - 1}>Zoom out</button>
          <button type="button" className="button" onClick={() => setRange({ from: 0, to: n - 1 })}>Whole run</button>
          {options.length > 0 && (
            <label>Deviation series{" "}
              <select value={series} onChange={(e) => setSeries(e.target.value)}>
                {options.map((o) => <option key={o}>{o}</option>)}
              </select>
            </label>
          )}
          {subjects.length > 1 && (
            <label>Subject{" "}
              <select value={subj ?? ""} onChange={(e) => setSubject(e.target.value)}>
                {subjects.map((s) => <option key={s}>{s}</option>)}
              </select>
            </label>
          )}
          <span className="view-toggle" role="group" aria-label="View">
            <button type="button" className="button" aria-pressed={mode === "chart"} onClick={() => setMode("chart")}>Chart</button>
            <button type="button" className="button" aria-pressed={mode === "table"} onClick={() => setMode("table")}>Table</button>
          </span>
        </div>

        <ul className="plain-list analysis-states" aria-label="Analysis availability">
          <LoadNote what="Deviations" load={devs} />
          <LoadNote what="Change points" load={changes} />
          <LoadNote what="Ranked periods" load={cands} />
          {devs.state === "ok" && <StateNote what="Deviations" state={devs.value.state} reason={devs.value.run?.reason} />}
          {changes.state === "ok" && <StateNote what="Change points" state={changes.value.state} reason={changes.value.run?.reason} />}
          {candView && <StateNote what="Ranked periods" state={candView.state} />}
        </ul>
        {run.plan.subject_ids.length > 1 && <p className="hint">Daily counts are per source for all subjects of the run; deviations, change points and ranked periods are for the chosen subject.</p>}

        {mode === "chart" ? (
          <>
            <TimelineChart axis={axis} sources={t.source_ids} days={dayMap} deviations={devMap} series={series} changes={subjChanges}
                           candidates={subjCands} selected={selected} range={range} focus={focus} onRange={setRange}
                           onFocus={setFocus} onCandidate={openCandidate} onOpenDay={openDay} />
            <Legend />
          </>
        ) : (
          <DayTable axis={axis.slice(range.from, range.to + 1)} sources={t.source_ids} days={dayMap} devs={devMap} series={series}
                    changes={subjChanges} candidates={subjCands} onOpenDay={openDay} />
        )}
      </div>

      <div className="timeline-side">
        <h2 className="section-title">Ranked periods</h2>
        <p className="hint">Server order. Each component is shown on its own; there is no combined score.</p>
        {cands.state === "loading" && <p className="muted" aria-busy="true">Checking…</p>}
        {candView?.state === "available" && (
          <RankedPeriods jobId={run.job_id} view={{ ...candView, candidates: subjCands }} selected={selected} onShow={showCandidate}
                         onEvidence={openCandidate} onCitation={openCitation}
                         onReviewed={(cid, r) => setReviews((m) => ({ ...m, [cid]: r }))} />
        )}
        {candView && candView.state !== "available" && <p className="muted">Ranked periods are {STATE_TEXT[candView.state] ?? candView.state}.</p>}
        {drawerTarget && (
          <EvidenceDrawer key={drawerTarget.label} jobId={run.job_id} sources={t.source_ids} target={drawerTarget} onClose={() => setDrawer(null)} />
        )}
      </div>
    </div>
  );
}

function Legend() {
  return (
    <ul className="tl-legend" aria-label="Legend">
      <li><svg width="14" height="12" aria-hidden="true"><rect width="14" height="12" className="tl-bar" /></svg> measured daily count</li>
      <li><svg width="14" height="12" aria-hidden="true"><rect width="14" height="12" className="tl-bar tl-bar-agg" /></svg> A: count from aggregate only (no detailed scan)</li>
      <li><svg width="14" height="12" aria-hidden="true"><line x1="0" x2="14" y1="11" y2="11" className="tl-zero" /></svg> measured zero</li>
      <li><svg width="14" height="12" aria-hidden="true"><rect width="14" height="12" fill="url(#tl-hatch)" className="tl-gap" /></svg> no coverage (gap, not zero)</li>
      <li><svg width="14" height="12" aria-hidden="true"><rect width="14" height="12" className="tl-uncounted" /></svg> covered, count not known per day</li>
      <li>z tick: scored deviation; F flat baseline; L limited support; C cold start</li>
      <li>dashed rule: change point with its hint ({Object.values(HINT_TEXT).join(", ")})</li>
      <li>shaded band: ranked window #</li>
    </ul>
  );
}

interface Row { key: string; day: string; source: string }

function DayTable({ axis, sources, days, devs, series, changes, candidates, onOpenDay }: {
  axis: string[]; sources: string[]; days: Map<string, TimelineDay>;
  devs: Map<string, Deviation>; series: string;
  changes: ChangePoint[]; candidates: CandidateView[]; onOpenDay: (d: string) => void;
}) {
  const rows: Row[] = sources.flatMap((s) => axis.map((d) => ({ key: `${s}|${d}`, day: d, source: s })));
  const rankOn = (day: string) => candidates.filter((c) => daysOf(c.candidate.period.start, c.candidate.period.end).includes(day)).map((c) => `#${c.candidate.rank}`).join(" ");
  const changeOn = (r: Row) => changes.filter((c) => c.day === r.day && c.source_id === r.source)
    .map((c) => `${c.feature}${c.key ? `:${c.key}` : ""} ${HINT_TEXT[c.classification_hint]}`).join("; ");
  const columns: Column<Row>[] = [
    { key: "day", header: "Day (UTC)", value: (r) => r.day, render: (r) => <span className="nowrap">{r.day}</span> },
    { key: "source", header: "Source", value: (r) => r.source },
    { key: "coverage", header: "Coverage", value: (r) => days.get(r.key)?.state ?? null,
      render: (r) => { const d = days.get(r.key); return d ? <Chip tone={d.state === "examined" ? "ok" : d.state === "incomplete" ? "warn" : "danger"}>{COVERAGE_TEXT[d.state]}</Chip> : <span className="unknown">not reported</span>; } },
    { key: "events", header: "Events", numeric: true, value: (r) => days.get(r.key)?.events ?? null,
      render: (r) => { const d = days.get(r.key); return d?.events ?? <span className="unknown">{d && isGap(d) ? "gap" : "unknown"}</span>; } },
    { key: "how", header: "Examined by", value: (r) => { const d = days.get(r.key); return d ? examinedText(d) : null; },
      render: (r) => { const d = days.get(r.key); return (d && examinedText(d)) ?? <span className="unknown">{d && isGap(d) ? "not examined" : "not recorded"}</span>; } },
    { key: "dev", header: `Deviation (${series})`, value: (r) => { const v = devs.get(r.key); return v ? deviationText(v) : null; },
      render: (r) => { const v = devs.get(r.key); return v ? deviationText(v) : <span className="muted">none stored</span>; } },
    { key: "change", header: "Change point", value: (r) => changeOn(r) || null, render: (r) => changeOn(r) || <span className="muted">none</span> },
    { key: "rank", header: "Ranked window", value: (r) => rankOn(r.day) || null, render: (r) => rankOn(r.day) || <span className="muted">none</span> },
    { key: "open", header: "Source events", value: () => null, render: (r) => <button type="button" className="link-button" onClick={() => onOpenDay(r.day)}>Open {r.day}</button> },
  ];
  return (
    <DataTable caption="Daily timeline (table view of the chart)" columns={columns} rows={rows} rowKey={(r) => r.key}
               empty={<p>The run interval has no days.</p>} />
  );
}

