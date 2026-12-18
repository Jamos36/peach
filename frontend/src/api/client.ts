// Typed client for the ARGUS /api/v1 surface. Types mirror backend/src/argus/contracts (api.py, modules.py).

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

/** The server answered with an error envelope (or an unexpected status). */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
  ) {
    super(message);
  }
  get setupRequired(): boolean {
    return this.code === "setup_required";
  }
}

/** The server could not be reached or did not answer with JSON. */
export class UnreachableError extends Error {}

async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`/api/v1${path}`, { headers: { Accept: "application/json" }, signal });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new UnreachableError("The ARGUS server could not be reached.");
  }
  let body: unknown;
  try {
    body = await res.json();
  } catch {
    throw new UnreachableError(`The server answered ${res.status} without an ARGUS response.`);
  }
  if (!res.ok) {
    const env = body as Partial<ErrorEnvelope>;
    throw new ApiError(res.status, env.code ?? `http_${res.status}`, env.message ?? "request failed");
  }
  return body as T;
}

export const api = {
  modules: (signal?: AbortSignal) => get<ModulesResponse>("/modules", signal),
  capabilities: (signal?: AbortSignal) => get<CapabilitiesResponse>("/capabilities", signal),
  health: (signal?: AbortSignal) => get<Health>("/health", signal),
  version: (signal?: AbortSignal) => get<VersionInfo>("/version", signal),
};
