import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { SourceView } from "../api/client";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

// 04D: a disconnected source stays listed with its last successful contact.
const srcMod = mod("src-k", { provides: ["source.src-k"], ui_routes: ["/setup/sources/src-k"], analyses: ["src-k retrieval"] });

function view(id: string, contact: SourceView["contact"]): SourceView {
  return {
    config: { id, kind: "src-k", name: `source-${id}`, read_only: true, secret_ref: null, scopes: [], options: {} },
    secret: null,
    connection: { state: "saved", code: null, message: null, checked_at: null },
    checks: [],
    contact,
  };
}

describe("source contact status", () => {
  it("keeps a disconnected source visible with its last success and failure code", async () => {
    stubApi({
      "/modules": { body: modulesResponse([core, srcMod]) },
      "/settings/sources": { body: [
        view("src-1", undefined),
        view("src-2", { last_success_at: "2026-01-01T10:00:00Z", last_success_via: "pipeline",
                        last_failure_at: "2026-01-02T10:00:00Z", last_failure_code: "transport_error",
                        last_failure_via: "pipeline" }),
        view("src-3", { last_success_at: "2026-01-03T10:00:00Z", last_success_via: "health_test",
                        last_failure_at: "2026-01-02T10:00:00Z", last_failure_code: "timeout", last_failure_via: "pipeline" }),
      ] },
    });
    renderAt("/setup/sources");
    const table = await screen.findByRole("table", { name: "Configured sources" });
    const [, r1, r2, r3] = within(table).getAllByRole("row");
    expect(within(r1!).getByText("No contact recorded")).toBeTruthy();
    expect(within(r2!).getByText("Disconnected: transport_error")).toBeTruthy();
    expect(within(r2!).getByText(/^Last success /)).toBeTruthy();
    expect(within(r3!).queryByText(/Disconnected/)).toBeNull();
    expect(within(r3!).getByText(/last failure .*\(timeout\)/)).toBeTruthy();
  });
});
