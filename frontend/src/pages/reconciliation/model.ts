// Words for coverage-policy reasons, stages and reconciliation causes (08B, 09C). Codes stay visible beside the
// words; an unknown code is shown as it is, never guessed.

export const STAGE_TEXT: Record<string, string> = {
  retrieval: "Retrieval",
  normalization: "Normalization",
  features: "Features",
  baseline: "Baseline",
  change_detection: "Change detection",
  candidate_ranking: "Candidate ranking",
  exploration_sampling: "Exploration sampling",
  sequence_mining: "Sequence mining",
  semantic_retrieval: "Semantic retrieval",
  llm_review: "Model review",
};

export const stageText = (s: string) => STAGE_TEXT[s] ?? s;

export const STAGE_STATE_TEXT: Record<string, string> = {
  complete: "Complete", partial: "Partial", sampled: "Sampled", not_run: "Not run", unavailable: "Unavailable",
  not_declared: "Not declared",
};

/** One partial-label reason in words (argus.discovery.coverage.label). */
export function reasonText(code: string): string {
  const [kind, ...rest] = code.split(":");
  const arg = rest.join(":");
  const [stage = "", detail = ""] = [rest[0], rest.slice(1).join(":")];
  switch (kind) {
    case "policy_not_exhaustive": return `The requested policy is ${arg}, not exhaustive.`;
    case "stage_not_declared": return `${stageText(arg)} is not declared by the policy.`;
    case "job_state": return `The run ended ${arg}, not complete.`;
    case "stage_not_run": return `${stageText(stage)} did not run (${detail}).`;
    case "stage_unavailable": return `${stageText(stage)} was unavailable (${detail}).`;
    case "unknown_denominator": return `${stageText(stage)}: the number of eligible units is unknown (${detail}).`;
    case "sampled": return `${stageText(arg)} was sampled, not processed in full.`;
    case "truncated": return `${stageText(arg)} was truncated.`;
    case "skipped": {
      const [reason, n] = detail.split("=");
      return `${stageText(stage)} skipped ${n} units: ${reason}.`;
    }
    case "incomplete": {
      const [p, e] = detail.split("/");
      return `${stageText(stage)} processed ${p} of ${e} units.`;
    }
    default: return code;
  }
}

export const CAUSE_TEXT: Record<string, string> = {
  budget: "Budget reached",
  source_failure: "Source failure",
  unauthorized: "Not authorized",
  missing_fields: "Missing fields",
  attribution: "Attribution",
  timezone_boundary: "Time zone boundary",
  truncation: "Truncated",
  retention: "Retention expired",
  run_stopped: "Run stopped",
  pending: "Pending",
  unknown: "Unknown (not determined by the record)",
  mixed: "Mixed (see sources)",
  snapshot_change: "Source snapshot changed",
};

export const causeText = (c: string) => CAUSE_TEXT[c] ?? c.replaceAll("_", " ");

export const KIND_TEXT: Record<string, string> = {
  count_mismatch: "Counts differ",
  omitted_in_a: "Omitted in this run",
  omitted_in_b: "Omitted in the other run",
  omitted_in_both: "Omitted in both runs",
};

export const REVIEW_STATE_TEXT: Record<string, string> = {
  not_requested: "Not reviewed",
  outside_review_bound: "Outside review bound",
  unavailable: "Review unavailable",
  failed: "Review failed",
  complete: "Model review complete",
};

/** "a 1, b 2" for a reason -> count map; "none" when empty. */
export function countsText(m: Record<string, number>, words: (k: string) => string = (k) => k): string {
  const e = Object.entries(m).filter(([, n]) => n > 0);
  return e.length ? e.map(([k, n]) => `${words(k)} ${n}`).join(", ") : "none";
}
