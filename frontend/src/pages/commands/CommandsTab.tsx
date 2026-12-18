// Commands tab (11B): parsed launches of the run read live within its scope, with the redacted source text, its
// structure, review flags, uncertainty, lineage, frequency comparison, an optional model hypothesis and a link to the
// day in the timeline.
//
// Display safety: every record string is rendered as a React text node (escaped). No dangerouslySetInnerHTML, no
// auto-linking of URLs or paths found in records, no run, copy-to-shell or decode actions. The only anchor is the
// source's own link template (http(s) only, see SourceJump).

import { useCallback, useState } from "react";
import { describeError, type Investigation } from "../../api/client";
import {
  commands, type CommandRow, type FrequencyView, type HistoryState, type ParsedCommand, type ShapeFrequency, type SummaryView,
} from "../../api/commands";
import { DataTable, type Column } from "../../components/DataTable";
import { Result, useLoad } from "../../components/Load";
import { Chip, ErrorText } from "../../components/ui";
import { SourceJump } from "../timeline/EvidenceDrawer";

export const FAMILY_TEXT: Record<string, string> = {
  cmd: "CMD", powershell: "PowerShell", wsl: "WSL", posix_shell: "Unix shell", python: "Python", node: "Node.js",
  perl: "Perl", ruby: "Ruby", windows_script_host: "Windows Script Host", mshta: "MSHTA", unknown: "Unknown",
};

const TRUNCATION_TEXT: Record<string, string> = {
  source_flag: "the source marked the text as truncated",
  known_limit: "length equals a known platform limit; the text may be cut",
  input_bound: "cut at the configured parsing bound",
  token_bound: "more arguments than the configured bound",
  unterminated_quote: "the text ends inside a quote",
  nesting_bound: "inline command not parsed further (nesting bound)",
};

const INCOMPLETE_TEXT: Record<string, string> = {
  missing_command_line: "no command line in the record",
  missing_executable: "no executable in the record",
  missing_parent: "the parent is not among the records read",
  no_parent_reference: "the record names no parent",
  parent_unresolvable: "parent pid without host or start time to bound the match",
  ambiguous_parent: "more than one possible parent",
  parent_name_mismatch: "the linked parent's image differs from the recorded parent name",
  depth_bound: "parent chain cut at the configured depth",
  cycle: "parent chain loops",
  fragment: "one part of several",
  no_process_link: "not linked to a launch record",
};

const HISTORY_TEXT: Record<HistoryState, string> = {
  covered: "rest of the run (every day covered)",
  not_covered: "unknown: the run did not cover every day of the comparison period",
  scan_bound: "unknown: more records than the scan bound",
  source_truncated: "unknown: the source truncated its answer",
  not_applicable: "nothing to compare: the window is the whole run",
};

export function codesOf(p: ParsedCommand): { flags: string[]; truncation: string[]; incomplete: string[] } {
  return {
    flags: p.indicators.map((i) => i.code),
    truncation: p.truncation,
    incomplete: [...new Set([...p.incomplete, ...(p.lineage?.incomplete ?? [])])],
  };
}

const ratio = (c: { numerator: number; denominator: number } | null) => (c ? `${c.numerator} of ${c.denominator}` : null);
const time = (iso: string) => iso.replace("T", " ").replace(/(\.\d+)?(\+00:00|Z)$/, "");

export function CommandsTab({ run, onOpenDay }: { run: Investigation; onOpenDay: (day: string, subject: string | null) => void }) {
  const subjects = run.plan.subject_ids;
  const [subject, setSubject] = useState(subjects[0] ?? "");
  const [day, setDay] = useState("");
  const [cursors, setCursors] = useState<string[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const cursor = cursors.at(-1);
  const fetchPage = useCallback((s: AbortSignal) => commands.page(run.job_id, { subject: subject || undefined, window: day || undefined, cursor, limit: 50 }, s),
                                [run.job_id, subject, day, cursor]);
  const [load, retry] = useLoad(fetchPage);
  const reset = () => { setCursors([]); setSelected(null); };

  return (
    <>
      <div className="inline-form events-toolbar">
        {subjects.length > 1 && (
          <label>Subject{" "}
            <select value={subject} onChange={(e) => { setSubject(e.target.value); reset(); }}>
              {subjects.map((s) => <option key={s}>{s}</option>)}
            </select>
          </label>
        )}
        <label htmlFor="cmd-day">UTC day</label>
        <input id="cmd-day" type="date" value={day} min={run.plan.interval.start.slice(0, 10)}
               onChange={(e) => { setDay(e.target.value); reset(); }} />
        {day && <button type="button" className="link-button" onClick={() => { setDay(""); reset(); }}>Whole run interval</button>}
      </div>
      <p className="hint">
        Process launches read live from the source within the run's approved scope and parsed in memory; nothing is stored.
        Text is redacted and shown as plain text. Flags are reasons for review, not verdicts; encoded content is never decoded.
      </p>
      <Result load={load} retry={retry}>
        {(page) => page.state === "expired" ? (
          <p className="notice notice-muted" role="status">
            {page.reason === "scope_expired" ? "The approved scope has expired; records can no longer be read for this run." : "This run's data has expired."}
          </p>
        ) : page.state === "config_unset" ? (
          <p className="notice notice-muted" role="status">Command review is not configured on this server (site file <code>commands.json</code>).</p>
        ) : (
          <>
            <CommandTable rows={page.commands} selected={selected} onSelect={(r) => setSelected(r.parsed.record_id)} />
            <ul className="plain-list unknowns" aria-label="Page notes">
              {page.without_process > 0 && <li>{page.without_process} record(s) on this page carry no process data and are not listed.</li>}
              {page.uncitable > 0 && <li>{page.uncitable} process record(s) have no event id or locator and are not listed (no evidence link).</li>}
              {page.withheld > 0 && <li>{page.withheld} row(s) the source returned outside the approved scope were dropped.</li>}
              <li>Captured script text (script blocks, shell history) is not mapped by this source yet; only launches are shown.</li>
            </ul>
            <div className="form-actions">
              {cursors.length > 0 && <button type="button" className="button" onClick={() => { setCursors(cursors.slice(0, -1)); setSelected(null); }}>Previous page</button>}
              {page.next_cursor && <button type="button" className="button" onClick={() => { setCursors([...cursors, page.next_cursor!]); setSelected(null); }}>Next page</button>}
              {page.truncated && <Chip tone="warn">Truncated by the source</Chip>}
            </div>
            {(() => {
              const row = page.commands.find((r) => r.parsed.record_id === selected);
              return row ? (
                <CommandDetail key={row.parsed.record_id} jobId={run.job_id} row={row} subject={subject} day={day}
                               onClose={() => setSelected(null)} onOpenDay={() => onOpenDay(row.day, subject || null)} />
              ) : null;
            })()}
          </>
        )}
      </Result>
    </>
  );
}

function Markers({ p }: { p: ParsedCommand }) {
  const c = codesOf(p);
  return (
    <span className="chip-row">
      {c.flags.map((f) => <Chip key={f} tone="warn" title="Reason for review, not a verdict">{f}</Chip>)}
      {c.truncation.length > 0 && <Chip tone="off" title={c.truncation.join(", ")}>Truncated</Chip>}
      {c.incomplete.length > 0 && <Chip tone="off" title={c.incomplete.join(", ")}>Incomplete</Chip>}
      {c.flags.length + c.truncation.length + c.incomplete.length === 0 && <span className="muted">none</span>}
    </span>
  );
}

function CommandTable({ rows, selected, onSelect }: { rows: CommandRow[]; selected: string | null; onSelect: (r: CommandRow) => void }) {
  const columns: Column<CommandRow>[] = [
    { key: "time", header: "Time (UTC)", value: (r) => r.timestamp, render: (r) => <span className="nowrap tabular">{time(r.timestamp)}</span> },
    { key: "family", header: "Family", value: (r) => FAMILY_TEXT[r.parsed.family] ?? r.parsed.family },
    { key: "shape", header: "Shape", value: (r) => r.shape, render: (r) => <code className="cmd-text">{r.shape}</code> },
    { key: "markers", header: "Flags and markers", value: (r) => codesOf(r.parsed).flags.join(" ") || null, render: (r) => <Markers p={r.parsed} /> },
    { key: "open", header: "Detail", value: () => null,
      render: (r) => (
        <button type="button" className="link-button" aria-pressed={selected === r.parsed.record_id} onClick={() => onSelect(r)}>
          Review
        </button>
      ) },
  ];
  return (
    <DataTable caption="Parsed command launches" columns={columns} rows={rows} rowKey={(r) => r.parsed.record_id}
               filterLabel="Filter commands" onRowActivate={onSelect}
               empty={<p>No process launches from this source for the subject in this range. Records without process data are not listed.</p>} />
  );
}

function Tokens({ p }: { p: ParsedCommand }) {
  return (
    <ol className="cmd-tokens" aria-label="Tokens">
      {p.tokens.map((t, i) => (
        <li key={i}>
          <span className="muted">{t.kind}</span> <code className="cmd-text">{t.text}</code>
          {t.cut && <Chip tone="off" title="This argument may be incomplete">may be cut</Chip>}
        </li>
      ))}
    </ol>
  );
}

function CommandDetail({ jobId, row, subject, day, onClose, onOpenDay }: {
  jobId: string; row: CommandRow; subject: string; day: string; onClose: () => void; onOpenDay: () => void;
}) {
  const p = row.parsed;
  const c = codesOf(p);
  return (
    <section className="panel cmd-detail" aria-label="Command detail">
      <div className="drawer-head">
        <h2 className="section-title">{FAMILY_TEXT[p.family] ?? p.family} launch, {time(row.timestamp)} UTC</h2>
        <button type="button" className="button" onClick={onClose}>Close</button>
      </div>
      <dl className="facts">
        <dt>Record</dt><dd><code>{p.record_id}</code></dd>
        <dt>Subject</dt><dd>{row.subject_ref ?? <span className="unknown">not recorded</span>}</dd>
        <dt>Device</dt><dd>{row.device_ref ?? <span className="unknown">not recorded</span>}</dd>
        <dt>Source</dt><dd><SourceJump link={row.link} /></dd>
        <dt>Timeline</dt><dd><button type="button" className="link-button" onClick={onOpenDay}>Show {row.day} in the timeline</button></dd>
      </dl>

      <h3>Redacted command line</h3>
      {p.command_line === null ? <p className="unknown">No command line in the record.</p>
        : <pre className="cmd-source">{p.command_line}</pre>}
      <p className="hint">Secrets are replaced by a marker. Plain text only: nothing here is a link or can be run or decoded.</p>

      <h3>Structure</h3>
      <dl className="facts">
        <dt>Executable</dt><dd>{p.executable ? <code className="cmd-text">{p.executable}</code> : <span className="unknown">not recorded</span>}</dd>
        <dt>Shape</dt><dd><code className="cmd-text">{row.shape}</code></dd>
        {p.operators.length > 0 && <><dt>Operators</dt><dd>{p.operators.map((o, i) => <code key={i}>{o}</code>)}</dd></>}
        {p.script_refs.length > 0 && (
          <><dt>References</dt><dd><ul className="plain-list">{p.script_refs.map((r, i) => (
            <li key={i}><span className="muted">{r.kind.replaceAll("_", " ")}{r.via ? ` via ${r.via}` : ""}:</span> <code className="cmd-text">{r.value}</code></li>
          ))}</ul></dd></>
        )}
      </dl>
      <Tokens p={p} />
      {p.nested.length > 0 && (
        <>
          <h3>Inline commands</h3>
          {p.nested.map((n, i) => <div key={i} className="cmd-nested"><span className="muted">{FAMILY_TEXT[n.family] ?? n.family}</span><Tokens p={n} /></div>)}
        </>
      )}

      <h3>Review flags and uncertainty</h3>
      <ul className="plain-list" aria-label="Flags and uncertainty">
        {p.indicators.map((i) => <li key={i.code}><Chip tone="warn">{i.code}</Chip> {i.reason}</li>)}
        {c.truncation.map((t) => <li key={t}><Chip tone="off">truncated: {t}</Chip> {TRUNCATION_TEXT[t] ?? ""}</li>)}
        {c.incomplete.map((t) => <li key={t}><Chip tone="off">incomplete: {t}</Chip> {INCOMPLETE_TEXT[t] ?? ""}</li>)}
        {c.flags.length + c.truncation.length + c.incomplete.length === 0 && <li className="muted">No flags, truncation or gaps recorded.</li>}
      </ul>
      <p className="hint">Flags are reasons to look closer. Encoded or obfuscated content alone never raises an alert.</p>

      <h3>Parent chain</h3>
      {p.lineage && p.lineage.ancestors.length > 0 ? (
        <ol className="plain-list" aria-label="Parent chain">
          {p.lineage.ancestors.map((a, i) => <li key={a}><code>{a}</code> <span className="muted">matched by {p.lineage!.links[i] === "guid" ? "process GUID" : "host, pid and start time"}</span></li>)}
        </ol>
      ) : <p className="unknown">No parent found among the records of this page.</p>}
      <p className="hint">Parents are looked up among the records of the current page only.</p>

      <h3>Frequency</h3>
      <Frequency jobId={jobId} subject={subject} day={day} shape={row.shape} />

      <h3>Model summary</h3>
      <Summary jobId={jobId} row={row} />
    </section>
  );
}

function Frequency({ jobId, subject, day, shape }: { jobId: string; subject: string; day: string; shape: string }) {
  const fetchFreq = useCallback((s: AbortSignal) => commands.frequency(jobId, { subject: subject || undefined, window: day || undefined }, s), [jobId, subject, day]);
  const [load, retry] = useLoad(fetchFreq);
  return (
    <Result load={load} retry={retry}>
      {(f) => <FrequencyFacts f={f} item={f.shapes.find((x) => x.shape === shape) ?? null} />}
    </Result>
  );
}

export function FrequencyFacts({ f, item }: { f: FrequencyView; item: ShapeFrequency | null }) {
  if (f.state !== "available") return <p className="unknown">Frequency is not available ({f.state}).</p>;
  if (!item) return <p className="unknown">This shape was not counted for the subject in the window.</p>;
  const period = f.window ? `${time(f.window.start)} to ${time(f.window.end)} UTC` : "window";
  return (
    <dl className="facts" aria-label="Frequency comparison">
      <dt>In the window</dt>
      <dd>{ratio(item.window) ? <><span className="tabular">{ratio(item.window)}</span> launches of the subject <span className="muted">({period})</span></>
        : <span className="unknown">unknown: the read stopped at the scan bound</span>}</dd>
      <dt>Rest of the run</dt>
      <dd>{ratio(item.history) ? <><span className="tabular">{ratio(item.history)}</span> launches <span className="muted">({f.comparison.map((p) => `${time(p.start)} to ${time(p.end)}`).join("; ")} UTC)</span></>
        : <span className="unknown">{f.history ? HISTORY_TEXT[f.history] : "unknown"}</span>}</dd>
      <dt>First seen in run</dt>
      <dd>{item.first_seen_in_run === null ? <span className="unknown">unknown</span>
        : item.first_seen_in_run ? <Chip tone="warn">First seen in this window</Chip> : <>No, first seen {item.first_seen ? time(item.first_seen) : ""} UTC</>}</dd>
      {f.peers !== "off" && (
        <>
          <dt>Other subjects of the run</dt>
          <dd>{item.peers ? <span className="tabular">{item.peers.subjects_with_shape} of {item.peers.subjects} used this shape</span>
            : <span className="unknown">{f.peers === "none" ? "no other subjects in the run" : "unknown"}</span>}</dd>
        </>
      )}
    </dl>
  );
}

function Summary({ jobId, row }: { jobId: string; row: CommandRow }) {
  const [state, setState] = useState<{ busy: boolean; view?: SummaryView; failure?: ReturnType<typeof describeError> }>({ busy: false });
  async function run() {
    setState({ busy: true });
    try {
      setState({ busy: false, view: await commands.summary(jobId, row.link) });
    } catch (err) {
      setState({ busy: false, failure: describeError(err) });
    }
  }
  const v = state.view;
  return (
    <div className="review" aria-live="polite">
      {!v?.summary && (
        <button type="button" className="button" onClick={run} disabled={state.busy} aria-busy={state.busy}>
          {state.busy ? "Summarizing…" : "Summarize with model"}
        </button>
      )}
      <p className="hint">The model sees the redacted structure only (no encoded content) and answers with hypotheses, not findings.</p>
      {state.failure && <p className="error-text"><ErrorText error={state.failure} /></p>}
      {v && v.state !== "complete" && (
        <p className="notice notice-muted" role="status">
          Model summary {v.state === "unavailable" ? "unavailable" : v.state}{v.reason && <> <code>{v.reason}</code></>}. The parsed structure above does not depend on a model.
        </p>
      )}
      {v?.summary && (
        <div aria-label="Model hypothesis">
          <p><Chip tone="off">Model hypothesis</Chip> <span className="muted">{v.summary.model_provenance.provider} / {v.summary.model_provenance.model}, {time(v.summary.produced_at)} UTC</span></p>
          <h4>Possible purposes</h4>
          <ul className="claims">
            {v.summary.purpose_hypotheses.map((h, i) => (
              <li key={i}>{h.purpose} <Chip tone="off">confidence {h.confidence}</Chip>{h.basis.length > 0 && <span className="muted"> (basis: {h.basis.join("; ")})</span>}</li>
            ))}
          </ul>
          {v.summary.flag_notes.length > 0 && (
            <><h4>Flags explained</h4><ul className="claims">{v.summary.flag_notes.map((n) => <li key={n.code}><code>{n.code}</code> {n.explanation}</li>)}</ul></>
          )}
          {v.summary.benign_alternatives.length > 0 && (
            <><h4>Benign alternatives</h4><ul className="claims">{v.summary.benign_alternatives.map((a, i) => <li key={i}>{a}</li>)}</ul></>
          )}
          <h4>Uncertainty</h4>
          <p>{v.summary.uncertainty}</p>
        </div>
      )}
    </div>
  );
}
