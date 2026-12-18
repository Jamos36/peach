// Versioned comparison of a finding (10C): what changed between two stored versions (claims added, removed or
// relabeled, evidence references, disposition and levels) and the challenge results recorded in between.
// Observed facts, hypotheses and analyst notes keep their kind labels throughout.

import { Fragment, useCallback, useState } from "react";
import type { Claim, EventRef, FindingView } from "../../api/analysis";
import { ApiError } from "../../api/client";
import { challengeApi, type ChallengeRecord } from "../../api/challenge";
import { useLoad } from "../../components/Load";
import { Chip } from "../../components/ui";
import { formatUtc } from "../investigationForm";
import { diffVersions, isEmptyDiff, refKey, refLabel } from "./model";

const KIND_TEXT: Record<Claim["kind"], string> = { observed: "Observed", hypothesis: "Hypothesis", analyst_note: "Analyst note" };

function ClaimLine({ c }: { c: Claim }) {
  return <><Chip tone="off">{KIND_TEXT[c.kind]}</Chip> <span className={c.kind === "hypothesis" ? "ex-layer-key ex-layer-hypothesis" : undefined}>{c.text}</span></>;
}

function Refs({ refs }: { refs: EventRef[] }) {
  return <>{refs.map((r) => <code key={refKey(r)}>{r.source_id} {refLabel(r)}</code>)}</>;
}

export function VersionCompare({ versions }: { versions: FindingView[] }) {
  const sorted = [...versions].sort((x, y) => x.finding.version - y.finding.version);
  const latest = sorted.at(-1)!.finding.version;
  const [from, setFrom] = useState(sorted.length > 1 ? sorted.at(-2)!.finding.version : latest);
  const [to, setTo] = useState(latest);
  if (sorted.length < 2) return <p className="hint">Only one version is stored; there is nothing to compare yet.</p>;
  const a = sorted.find((v) => v.finding.version === from) ?? sorted[0]!;
  const b = sorted.find((v) => v.finding.version === to) ?? sorted.at(-1)!;
  const d = diffVersions(a, b);
  const pick = (id: string, label: string, value: number, set: (n: number) => void) => (
    <>
      <label htmlFor={id}>{label}</label>
      <select id={id} value={value} onChange={(e) => set(Number(e.target.value))}>
        {sorted.map((v) => <option key={v.finding.version} value={v.finding.version}>{v.finding.version}</option>)}
      </select>
    </>
  );
  return (
    <section aria-labelledby="vc-h" className="version-compare">
      <h2 id="vc-h" className="section-title">Compare versions</h2>
      <div className="inline-form">{pick("vc-from", "From version", from, setFrom)}{pick("vc-to", "To version", to, setTo)}</div>
      {from === to ? <p className="hint">Choose two different versions.</p>
        : isEmptyDiff(d) ? <p className="muted">No difference in claims, evidence references, disposition or levels between version {d.from} and {d.to}.</p>
        : (
          <dl className="facts diff" aria-label={`Changes from version ${d.from} to ${d.to}`}>
            {d.claimsAdded.length > 0 && <><dt>Claims added</dt><dd><ul className="plain-list">{d.claimsAdded.map((c, i) => <li key={i} data-diff="added"><ClaimLine c={c} /></li>)}</ul></dd></>}
            {d.claimsRemoved.length > 0 && <><dt>Claims removed</dt><dd><ul className="plain-list">{d.claimsRemoved.map((c, i) => <li key={i} data-diff="removed"><ClaimLine c={c} /></li>)}</ul></dd></>}
            {d.labels.length > 0 && <><dt>Claims relabeled</dt><dd><ul className="plain-list">{d.labels.map((l, i) => <li key={i} data-diff="labeled"><ClaimLine c={l.claim} /> <span className="chip-note">{l.from.replace("_", " ")} → {l.to.replace("_", " ")}</span></li>)}</ul></dd></>}
            {d.removedRecorded.length > 0 && <><dt>Removal records</dt><dd><ul className="plain-list">{d.removedRecorded.map((r, i) => <li key={i}><ClaimLine c={r.claim} /> <span className="chip-note">by {r.by}: {r.reason}</span></li>)}</ul></dd></>}
            {d.refsAdded.length > 0 && <><dt>Evidence references added</dt><dd className="chip-row"><Refs refs={d.refsAdded} /></dd></>}
            {d.refsRemoved.length > 0 && <><dt>Evidence references removed</dt><dd className="chip-row"><Refs refs={d.refsRemoved} /></dd></>}
            {d.fields.map((f) => <Fragment key={f.label}><dt>{f.label}</dt><dd data-diff="field"><del>{f.from}</del> → <ins>{f.to}</ins></dd></Fragment>)}
          </dl>
        )}
      <ChallengesBetween fid={b.finding.finding_id} from={Math.min(from, to)} to={Math.max(from, to)} />
    </section>
  );
}

const outcomeText = (r: ChallengeRecord) => {
  const n = (a: string) => r.outcomes.filter((o) => o.action === a).length;
  return [`${n("removed")} removed`, `${n("labeled_unresolved")} labeled unresolved`, `${n("labeled_supported")} labeled supported`].join(", ");
};

/** Challenge, deepen and decision records that produced a version in the range. Absent on older servers. */
function ChallengesBetween({ fid, from, to }: { fid: string; from: number; to: number }) {
  const [load] = useLoad(useCallback((s: AbortSignal) => challengeApi.list(fid, s), [fid]));
  if (load.state === "loading") return null;
  if (load.state === "error") {
    const missing = load.error instanceof ApiError && (load.error.status === 404 || load.error.status === 405);
    return <p className="hint">{missing ? "Challenge history is not available on this server." : "Challenge history could not be read."}</p>;
  }
  const records = load.value.records.filter((r) => r.result_version !== null && r.result_version > from && r.result_version <= to);
  if (records.length === 0) return <p className="hint">No challenge or decision produced a version in this range.</p>;
  return (
    <>
      <h3>Challenge results in this range</h3>
      <ul className="plain-list" aria-label="Challenge results">
        {records.map((r) => (
          <li key={r.record_id}>
            <Chip tone="off">{r.kind}</Chip> version {r.base_version} → {r.result_version}, {formatUtc(r.at)}
            {r.outcomes.length > 0 && <span className="chip-note">{outcomeText(r)}</span>}
            {r.model && <span className="chip-note">model review: {r.model.state}{r.model.reason ? ` (${r.model.reason})` : ""}</span>}
            {r.reason && <span className="chip-note">reason: {r.reason}</span>}
          </li>
        ))}
      </ul>
    </>
  );
}
