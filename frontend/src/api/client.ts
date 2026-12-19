// Typed client for the ARGUS /api/v1 surface. Types mirror backend/src/argus/contracts (api.py, modules.py),
// backend/src/argus/api/access.py and backend/src/argus/api/settings_routes.py.

export type ModuleStatus = "available" | "disabled" | "absent" | "incompatible" | "dependency_missing";

export interface ModuleState {
  id: string;
  version: string;
  kind: "mandatory" | "optional";
  status: ModuleStatus;
  ui_visible: boolean;
  ui_routes: string[];
  analyses: string[];
  provides: string[];
  requires: string[];
  missing_capabilities: string[];
  negotiated: Record<string, number>;
  reason: string | null;
}

export interface ModulesResponse {
  modules: ModuleState[];
  hidden_ui_routes: string[];
  unavailable_analyses: string[];
}

export interface CapabilitiesResponse {
  available: string[];
  unavailable: Record<string, string[]>; // capability -> modules that would provide it
}

export interface Health {
  status: "ok";
}

export interface VersionInfo {
  api_version: "v1";
  app_version: string;
  contracts: Record<string, number>;
}

export interface ErrorEnvelope {
  code: string;
  message: string;
  detail?: Record<string, unknown> | null;
}

export interface User {
  user_id: string;
  username: string;
  roles: string[];
  /** Permissions of the roles (21B). Older servers omit it: the interface then derives them from the roles. */
  permissions?: string[];
  /** Set by an admin password reset (21B): only a password change is accepted until the user chooses one. */
  must_change_password?: boolean;
}

export type Role = "admin" | "analyst" | "alert_reviewer" | "approver";

/** An account for administration (21B, backend/src/argus/api/access.py AccountView). Never a secret. */
export interface Account {
  user_id: string;
  username: string;
  roles: Role[];
  created_at: string;
  disabled: boolean;
  disabled_at: string | null;
  must_change_password: boolean;
  active_sessions: number;
}

export type OptionValue = string | number | boolean;

export interface SourceConfig {
  id: string;
  kind: string;
  name: string;
  read_only: true;
  secret_ref: string | null;
  scopes: string[];
  options: Record<string, OptionValue>;
}

export type CheckCode =
  | "not_allowlisted"
  | "plain_http_not_allowed"
  | "credentials_in_url"
  | "invalid_url"
  | "missing_trust_configuration"
  | "secret_missing";

export interface Check {
  code: CheckCode;
  message: string;
}

export interface Connection {
  state: "saved" | "connected" | "failed" | "unavailable";
  code: string | null;
  message: string | null;
  checked_at: string | null;
}

export type SecretState = "present" | "missing" | null;

/** Last recorded contact with a source (04D): connection tests and pipeline runs. A failure never clears the
 *  last success, so a disconnected source keeps the date it last answered. */
export interface SourceContact {
  last_success_at: string | null;
  last_success_via: "health_test" | "pipeline" | null;
  last_failure_at: string | null;
  last_failure_code: string | null;
  last_failure_via: "health_test" | "pipeline" | null;
}

export interface SourceView {
  config: SourceConfig;
  secret: SecretState;
  connection: Connection;
  checks: Check[];
  contact?: SourceContact;
}

/** GET /sources/status (analysts): every configured source, including disconnected and unavailable ones. */
export interface SourceStatus {
  id: string;
  kind: string;
  name: string;
  state: "connected" | "disconnected" | "unavailable" | "not_contacted";
  module_status: string;
  last_success_at: string | null;
  last_failure_at: string | null;
  last_failure_code: string | null;
  affected_analyses: string[];
  investigations: { job_id: string; case_id: string; state: string }[];
}

export interface SecretReferences {
  directory: "present" | "missing";
  references: { name: string; present: boolean; used_by: string[] }[];
}

export interface ModelProvider {
  id: string;
  kind: "openai_compatible" | "rest";
  base_url: string;
  secret_ref: string | null;
  assignments: Record<string, string>;
  allowed_data_classes: string[];
}

export interface ModelProviderView {
  config: ModelProvider;
  secret: SecretState;
  checks: Check[];
}

export interface RetentionPolicy {
  object_type: string;
  days: number | null;
}

export interface ModuleSettings {
  enabled: string[];
  change_requires_restart: boolean;
}

export interface DeploymentDiagnostics {
  app_version: string;
  contracts: Record<string, number>;
  schema_version: number;
  schema_expected: number;
  mounts: { name: string; path: string; exists: boolean; readable: boolean; writable: boolean }[];
  egress_allowlist_entries: number;
  egress_http_allowlist_entries: number;
  ca_bundle: "not_configured" | "present" | "missing";
  module_status: Record<string, number>;
  enabled_modules: string[];
}

// Cases, scopes and single-source investigations (backend/src/argus/api/{access,scopes,runs,investigations}.py).

export interface CaseView {
  case_id: string;
  title: string;
  owner_id: string;
  created_at: string;
  /** 17A: "open" or a closed_* outcome (see api/cases.ts). */
  outcome?: string;
  outcome_at?: string | null;
}

/** UTC half-open interval [start, end). */
export interface Interval {
  start: string;
  end: string;
}

export interface Scope {
  scope_id: string;
  case_id: string;
  subject_ids: string[];
  source_ids: string[];
  interval: Interval;
  purpose: string;
  requested_by: string;
  requested_at: string;
  valid_until: string;
  approved_by: string | null;
  approved_at: string | null;
  status: "pending" | "approved" | "expired";
}

export interface ScopeRequest {
  subject_ids: string[];
  source_ids: string[];
  interval: Interval;
  purpose: string;
  valid_until: string;
}

export interface SourceOption {
  id: string;
  kind: string;
  name: string;
  module_available: boolean;
}

/** All optional; null or absent means not set (no implied limit). */
export interface Budgets {
  max_queries_per_source?: number | null;
  max_transfer_bytes_per_source?: number | null;
  max_rows?: number | null;
  max_tokens?: number | null;
  max_elapsed_seconds?: number | null;
  max_model_requests?: number | null;
}

export interface SingleSourceDraft {
  case_id: string;
  scope_id: string;
  subject_id: string;
  source_id: string;
  reason: string;
  interval: Interval;
  budgets: Budgets;
  test: boolean;
  /** 21B: an explicit depth runs under the aggregate-first planner; absent keeps the single-source run. */
  analysis_mode?: AnalysisMode;
}

export type AnalysisMode = "survey" | "deep" | "exhaustive" | "custom";

export interface Notice {
  code: string;
  message: string;
}

/** Measured figures; null is unknown, never zero. */
export interface EstimateView {
  source_id: string;
  interval: Interval;
  windows: number;
  rows: number | null;
  transfer_bytes: number | null;
  queries: number | null;
  basis: string[];
  unknown: string[];
  truncated: boolean;
  warnings: Notice[];
  test: boolean;
}

export type JobState = "draft" | "estimated" | "queued" | "running" | "complete" | "partial" | "paused" | "failed" | "cancelled";

export interface RunPlan {
  run_id: string;
  purpose: string;
  actor: string;
  scope_ref: string;
  subject_ids: string[];
  interval: Interval;
  source_ids: string[];
  modules: string[];
  analysis_mode: string;
  budgets: Budgets;
  test: boolean;
  config_hash: string;
}

export interface Investigation {
  job_id: string;
  run_id: string;
  plan_hash: string;
  state: JobState;
  attempt: number;
  created_at: string;
  updated_at: string;
  reason: string | null;
  case_id: string;
  plan: RunPlan;
  kind: string;
  error_code: string | null;
  cancel_requested: boolean;
  windows_committed: number;
  windows_total: number | null;
}

export interface Progress {
  job_id: string;
  state: JobState;
  test: boolean;
  windows_committed: number;
  windows_total: number | null;
  usage: Record<string, number>;
  error_code: string | null;
  cancel_requested: boolean;
  reason: string | null;
}

/** Run control (05C). pause_requested while running: the worker has not acknowledged yet. */
export interface RunControl {
  job_id: string;
  state: JobState;
  pause_requested: boolean;
  cancel_requested: boolean;
  error_code: string | null;
  reason: string | null;
  windows_committed: number;
  windows_total: number | null;
  can_pause: boolean;
  can_resume: boolean;
}

export type SubjectState = "waiting" | "in_progress" | "finished" | "stopped";

export interface SubjectProgress {
  subject_ref: string;
  state: SubjectState;
  windows_committed: number;
  /** The run's measured window total; null while not measured. */
  windows_total: number | null;
  windows_examined: number;
  windows_incomplete: number;
  /** Gaps after the run stopped; null while unknown or still running. */
  windows_not_committed: number | null;
  events: number;
}

export interface SubjectsView {
  job_id: string;
  state: JobState;
  expired: boolean;
  windows_committed: number;
  windows_total: number | null;
  windows_without_subject_detail: number;
  subjects: SubjectProgress[];
}

export interface SubjectWindow {
  source_id: string;
  start: string;
  end: string;
  /** A coverage state, or "not_committed" (pending while the run is active, a gap afterwards). */
  state: string;
  events: number | null;
  reason: string | null;
}

export interface SubjectDays {
  job_id: string;
  subject_ref: string;
  state: JobState;
  windows: SubjectWindow[];
}

export interface SourceSpend {
  source_id: string;
  queries: number | null;
  transfer_bytes: number | null;
}

export interface BudgetRevision {
  revision: number;
  budgets: Budgets;
  actor: string;
  reason: string;
  created_at: string;
}

export interface BudgetsView {
  job_id: string;
  state: JobState;
  original: Budgets;
  current: Budgets;
  revision: number;
  plan_hash: string;
  rows_spent: number | null;
  tokens_spent?: number; // 07C inference ledger
  model_requests_spent?: number;
  sources: SourceSpend[];
  revisions: BudgetRevision[];
  can_revise: boolean;
  applies: "next_start";
}

export interface BudgetRevisionRequest {
  budgets: Pick<Budgets, "max_queries_per_source" | "max_transfer_bytes_per_source" | "max_rows" | "max_tokens" | "max_model_requests">;
  reason: string;
  expected_revision: number;
}

export interface WindowCoverage {
  source_id: string;
  start: string;
  end: string;
  state: "examined" | "incomplete" | "not_committed";
  committed_at: string | null;
  events: number | null; // examined windows only; never a zero for an incomplete or failed window
  events_observed?: number | null; // accepted rows of an incomplete window (a lower bound)
  reason?: string | null; // e.g. "before_retention"
  invalid_rows: number | null;
  source_rejected: number | null;
  subjects_incomplete: number | null;
  truncated: boolean | null;
}

export interface CoverageView {
  job_id: string;
  state: "available" | "expired";
  windows: WindowCoverage[];
  sources?: SourceStatus[]; // current status of the plan's sources (04D)
}

/** Where a record lives. `url` comes from the source's link template; the server never fetches it. */
export interface SourceLink {
  source_id: string;
  source_event_id: string | null;
  raw_locator: string | null;
  url: string | null;
}

export interface EventRow {
  timestamp: string;
  original_offset_minutes: number | null;
  precision: string;
  subject_ref: string | null;
  action: string | null;
  resource: string | null;
  outcome: string | null;
  device_ref: string | null;
  process_name: string | null;
  mapping_version: string;
  link: SourceLink;
}

export interface EventPage {
  job_id: string;
  state: "available" | "expired";
  reason: string | null;
  source_id: string;
  interval: Interval;
  events: EventRow[];
  next_cursor: string | null;
  truncated: boolean;
  returned: number;
  matched_total: number | null;
  withheld: number;
  warnings: Notice[];
}

// Subject selections (backend/src/argus/api/selections.py, argus/cases/selection.py).

export type SelectionMethod = "pasted" | "csv" | "random_sample" | "template" | "existing_case" | "external_alert";

export type ExclusionReason =
  | "invalid_id" | "malformed_row" | "not_in_scope" | "unresolved_identity" | "unknown_tenure"
  | "outside_tenure" | "ineligible" | "invalid_roster_row";

export interface Exclusion {
  reason: ExclusionReason;
  /** Exact count; `subject_ids` and `rows` list at most a bounded number of them. */
  count: number;
  subject_ids: string[];
  rows: number[];
}

export interface Selection {
  selection_id: string;
  case_id: string;
  method: SelectionMethod;
  origin: "analyst" | "external";
  status: "draft" | "scope_requested" | "launched";
  raw_count: number;
  unique_count: number;
  duplicates_removed: number;
  exclusions: Exclusion[];
  subject_ids: string[];
  seed: number | null;
  as_of: string | null;
  filters: Record<string, string[]> | null;
  sample_size: number | null;
  eligible_count: number | null;
  shortage: number | null;
  roster: { id: string; version: string; authority: string; rows: number } | null;
  csv_column: string | null;
  restrict_scope_id: string | null;
  template_id: string | null;
  template_method: string | null;
  source_case_id: string | null;
  source_scope_ids: string[] | null;
  external: { integration_id: string; alert_id: string; time_hint: Interval | null } | null;
  scope_id: string | null;
  job_id: string | null;
  created_by: string | null;
  created_at: string;
}

export interface SelectionRequest {
  method: Exclude<SelectionMethod, "external_alert">;
  text?: string;
  csv_column?: string;
  scope_id?: string;
  roster_id?: string;
  as_of?: string;
  filters?: Record<string, string[]>;
  sample_size?: number;
  seed?: number;
  template_id?: string;
  source_case_id?: string;
  source_scope_id?: string;
}

export interface RosterInfo {
  id: string;
  version: string;
  authority: string;
  attributes: string[];
}

export interface SelectionTemplate {
  template_id: string;
  name: string;
  method: "random_sample" | "pasted";
  params: { roster_id: string; sample_size: number; filters: Record<string, string[]> } | { subject_ids: string[] };
  case_id: string | null;
  created_by: string;
  created_at: string;
}

export interface SelectionLaunch {
  scope_id?: string;
  source_ids: string[];
  interval: Interval;
  reason: string;
  budgets: Budgets;
  analysis_mode?: AnalysisMode;
  test: boolean;
}

/** 21B: read-only estimate of a selection's launch, per source (unknown stays null and is never summed). */
export interface SelectionEstimateRequest {
  scope_id?: string;
  source_ids: string[];
  interval: Interval;
  budgets: Budgets;
}

export interface SourceEstimate {
  source_id: string;
  windows: number;
  rows: number | null;
  transfer_bytes: number | null;
  queries: number | null;
  basis: string[];
  unknown: string[];
  truncated: boolean;
  warnings: Notice[];
}

export interface SelectionEstimate {
  selection_id: string;
  interval: Interval;
  windows: number;
  sources: SourceEstimate[];
}

/** The server answered with an error envelope (or an unexpected status). Holds code, message and field paths only. */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    /** Locations of invalid fields from validation errors, e.g. "body.options". Never submitted values. */
    readonly fields: string[] = [],
  ) {
    super(message);
  }
  get setupRequired(): boolean {
    return this.code === "setup_required";
  }
  get unauthenticated(): boolean {
    return this.code === "unauthenticated";
  }
}

/** The server could not be reached or did not answer with JSON. */
export class UnreachableError extends Error {}

let onUnauthenticated: (() => void) | null = null;

/** Called whenever the server reports that the session is missing or expired. */
export function setUnauthenticatedHandler(fn: (() => void) | null) {
  onUnauthenticated = fn;
}

function fieldPaths(detail: unknown): string[] {
  const errors = (detail as { errors?: { loc?: unknown[] }[] } | null | undefined)?.errors;
  return Array.isArray(errors) ? errors.map((e) => (e.loc ?? []).join(".")).filter(Boolean) : [];
}

interface RequestOpts {
  body?: unknown;
  signal?: AbortSignal;
  headers?: Record<string, string>;
}

export async function request<T>(method: string, path: string, opts: RequestOpts = {}): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`/api/v1${path}`, {
      method,
      headers: {
        Accept: "application/json",
        ...(opts.body !== undefined ? { "Content-Type": "application/json" } : {}),
        ...opts.headers,
      },
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
      signal: opts.signal,
      credentials: "same-origin",
      cache: "no-store", // 02C: record content never lands in the browser's HTTP cache
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new UnreachableError("The ARGUS server could not be reached.");
  }
  if (res.status === 204) return undefined as T;
  let body: unknown;
  try {
    body = await res.json();
  } catch {
    // Never show a non-envelope body: it may be a proxy page or echo request content.
    throw new UnreachableError(`The server answered ${res.status} without an ARGUS response.`);
  }
  if (!res.ok) {
    const env = (body ?? {}) as Partial<ErrorEnvelope>;
    const err = new ApiError(res.status, env.code ?? `http_${res.status}`, env.message ?? "request failed", fieldPaths(env.detail));
    if (err.unauthenticated) onUnauthenticated?.();
    throw err;
  }
  return body as T;
}

const get = <T>(path: string, signal?: AbortSignal) => request<T>("GET", path, { signal });
const enc = encodeURIComponent;

export const api = {
  modules: (signal?: AbortSignal) => get<ModulesResponse>("/modules", signal),
  capabilities: (signal?: AbortSignal) => get<CapabilitiesResponse>("/capabilities", signal),
  health: (signal?: AbortSignal) => get<Health>("/health", signal),
  version: (signal?: AbortSignal) => get<VersionInfo>("/version", signal),

  me: (signal?: AbortSignal) => get<User>("/auth/me", signal),
  // The response also carries a bearer token; the browser relies on the httpOnly cookie and drops it.
  login: async (username: string, password: string) =>
    (await request<{ user: User }>("POST", "/auth/login", { body: { username, password } })).user,
  logout: () => request<void>("POST", "/auth/logout"),
  changePassword: (currentPassword: string, newPassword: string) =>
    request<User>("POST", "/auth/password", { body: { current_password: currentPassword, new_password: newPassword } }),

  // Account administration (21B, admin.users)
  users: (signal?: AbortSignal) => get<Account[]>("/admin/users", signal),
  /** Usernames for account ids (rule authors and approvers, scope requesters). Names only. */
  userNames: (ids: string[], signal?: AbortSignal) =>
    get<{ names: Record<string, string> }>(`/users/names?${ids.map((i) => `id=${encodeURIComponent(i)}`).join("&")}`, signal),
  createUser: (username: string, password: string, roles: Role[]) =>
    request<User>("POST", "/admin/users", { body: { username, password, roles } }),
  setUserRoles: (userId: string, roles: Role[]) =>
    request<Account>("PUT", `/admin/users/${enc(userId)}/roles`, { body: { roles } }),
  resetPassword: (userId: string, password: string) =>
    request<Account>("POST", `/admin/users/${enc(userId)}/password`, { body: { password } }),
  disableUser: (userId: string) => request<Account>("POST", `/admin/users/${enc(userId)}/disable`),
  enableUser: (userId: string) => request<Account>("POST", `/admin/users/${enc(userId)}/enable`),
  revokeSessions: (userId: string) =>
    request<{ revoked: number }>("POST", `/admin/users/${enc(userId)}/sessions/revoke`),
  setupAdmin: (username: string, password: string, setupToken: string) =>
    request<User>("POST", "/setup/admin", { body: { username, password, setup_token: setupToken } }),

  sources: (signal?: AbortSignal) => get<SourceView[]>("/settings/sources", signal),
  saveSource: (cfg: SourceConfig) => request<SourceConfig>("PUT", `/sources/${enc(cfg.id)}`, { body: cfg }),
  testSource: (id: string) => request<SourceView>("POST", `/sources/${enc(id)}/test`),
  sourceStatus: (signal?: AbortSignal) => get<SourceStatus[]>("/sources/status", signal),
  secrets: (signal?: AbortSignal) => get<SecretReferences>("/settings/secrets", signal),
  models: (signal?: AbortSignal) => get<ModelProviderView[]>("/settings/models", signal),
  saveModel: (cfg: ModelProvider) => request<ModelProviderView>("PUT", `/settings/models/${enc(cfg.id)}`, { body: cfg }),
  retention: (signal?: AbortSignal) => get<RetentionPolicy[]>("/settings/retention", signal),
  saveRetention: (objectType: string, days: number | null) =>
    request<RetentionPolicy>("PUT", `/settings/retention/${enc(objectType)}`, { body: { days } }),
  moduleSettings: (signal?: AbortSignal) => get<ModuleSettings>("/settings/modules", signal),
  diagnostics: (signal?: AbortSignal) => get<DeploymentDiagnostics>("/settings/diagnostics", signal),

  cases: (signal?: AbortSignal) => get<CaseView[]>("/cases", signal),
  createCase: (title: string) => request<CaseView>("POST", "/cases", { body: { title } }),
  caseScopes: (caseId: string, signal?: AbortSignal) => get<Scope[]>(`/cases/${enc(caseId)}/scopes`, signal),
  /** Approvers (scopes.approve): pending scopes this user did not request (21B). */
  pendingScopes: (signal?: AbortSignal) => get<Scope[]>("/scopes/pending", signal),
  approveScope: (caseId: string, scopeId: string) =>
    request<Scope>("POST", `/cases/${enc(caseId)}/scopes/${enc(scopeId)}/approve`),
  requestScope: (caseId: string, body: ScopeRequest) =>
    request<Scope>("POST", `/cases/${enc(caseId)}/scopes`, { body }),
  investigationSources: (signal?: AbortSignal) => get<SourceOption[]>("/investigations/sources", signal),
  estimate: (draft: SingleSourceDraft) => request<EstimateView>("POST", "/investigations/estimate", { body: draft }),
  /** Repeating `key` with the same draft returns the same run. */
  launch: (draft: SingleSourceDraft, key: string) =>
    request<Investigation>("POST", "/investigations/launch", { body: draft, headers: { "Idempotency-Key": key } }),
  investigations: (signal?: AbortSignal) => get<Investigation[]>("/investigations", signal),
  investigation: (id: string, signal?: AbortSignal) => get<Investigation>(`/investigations/${enc(id)}`, signal),
  progress: (id: string, signal?: AbortSignal) => get<Progress>(`/investigations/${enc(id)}/progress`, signal),
  coverage: (id: string, signal?: AbortSignal) => get<CoverageView>(`/investigations/${enc(id)}/coverage`, signal),
  events: (id: string, q: { window?: string; cursor?: string; limit?: number }, signal?: AbortSignal) => {
    const params = new URLSearchParams();
    if (q.window) params.set("window", q.window);
    if (q.cursor) params.set("cursor", q.cursor);
    if (q.limit) params.set("limit", String(q.limit));
    const qs = params.toString();
    return get<EventPage>(`/investigations/${enc(id)}/events${qs ? `?${qs}` : ""}`, signal);
  },
  selections: (signal?: AbortSignal) => get<Selection[]>("/selections", signal),
  selection: (id: string, signal?: AbortSignal) => get<Selection>(`/selections/${enc(id)}`, signal),
  createSelection: (caseId: string, body: SelectionRequest) =>
    request<Selection>("POST", `/cases/${enc(caseId)}/selections`, { body }),
  rosters: (signal?: AbortSignal) => get<RosterInfo[]>("/selection-rosters", signal),
  selectionTemplates: (signal?: AbortSignal) => get<SelectionTemplate[]>("/selection-templates", signal),
  requestSelectionScope: (id: string, body: Omit<ScopeRequest, "subject_ids">) =>
    request<Scope>("POST", `/selections/${enc(id)}/scope`, { body }),
  /** One run per selection; repeating `key` returns it. */
  estimateSelection: (id: string, body: SelectionEstimateRequest) =>
    request<SelectionEstimate>("POST", `/selections/${enc(id)}/estimate`, { body }),
  launchSelection: (id: string, body: SelectionLaunch, key: string) =>
    request<Investigation>("POST", `/selections/${enc(id)}/launch`, { body, headers: { "Idempotency-Key": key } }),
  cancel: (id: string) => request<Investigation>("POST", `/investigations/${enc(id)}/cancel`),
  resume: (id: string) => request<RunControl>("POST", `/investigations/${enc(id)}/resume`),
  pause: (id: string) => request<RunControl>("POST", `/investigations/${enc(id)}/pause`),
  control: (id: string, signal?: AbortSignal) => get<RunControl>(`/investigations/${enc(id)}/control`, signal),
  subjects: (id: string, signal?: AbortSignal) => get<SubjectsView>(`/investigations/${enc(id)}/subjects`, signal),
  subjectDays: (id: string, subject: string, signal?: AbortSignal) =>
    get<SubjectDays>(`/investigations/${enc(id)}/subjects/days?subject_ref=${enc(subject)}`, signal),
  budgets: (id: string, signal?: AbortSignal) => get<BudgetsView>(`/investigations/${enc(id)}/budgets`, signal),
  reviseBudgets: (id: string, body: BudgetRevisionRequest) =>
    request<BudgetsView>("PATCH", `/investigations/${enc(id)}/budgets`, { body }),
};

/** Code and safe message of any failure, for display. Never includes response bodies or submitted values. */
export function describeError(err: unknown): { code: string; message: string; fields: string[] } {
  if (err instanceof ApiError) return { code: err.code, message: err.message, fields: err.fields };
  if (err instanceof UnreachableError) return { code: "unreachable", message: err.message, fields: [] };
  return { code: "client_error", message: "The request could not be completed.", fields: [] };
}
