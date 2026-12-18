import { createContext, useContext } from "react";
import type { ModuleState, ModulesResponse } from "./api/client";

export const ModulesContext = createContext<ModulesResponse | null>(null);

export function useModules(): ModulesResponse {
  const ctx = useContext(ModulesContext);
  if (!ctx) throw new Error("useModules outside ModulesContext");
  return ctx;
}

export function findModule(data: ModulesResponse, id: string): ModuleState | undefined {
  return data.modules.find((m) => m.id === id);
}

export function isAvailable(data: ModulesResponse, id: string): boolean {
  return findModule(data, id)?.status === "available";
}

function routeCovers(route: string, path: string): boolean {
  return route === "/" || path === route || path.startsWith(`${route}/`);
}

/** The module whose declared ui_route is the longest prefix of `path`, as reported by the server. */
export function owningModule(data: ModulesResponse, path: string): ModuleState | undefined {
  let best: { m: ModuleState; len: number } | undefined;
  for (const m of data.modules)
    for (const r of m.ui_routes)
      if (routeCovers(r, path) && (!best || r.length > best.len)) best = { m, len: r.length };
  return best?.m;
}

export function sourceModules(data: ModulesResponse): ModuleState[] {
  return data.modules.filter((m) => m.provides.some((c) => c.startsWith("source.")));
}

export function availableCapabilities(data: ModulesResponse): Set<string> {
  return new Set(data.modules.filter((m) => m.status === "available").flatMap((m) => m.provides));
}

/** Why a new investigation cannot start, or null when the server reports what it needs. */
export function investigationBlocker(data: ModulesResponse): string | null {
  const caps = availableCapabilities(data);
  if (!caps.has("core.runs")) return "The server does not report the run capability.";
  if (![...caps].some((c) => c.startsWith("source."))) return "No source is available.";
  return null;
}

export const STATUS_LABEL: Record<ModuleState["status"], string> = {
  available: "Available",
  disabled: "Disabled",
  absent: "Not installed",
  incompatible: "Incompatible",
  dependency_missing: "Dependency missing",
};
