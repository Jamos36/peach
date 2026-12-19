// 21B: role-aware navigation and controls, and the approver's pending-scope page. Hiding is a convenience; the
// server enforces every permission. Structural, API-shaped fixtures only (see AGENTS.md).
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Scope } from "../api/client";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const analyst = { user_id: "user-a", username: "user-a", roles: ["analyst"] };
const approver = { user_id: "user-c", username: "user-c", roles: ["approver"], permissions: [
  "aigov.exceptions.approve", "evidence.preserve.authorize", "production.approve", "rules.approve", "rules.pause",
  "rules.read", "rules.rollout", "scopes.approve"] };
const source = mod("file_export", { provides: ["source.file_export"] });
const placeholders = ["analytics", "discovery", "correlation", "commands", "graph", "assistant", "reports"].map((id) => mod(id));

const SCOPE: Scope = {
  scope_id: "scp-1", case_id: "case-1", subject_ids: ["subj-a", "subj-b"], source_ids: ["src-1"],
  interval: { start: "2026-01-01T00:00:00Z", end: "2026-02-01T00:00:00Z" }, purpose: "purpose-1", requested_by: "user-a",
  requested_at: "2026-01-02T00:00:00Z", valid_until: "2026-03-01T00:00:00Z", approved_by: null, approved_at: null, status: "pending",
};

const nav = async () => within(await screen.findByRole("navigation", { name: "Primary" }));

describe("role-aware navigation", () => {
  it("shows an analyst the investigation pages and hides approver, setup and placeholder entries", async () => {
    stubApi({ "/auth/me": { body: analyst }, "/modules": { body: modulesResponse([core, source, ...placeholders]) } });
    renderAt("/");
    const n = await nav();
    for (const name of ["Investigations", "Selections", "Findings", "Cases", "Modules"])
      expect(n.getByRole("link", { name })).toBeTruthy();
    for (const name of ["Pending scopes", "Preservation requests", "Sources", "Secret references", "Retention", "Diagnostics",
                        "Analytics", "Discovery", "Correlation", "Commands", "Relationships", "Assistant", "Reports"])
      expect(n.queryByRole("link", { name })).toBeNull();
  });

  it("shows an approver the decision queues and not the investigation pages", async () => {
    stubApi({ "/auth/me": { body: approver }, "/modules": { body: modulesResponse([core, source]) } });
    renderAt("/");
    const n = await nav();
    expect(n.getByRole("link", { name: "Pending scopes" })).toBeTruthy();
    expect(n.getByRole("link", { name: "Preservation requests" })).toBeTruthy();
    expect(n.queryByRole("link", { name: "Investigations" })).toBeNull();
    expect(screen.queryByRole("link", { name: /New Investigation/ })).toBeNull();
  });

  it("keeps a placeholder module route reachable and points to where the feature lives", async () => {
    stubApi({ "/auth/me": { body: analyst }, "/modules": { body: modulesResponse([core, source, ...placeholders]) } });
    renderAt("/commands");
    await screen.findByRole("heading", { level: 1, name: "Commands" });
    const main = screen.getByRole("main");
    expect(main.textContent).toContain("Commands tab of each investigation");
    expect(within(main).getByRole("link", { name: "Investigations" }).getAttribute("href")).toBe("/investigations");
  });
});

describe("pending scopes", () => {
  it("lists scopes awaiting approval with requester, subjects, sources, interval and reason, and approves one", async () => {
    const fn = stubApi({
      "/auth/me": { body: approver }, "/modules": { body: modulesResponse([core]) },
      "/scopes/pending": { body: [SCOPE] },
      "POST /cases/case-1/scopes/scp-1/approve": { body: { ...SCOPE, status: "approved", approved_by: "user-c" } },
    });
    renderAt("/scopes");
    const item = await screen.findByRole("article", { name: "Scope scp-1" });
    const w = within(item);
    expect(w.getByText("user-a")).toBeTruthy();
    expect(w.getByText("subj-a")).toBeTruthy();
    expect(w.getByText("subj-b")).toBeTruthy();
    expect(w.getByText("src-1")).toBeTruthy();
    expect(w.getByText("purpose-1")).toBeTruthy();
    expect(w.getByText(/2026-01-01 00:00 UTC up to 2026-02-01 00:00 UTC/)).toBeTruthy();
    await userEvent.click(w.getByRole("button", { name: "Approve scope scp-1" }));
    expect(await w.findByText(/Approved\./)).toBeTruthy();
    expect(fn.mock.calls.some(([u, i]) => String(u).endsWith("/cases/case-1/scopes/scp-1/approve") && i?.method === "POST")).toBe(true);
  });

  it("names the requester instead of showing the account id (browser e2e finding)", async () => {
    stubApi({
      "/auth/me": { body: approver }, "/modules": { body: modulesResponse([core]) }, "/scopes/pending": { body: [SCOPE] },
      "/users/names?id=user-a": { body: { names: { "user-a": "analyst-1" } } },
    });
    renderAt("/scopes");
    const item = await screen.findByRole("article", { name: "Scope scp-1" });
    expect(await within(item).findByText("analyst-1")).toBeTruthy();
  });

  it("explains a refused self-approval", async () => {
    stubApi({
      "/auth/me": { body: approver }, "/modules": { body: modulesResponse([core]) },
      "/scopes/pending": { body: [SCOPE] },
      "POST /cases/case-1/scopes/scp-1/approve": { status: 403, body: { code: "self_approval", message: "refused" } },
    });
    renderAt("/scopes");
    const item = await screen.findByRole("article", { name: "Scope scp-1" });
    await userEvent.click(within(item).getByRole("button", { name: "Approve scope scp-1" }));
    expect(await within(item).findByText(/You requested this scope; a different approver must approve it\./)).toBeTruthy();
  });

  it("states an empty queue", async () => {
    stubApi({ "/auth/me": { body: approver }, "/modules": { body: modulesResponse([core]) }, "/scopes/pending": { body: [] } });
    renderAt("/scopes");
    expect(await screen.findByText("No scopes awaiting your decision")).toBeTruthy();
  });
});

describe("role-aware dashboard (browser e2e finding)", () => {
  const admin = { user_id: "user-1", username: "admin-1", roles: ["admin"], permissions: [
    "admin.settings", "admin.sources", "admin.users", "cases.assign_owner", "rules.pause", "sources.read"] };
  const alerts = mod("alerts", { provides: ["alerts.manual"] });
  const called = (fn: ReturnType<typeof stubApi>, path: string) =>
    fn.mock.calls.some(([u]) => String(u).replace(/\?.*$/, "").endsWith(path));

  it("shows an admin only the widgets its permissions can load and never requests case data", async () => {
    const fn = stubApi({ "/auth/me": { body: admin }, "/modules": { body: modulesResponse([core, source, alerts]) },
                         "/sources/status": { body: [] } });
    renderAt("/");
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    expect(await screen.findByRole("heading", { name: "Source status" })).toBeTruthy();
    for (const name of ["My open investigations", "Runs needing attention", "Alert queue", "Findings awaiting a decision"])
      expect(screen.queryByRole("heading", { name })).toBeNull();
    for (const path of ["/investigations", "/alerts", "/cases"]) expect(called(fn, path)).toBe(false);
  });

  it("shows an approver no investigation, alert, finding or source widget", async () => {
    const fn = stubApi({ "/auth/me": { body: approver }, "/modules": { body: modulesResponse([core, source, alerts]) } });
    renderAt("/");
    await screen.findByRole("heading", { level: 1, name: "Overview" });
    expect(await screen.findByRole("heading", { name: "Bookmarks" })).toBeTruthy();
    for (const name of ["My open investigations", "Alert queue", "Findings awaiting a decision", "Source status"])
      expect(screen.queryByRole("heading", { name })).toBeNull();
    for (const path of ["/investigations", "/alerts", "/cases", "/sources/status"]) expect(called(fn, path)).toBe(false);
  });
});
