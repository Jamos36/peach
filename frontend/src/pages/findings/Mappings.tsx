// Framework mappings of a finding (13B, shown on the finding page in 21B). Suggestions come from the site's local
// mapping rules and, on request, from the model; both are recomputed from the evidence on every request and never
// stored. Abstention (no technique) is a valid answer. Each decision (accept, reject, edit) writes a new finding
// version against the latest base version; the server rejects unknown, retired or unsupported IDs.

import { useCallback, useId, useState, type FormEvent } from "react";
import type { FindingView } from "../../api/analysis";
import { describeError } from "../../api/client";
import {
  mappingsApi, type FrameworkName, type MappingDecision, type MappingResult, type MappingSuggestion, type MappingsView,
} from "../../api/frameworks";
import { useCan } from "../../auth";
import { isAvailable, useModules } from "../../modules";
import { Result, useLoad } from "../../components/Load";
import { Chip, ErrorText } from "../../components/ui";
import { formatUtc } from "../investigationForm";

type Failure = ReturnType<typeof describeError>;
const FW: Record<FrameworkName, string> = { attack: "ATT&CK", atlas: "ATLAS" };
const words = (s: string) => s.replaceAll("_", " ");

const REASON_TEXT: Record<string, string> = {
  config_unset: "Framework mapping is not configured on this server (site file frameworks.json).",
  frameworks_not_imported: "No ATT&CK or ATLAS snapshot is imported.",
  module_unavailable: "The frameworks module is not available.",
  no_rule_matched: "No local mapping rule matched the evidence.",
  download_or_presence_only: "The evidence shows a download or presence only, which never receives a technique label.",
  encoding_only: "The evidence shows encoding only, which never receives a technique label.",
  insufficient_evidence: "The evidence is not sufficient for any technique.",
  model_abstained: "The model abstained.",
  all_candidates_rejected: "Every candidate failed the checks against the catalog and the evidence.",
};

const DECISION_TONE = { accepted: "ok", rejected: "off", pending: "warn" } as const;

/** Shown only while the frameworks module is available; a removed module leaves the finding readable. */
export function FindingMappings(props: { view: FindingView; onChanged: () => void }) {
  return isAvailable(useModules(), "frameworks") ? <MappingsPanel {...props} /> : null;
}

function MappingsPanel({ view, onChanged }: { view: FindingView; onChanged: () => void }) {
  const fid = view.finding.finding_id;
  const base = view.latest_version;
  const canWrite = useCan("investigations.write");
  const ids = useId();
  const [load, retry] = useLoad(useCallback((s: AbortSignal) => mappingsApi.list(fid, s), [fid, base]));
  const [result, setResult] = useState<MappingResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<Failure | null>(null);

  async function suggest(model: boolean) {
    setBusy(true);
    setFailure(null);
    try {
      setResult(await mappingsApi.suggest(fid, model));
    } catch (err) {
      setFailure(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  async function decide(d: MappingDecision): Promise<Failure | null> {
    try {
      await mappingsApi.decide(fid, base, [d]);
      setResult(null);
      retry();
      onChanged();
      return null;
    } catch (err) {
      return describeError(err);
    }
  }

  return (
    <section className="panel" aria-labelledby={`${ids}-h`}>
      <h3 id={`${ids}-h`}>Framework mappings</h3>
      <p className="hint">
        Candidate ATT&CK and ATLAS techniques with the facts they rest on and the facts against them. Either framework,
        both or neither may apply: no technique is a valid answer. Each decision writes a new finding version with the
        catalog version used.
      </p>
      <Result load={load} retry={retry}>{(v) => <Decided v={v} />}</Result>
      {canWrite ? (
        <div className="form-actions">
          <button type="button" className="button" disabled={busy} onClick={() => suggest(false)}>Suggest mappings</button>
          <button type="button" className="button" disabled={busy} onClick={() => suggest(true)}>Suggest with model</button>
        </div>
      ) : <p className="hint">Deciding mappings needs the investigations.write permission.</p>}
      {busy && <p className="hint" role="status">Reading the evidence…</p>}
      {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
      {result && <Suggestions r={result} canWrite={canWrite} decide={decide} />}
    </section>
  );
}

function Decided({ v }: { v: MappingsView }) {
  if (v.mappings.length === 0) return <p className="muted">No technique decided for this version.</p>;
  return (
    <table className="data-table compact">
      <caption className="sr-only">Decided mappings</caption>
      <thead><tr><th scope="col">Framework</th><th scope="col">Technique</th><th scope="col">Catalog</th><th scope="col">Decision</th><th scope="col">By</th><th scope="col">Note</th></tr></thead>
      <tbody>
        {v.mappings.map(({ mapping: m, snapshot_active }) => (
          <tr key={`${m.framework}|${m.technique_id}`}>
            <td>{FW[m.framework]}</td>
            <td><code>{m.technique_id}</code>{m.edited_from && <span className="chip-note"> edited from {m.edited_from}</span>}</td>
            <td><code>{m.catalog_version}</code>{!snapshot_active && <span className="chip-note"> (not the active snapshot)</span>}</td>
            <td><Chip tone={DECISION_TONE[m.analyst_decision]}>{m.analyst_decision}</Chip>{m.source && <span className="chip-note"> {m.source}</span>}</td>
            <td>{m.decided_by ?? ""}{m.decided_at && <span className="chip-note"> {formatUtc(m.decided_at)}</span>}</td>
            <td>{m.note ?? ""}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function ReasonList({ reasons }: { reasons: string[] }) {
  return (
    <ul className="plain-list">
      {reasons.map((r) => <li key={r}>{REASON_TEXT[r] ?? words(r)} <code>{r}</code></li>)}
    </ul>
  );
}

function Suggestions({ r, canWrite, decide }: { r: MappingResult; canWrite: boolean; decide: (d: MappingDecision) => Promise<Failure | null> }) {
  const model = r.model.state === "not_requested" ? null : (
    <p className="hint">
      Model: {words(r.model.state)}{r.model.reason && <> <code>{r.model.reason}</code></>}
      {r.model.provenance && <> ({r.model.provenance.provider} / {r.model.provenance.model})</>}. Model suggestions are hypotheses.
    </p>
  );
  if (r.state === "unavailable")
    return <div role="status"><p className="notice notice-muted">Mapping suggestions are unavailable.</p><ReasonList reasons={r.reasons} />{model}</div>;
  return (
    <div aria-label="Mapping suggestions">
      {r.state === "abstained" && (
        <div role="status">
          <p className="notice"><Chip tone="off">Abstained</Chip> No technique: abstention is a valid answer.</p>
          <ReasonList reasons={r.reasons} />
        </div>
      )}
      {model}
      {r.missing.length > 0 && <p className="unknowns">Evidence not read: {r.missing.map((m) => <code key={m}>{m}</code>)}</p>}
      {r.suggestions.length > 0 && (
        <ul className="plain-list">
          {r.suggestions.map((s) => <SuggestionItem key={`${s.framework}|${s.external_id}|${s.source}`} s={s} canWrite={canWrite} decide={decide} />)}
        </ul>
      )}
      {r.rejected.length > 0 && (
        <>
          <h4>Rejected candidates</h4>
          <ul className="plain-list">
            {r.rejected.map((x, i) => <li key={i}><code>{x.framework} {x.external_id}</code> ({x.source}) <code>{x.reason}</code>{x.detail.length > 0 && <span className="chip-note"> {x.detail.join(", ")}</span>}</li>)}
          </ul>
        </>
      )}
    </div>
  );
}

function SuggestionItem({ s, canWrite, decide }: { s: MappingSuggestion; canWrite: boolean; decide: (d: MappingDecision) => Promise<Failure | null> }) {
  const ids = useId();
  const [reason, setReason] = useState("");
  const [edited, setEdited] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [busy, setBusy] = useState(false);

  async function act(kind: "accept" | "reject" | "edit", e?: FormEvent) {
    e?.preventDefault();
    if (!reason.trim()) return setError("Give the reason for this decision.");
    if (kind === "edit" && !edited.trim()) return setError("Give the technique ID to use instead.");
    setError(null);
    setFailure(null);
    setBusy(true);
    const evidence = { matched_facts: s.matched_facts, contrary_facts: s.contrary_facts, note: reason.trim() };
    const d: MappingDecision = kind === "edit"
      ? { framework: s.framework, external_id: edited.trim(), decision: "accepted", source: "analyst", edited_from: s.external_id, ...evidence }
      : { framework: s.framework, external_id: s.external_id, decision: kind === "accept" ? "accepted" : "rejected", source: s.source,
          rule_id: s.rule_id, ...evidence };
    const f = await decide(d);
    setBusy(false);
    if (f) setFailure(f);
  }

  return (
    <li aria-label={`Suggestion ${FW[s.framework]} ${s.external_id}`} className="panel">
      <p className="chip-row">
        <strong>{FW[s.framework]} <code>{s.external_id}</code></strong> {s.name}
        <Chip tone={s.source === "model" ? "warn" : "off"}>{s.source === "model" ? "model hypothesis" : s.source}</Chip>
        {s.rule_id && <code>{s.rule_id}</code>}
        <span className="chip-note">catalog {s.snapshot.version}</span>
      </p>
      <dl className="facts">
        <dt>Matched facts</dt><dd>{s.matched_facts.length ? s.matched_facts.map((f) => <code key={f}>{f}</code>) : <span className="muted">none</span>}</dd>
        <dt>Contrary facts</dt><dd>{s.contrary_facts.length ? s.contrary_facts.map((f) => <code key={f}>{f}</code>) : <span className="muted">none</span>}</dd>
        {s.rationale && <><dt>Rationale</dt><dd>{s.rationale}</dd></>}
      </dl>
      {canWrite && (
        <form className="inline-form" onSubmit={(e) => act("accept", e)} noValidate>
          <label htmlFor={`${ids}-r`}>Reason (required)</label>
          <input id={`${ids}-r`} value={reason} maxLength={2000} onChange={(e) => setReason(e.target.value)} aria-invalid={error ? true : undefined} />
          <button type="submit" className="button" disabled={busy}>Accept</button>
          <button type="button" className="button" disabled={busy} onClick={() => act("reject")}>Reject</button>
          <label htmlFor={`${ids}-e`}>Edited technique ID</label>
          <input id={`${ids}-e`} value={edited} maxLength={32} spellCheck={false} onChange={(e) => setEdited(e.target.value)} />
          <button type="button" className="button" disabled={busy} onClick={() => act("edit")}>Edit</button>
          {error && <p className="field-error" role="alert">{error}</p>}
          {failure && <p className="error-text" role="alert"><ErrorText error={failure} /></p>}
        </form>
      )}
    </li>
  );
}
