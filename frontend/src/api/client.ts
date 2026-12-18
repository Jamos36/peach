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

export interface SourceView {
  config: SourceConfig;
  secret: SecretState;
  connection: Connection;
  checks: Check[];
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

async function request<T>(method: string, path: string, opts: { body?: unknown; signal?: AbortSignal } = {}): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`/api/v1${path}`, {
      method,
      headers: { Accept: "application/json", ...(opts.body !== undefined ? { "Content-Type": "application/json" } : {}) },
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
      signal: opts.signal,
      credentials: "same-origin",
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
  setupAdmin: (username: string, password: string) =>
    request<User>("POST", "/setup/admin", { body: { username, password } }),

  sources: (signal?: AbortSignal) => get<SourceView[]>("/settings/sources", signal),
  saveSource: (cfg: SourceConfig) => request<SourceConfig>("PUT", `/sources/${enc(cfg.id)}`, { body: cfg }),
  testSource: (id: string) => request<SourceView>("POST", `/sources/${enc(id)}/test`),
  secrets: (signal?: AbortSignal) => get<SecretReferences>("/settings/secrets", signal),
  models: (signal?: AbortSignal) => get<ModelProviderView[]>("/settings/models", signal),
  saveModel: (cfg: ModelProvider) => request<ModelProviderView>("PUT", `/settings/models/${enc(cfg.id)}`, { body: cfg }),
  retention: (signal?: AbortSignal) => get<RetentionPolicy[]>("/settings/retention", signal),
  saveRetention: (objectType: string, days: number | null) =>
    request<RetentionPolicy>("PUT", `/settings/retention/${enc(objectType)}`, { body: { days } }),
  moduleSettings: (signal?: AbortSignal) => get<ModuleSettings>("/settings/modules", signal),
  diagnostics: (signal?: AbortSignal) => get<DeploymentDiagnostics>("/settings/diagnostics", signal),
};

/** Code and safe message of any failure, for display. Never includes response bodies or submitted values. */
export function describeError(err: unknown): { code: string; message: string; fields: string[] } {
  if (err instanceof ApiError) return { code: err.code, message: err.message, fields: err.fields };
  if (err instanceof UnreachableError) return { code: "unreachable", message: err.message, fields: [] };
  return { code: "client_error", message: "The request could not be completed.", fields: [] };
}
