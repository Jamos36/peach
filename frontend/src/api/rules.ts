// Detection rules and workflows (15B, 15D). Types mirror backend/src/argus/rules/{model,store,replay,metrics,
// validate,workflow}.py and backend/src/argus/api/rules_routes.py. Every figure is the server's: counts, forecasts and
// analyst time are shown as reported (unknown stays unknown), and validation issues come from the server.

import { request } from "./client";

const enc = encodeURIComponent;
const get = <T>(path: string, signal?: AbortSignal) => request<T>("GET", path, { signal });

export type FactKind = "deviation" | "change_point" | "candidate" | "command" | "aigov" | "correlation_link";
export type FieldType = "num" | "str" | "bool" | "list";
export type Op = "eq" | "ne" | "gt" | "gte" | "lt" | "lte" | "abs_gte" | "in" | "contains";

export interface Test {
  field: string;
  op: Op;
  value: boolean | number | string | string[];
}

export interface FactCondition {
  type: "fact";
  kind: FactKind;
  where: Test[];
  min_count: number;
}
export interface GroupCondition {
  type: "all" | "any";
  of: Condition[];
}
export interface NotCondition {
  type: "not";
  of: Condition;
}
export type Condition = FactCondition | GroupCondition | NotCondition;

export interface Judgment {
  task: string;
  prompt_template: string;
  prompt_version: string;
  route: string;
}

export interface TechniqueRef {
  framework: "attack" | "atlas";
  external_id: string;
}

export interface RuleDefinition {
  name: string;
  description: string;
  condition: Condition;
  dedup_by: ("subject" | "day")[];
  cooldown_days: number;
  severity_hint: "low" | "medium" | "high";
  judgment: Judgment | null;
  techniques: TechniqueRef[];
}

export interface Approval {
  approval_id: number;
  rule_id: string;
  revision: number;
  revision_hash: string;
  level: "shadow" | "limited_rollout";
  approver: string;
  approved_at: string;
  revoked_at: string | null;
  revoked_reason: string | null;
}

export type RevisionState = "draft" | "proposed" | "approved_for_shadow" | "superseded";

export interface Revision {
  rule_id: string;
  revision: number;
  content_hash: string;
  definition: RuleDefinition;
  origin: "analyst" | "model_proposal";
  state: RevisionState;
  author: string;
  created_at: string;
  proposed_at: string | null;
  approvals: Approval[];
}

export interface Issue {
  path: string;
  code: string;
  message: string;
}

export interface ValidationView {
  valid: boolean;
  issues: Issue[];
  content_hash: string | null;
}

export interface Catalog {
  kinds: { kind: FactKind; capability: string; available: boolean; fields: Record<string, FieldType> }[];
  operators: Record<FieldType, Op[]>;
  judgment_available: boolean;
  step_types: { type: StepType; capability: string; available: boolean }[];
  sources: { source_id: string; name: string }[];
  analyst_minutes_configured: boolean;
}

export interface ProposalView {
  state: "complete" | "unavailable" | "failed";
  reason: string | null;
  revision: Revision | null;
  issues: Issue[];
}

export interface JobReplay {
  job_id: string;
  state: string;
  reason: string | null;
  missing_kinds: string[];
  examined_days: number;
  matches: number;
}

export interface DayCount {
  day: string;
  examined: boolean;
  matches: number;
  would_alert: number;
  duplicates: number;
  cooled: number;
}

export interface Forecast {
  state: "available" | "insufficient_coverage";
  examined_days: number;
  min_days: number;
  mean_per_day: number | null;
  median_per_day: number | null;
  p95_per_day: number | null;
  max_per_day: number | null;
}

/** A stored replay as rollout evidence (counts only; GET /rules/{id}/revisions/{n}/replays). */
export interface ReplaySummary {
  replay_id: string;
  created_at: string;
  expires_at: string | null;
  requested_by: string;
  revision_hash: string;
  current: boolean;
  runs: number;
  examined_days: number;
  matches: number;
  would_alert: number;
  forecast: Forecast;
}

export interface ReplayView {
  replay_id: string;
  result: { jobs: JobReplay[]; judgment: "none" | "not_evaluated" };
}

export interface AnalystTime {
  basis: "measured" | "configured" | "unknown";
  minutes_per_alert: number | null;
  reviewed_alerts: number | null;
  historical_minutes: number | null;
  expected_minutes_per_day: number | null;
  reason: string | null;
}

export interface RevisionMetrics {
  rule_id: string;
  revision: number;
  revision_hash: string;
  replay_id: string;
  historical_matches: number;
  would_alert: number;
  duplicates: number;
  cooled: number;
  days: DayCount[];
  forecast: Forecast;
  analyst_time: AnalystTime;
}

// Workflows -----------------------------------------------------------------------------------------------------

export type StepType = "rule_match" | "enrich_correlation" | "enrich_summary" | "model_review" | "route_queue";

export interface Step {
  id: string;
  type: StepType;
  after: string[];
  // per type (server schema refuses fields a type does not have)
  rule_id?: string;
  revision?: number;
  source_ids?: string[];
  subjects?: "matched" | "scope";
  task?: string;
  prompt_template?: string;
  prompt_version?: string;
  route?: string;
  queue?: "alert_review";
  assignee?: string | null;
}

export interface WorkflowDefinition {
  name: string;
  description: string;
  scope_id: string;
  steps: Step[];
}

export interface WorkflowRevision {
  workflow_id: string;
  revision: number;
  content_hash: string;
  definition: WorkflowDefinition;
  state: "draft" | "proposed" | "approved" | "superseded";
  author: string;
  created_at: string;
  proposed_at: string | null;
  approvals: { approval_id: number; revision: number; revision_hash: string; approver: string; approved_at: string;
               revoked_at: string | null; revoked_reason: string | null }[];
}

const rev = (id: string, n: number) => `/rules/${enc(id)}/revisions/${n}`;

export const rules = {
  list: (signal?: AbortSignal) => get<Revision[]>("/rules", signal),
  catalog: (signal?: AbortSignal) => get<Catalog>("/rules/catalog", signal),
  revisions: (id: string, signal?: AbortSignal) => get<Revision[]>(`/rules/${enc(id)}`, signal),
  validate: (definition: unknown, scopeId?: string) =>
    request<ValidationView>("POST", "/rules/validate", { body: { definition, ...(scopeId ? { scope_id: scopeId } : {}) } }),
  create: (definition: RuleDefinition) => request<Revision>("POST", "/rules", { body: definition }),
  edit: (id: string, definition: RuleDefinition) =>
    request<Revision>("POST", `/rules/${enc(id)}/revisions`, { body: definition }),
  propose: (id: string, n: number) => request<Revision>("POST", `${rev(id, n)}/propose`),
  suggest: (text: string) => request<ProposalView>("POST", "/rules/proposals", { body: { request: text } }),
  replay: (id: string, n: number, jobIds: string[], minForecastDays: number) =>
    request<ReplayView>("POST", `${rev(id, n)}/replay`, { body: { job_ids: jobIds, min_forecast_days: minForecastDays } }),
  replays: (id: string, n: number, signal?: AbortSignal) => get<ReplaySummary[]>(`${rev(id, n)}/replays`, signal),
  metrics: (id: string, n: number, replayId: string, signal?: AbortSignal) =>
    get<RevisionMetrics>(`${rev(id, n)}/replays/${enc(replayId)}/metrics`, signal),

  workflows: (signal?: AbortSignal) => get<WorkflowRevision[]>("/rules/workflows", signal),
  workflow: (id: string, signal?: AbortSignal) => get<WorkflowRevision[]>(`/rules/workflows/${enc(id)}`, signal),
  validateWorkflow: (definition: unknown) =>
    request<ValidationView>("POST", "/rules/workflows/validate", { body: { definition } }),
  createWorkflow: (definition: WorkflowDefinition) =>
    request<WorkflowRevision>("POST", "/rules/workflows", { body: { definition } }),
  editWorkflow: (id: string, definition: WorkflowDefinition) =>
    request<WorkflowRevision>("POST", `/rules/workflows/${enc(id)}/revisions`, { body: { definition } }),
  proposeWorkflow: (id: string, n: number) =>
    request<WorkflowRevision>("POST", `/rules/workflows/${enc(id)}/revisions/${n}/propose`),

  // Approver actions (15B/15C). The server binds each approval to the reviewed hash and refuses the author.
  approveShadow: (id: string, n: number, revisionHash: string) =>
    request<Revision>("POST", `${rev(id, n)}/approve`, { body: { level: "shadow", revision_hash: revisionHash } }),
  approveWorkflow: (id: string, n: number, revisionHash: string) =>
    request<WorkflowRevision>("POST", `/rules/workflows/${enc(id)}/revisions/${n}/approve`, { body: { revision_hash: revisionHash } }),
};
