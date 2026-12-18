// Structural, API-shaped fixtures only (see AGENTS.md "Test fixtures").
import { render } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { vi } from "vitest";
import type { ModuleState, ModulesResponse } from "../api/client";
import { App } from "../App";

export function mod(id: string, over: Partial<ModuleState> = {}): ModuleState {
  return {
    id, version: "0.1.0", kind: "optional", status: "available", ui_visible: true, ui_routes: [], analyses: [],
    provides: [], requires: [], missing_capabilities: [], negotiated: {}, reason: null, ...over,
    ...(over.status && over.status !== "available" ? { ui_visible: false } : {}),
  };
}

export const core = mod("core", { kind: "mandatory", provides: ["core.jobs", "core.runs"], ui_routes: ["/", "/investigations", "/setup"] });

export function modulesResponse(modules: ModuleState[]): ModulesResponse {
  const hidden = modules.filter((m) => !m.ui_visible);
  return {
    modules,
    hidden_ui_routes: hidden.flatMap((m) => m.ui_routes),
    unavailable_analyses: hidden.flatMap((m) => m.analyses),
  };
}

type Reply = { status?: number; body: unknown } | Error;
type Replies = Record<string, Reply | ((init?: RequestInit) => Reply)>;

export const adminUser = { user_id: "user-1", username: "admin-1", roles: ["admin"] };

/**
 * Stub fetch with replies keyed by "METHOD /path" or "/path" (any method) under /api/v1. GET /auth/me answers
 * a signed-in admin unless overridden. Unlisted paths answer 404 with an error envelope.
 */
export function stubApi(replies: Replies) {
  const all: Replies = { "/auth/me": { body: adminUser }, ...replies };
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^\/api\/v1/, "");
    const entry = all[`${init?.method ?? "GET"} ${path}`] ?? all[path];
    const reply = typeof entry === "function" ? entry(init) : entry;
    if (reply instanceof Error) throw reply;
    if (!reply) return new Response(JSON.stringify({ code: "http_404", message: "Not Found" }), { status: 404 });
    if (reply.status === 204) return new Response(null, { status: 204 });
    return new Response(JSON.stringify(reply.body), { status: reply.status ?? 200 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

export function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <App />
    </MemoryRouter>,
  );
}
