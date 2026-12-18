// Display helpers for the AI governance page (12B). Pure text mapping of server values: no state is inferred.

import type { AIEvidence, AISummary, EvidenceStateName, ExplanationKind, MatchBasis, ModelRef, StateValue } from "../../api/aigov";

export const STATE_LABEL: Record<EvidenceStateName, string> = {
  authorized: "Authorized",
  transferred: "Transferred",
  present: "Present",
  executed: "Executed",
  remotely_invoked: "Remotely invoked",
};

export const VALUE_LABEL: Record<StateValue, string> = {
  observed: "Observed",
  not_observed: "Not observed (covered)",
  unknown: "Unknown",
};

export const KIND_LABEL: Record<ExplanationKind, string> = {
  approved_local_development: "Approved local development",
  approved_exception: "Approved exception",
  other: "Other",
};

const BASIS_TEXT: Record<string, string> = {
  observed: "seen in the records",
  grants_loaded: "grant export loaded; no grant names this model",
  grants_not_loaded: "no grant export loaded",
  catalog_unmatched: "model not in the catalog",
  repository_unknown: "catalog names no repository for this model",
  no_source_for_repository: "no declared source logs this model's repository",
  no_source_configured: "no source of this kind is declared",
};

/** Why a state has its value, in words. `incomplete_coverage:a,b` and `covered:a,b` name the sources. */
export function basisText(basis: string): string {
  const [head, list] = basis.split(/:(.*)/s, 2) as [string, string | undefined];
  if (head === "incomplete_coverage") return `not every source able to see it was examined for the whole period: ${list}`;
  if (head === "covered") return `examined for the whole period: ${list}`;
  return BASIS_TEXT[basis] ?? basis;
}

export const MATCH_TEXT: Record<MatchBasis, string> = {
  hash: "Strong: hash",
  route: "Strong: route",
  grant: "Strong: grant",
  name_version: "Weak: name and version",
  name: "Weak: name only",
  ambiguous: "Ambiguous",
  unmatched: "Unmatched",
};

export function modelText(m: ModelRef): string {
  const name = [m.model, m.version].filter(Boolean).join(" ");
  return name || m.route || (m.sha256 ? `hash ${m.sha256.slice(0, 12)}…` : "unnamed artifact");
}

export function sameModel(a: ModelRef, b: ModelRef): boolean {
  return a.catalog_id === b.catalog_id && a.model === b.model && a.version === b.version && a.sha256 === b.sha256 && a.route === b.route;
}

/** Evidence items behind one subject x model summary. */
export function evidenceOf(all: AIEvidence[], s: AISummary): AIEvidence[] {
  return all.filter((e) => e.subject_id === s.subject_id && sameModel(e.model, s.model));
}

/** Principals a delegated agent acted for, as the evidence recorded them. */
export function onBehalfOf(items: AIEvidence[]): string[] {
  return [...new Set(items.flatMap((e) => e.on_behalf_of))].sort();
}

/** Distinct match bases of observed (non-grant) evidence. */
export function matchBases(items: AIEvidence[]): MatchBasis[] {
  return [...new Set(items.filter((e) => e.match_basis !== "grant").map((e) => e.match_basis))];
}
