// 21B: account administration (Settings > Users) and the forced password change after an admin reset. The server
// enforces every rule (D-013, last admin, self-disable); the page shows its refusals. Structural fixtures only.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Account } from "../api/client";
import { core, modulesResponse, renderAt, stubApi } from "./fixtures";

const admin = { user_id: "user-1", username: "admin-1", roles: ["admin"], permissions: ["admin.settings", "admin.sources", "admin.users"] };
const ACCOUNT: Account = {
  user_id: "user-2", username: "user-a", roles: ["analyst"], created_at: "2026-01-01T00:00:00Z", disabled: false,
  disabled_at: null, must_change_password: false, active_sessions: 2,
};

function body(init?: RequestInit) {
  return JSON.parse(String(init?.body ?? "{}"));
}

describe("users page", () => {
  it("lists accounts and is reachable from the setup navigation for admins only", async () => {
    stubApi({ "/auth/me": { body: admin }, "/modules": { body: modulesResponse([core]) }, "/admin/users": { body: [ACCOUNT] } });
    renderAt("/setup/users");
    const table = await screen.findByRole("table", { name: /Accounts/ });
    expect(within(table).getByText("user-a")).toBeTruthy();
    expect(within(table).getByText("Active")).toBeTruthy();
    expect(screen.getByRole("navigation", { name: "Primary" }).textContent).toContain("Users");
  });

  it("hides the entry from analysts", async () => {
    stubApi({ "/auth/me": { body: { user_id: "user-2", username: "user-a", roles: ["analyst"] } },
              "/modules": { body: modulesResponse([core]) } });
    renderAt("/");
    const nav = await screen.findByRole("navigation", { name: "Primary" });
    expect(within(nav).queryByRole("link", { name: "Users" })).toBeNull();
  });

  it("explains a refused role combination and sends the chosen roles", async () => {
    const fn = stubApi({
      "/auth/me": { body: admin }, "/modules": { body: modulesResponse([core]) }, "/admin/users": { body: [ACCOUNT] },
      "PUT /admin/users/user-2/roles": { status: 422, body: { code: "role_conflict", message: "conflict" } },
    });
    renderAt("/setup/users");
    await userEvent.click(await screen.findByText("Manage user-a"));
    await userEvent.click(within(screen.getByRole("group", { name: "Roles for user-a" })).getByRole("checkbox", { name: "Approver" }));
    await userEvent.click(screen.getByRole("button", { name: "Save roles" }));
    expect((await screen.findByRole("alert")).textContent).toContain("an approver holds no other role");
    const call = fn.mock.calls.find(([u, i]) => String(u).endsWith("/admin/users/user-2/roles") && i?.method === "PUT");
    expect(body(call?.[1]).roles).toEqual(["analyst", "approver"]);
  });

  it("clears the new-account form after a creation so the next account starts without roles (browser e2e finding)", async () => {
    const fn = stubApi({
      "/auth/me": { body: admin }, "/modules": { body: modulesResponse([core]) }, "/admin/users": { body: [ACCOUNT] },
      "POST /admin/users": { status: 201, body: { ...ACCOUNT, user_id: "user-3", username: "user-b" } },
    });
    renderAt("/setup/users");
    const form = within((await screen.findByRole("heading", { name: "New account" })).closest("form")!);
    await userEvent.type(form.getByLabelText("Username"), "user-b");
    await userEvent.type(form.getByLabelText(/Initial password/), "testpass0001");
    await userEvent.click(form.getByLabelText("Analyst"));
    await userEvent.click(form.getByRole("button", { name: "Create account" }));
    expect(await form.findByText("Account created.")).toBeTruthy();
    expect(body(fn.mock.calls.find(([u, i]) => String(u).endsWith("/admin/users") && i?.method === "POST")?.[1]).roles).toEqual(["analyst"]);
    expect((form.getByLabelText("Username") as HTMLInputElement).value).toBe("");
    expect((form.getByLabelText("Analyst") as HTMLInputElement).checked).toBe(false);
  });

  it("disables an account and ends its sessions", async () => {
    const fn = stubApi({
      "/auth/me": { body: admin }, "/modules": { body: modulesResponse([core]) }, "/admin/users": { body: [ACCOUNT] },
      "POST /admin/users/user-2/disable": { body: { ...ACCOUNT, disabled: true, active_sessions: 0 } },
      "POST /admin/users/user-2/sessions/revoke": { body: { revoked: 2 } },
    });
    renderAt("/setup/users");
    await userEvent.click(await screen.findByText("Manage user-a"));
    await userEvent.click(screen.getByRole("button", { name: "End sessions of user-a" }));
    expect(await screen.findByText("Sessions ended.")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Disable user-a" }));
    expect(fn.mock.calls.some(([u, i]) => String(u).endsWith("/admin/users/user-2/disable") && i?.method === "POST")).toBe(true);
  });
});

describe("forced password change", () => {
  it("asks for a new password before anything else and continues once it is saved", async () => {
    let changed = false;
    const fn = stubApi({
      "/auth/me": { body: { ...admin, must_change_password: !changed } },
      "/modules": () => (changed ? { body: modulesResponse([core]) }
        : { status: 403, body: { code: "password_change_required", message: "change it" } }),
      "POST /auth/password": () => { changed = true; return { body: { ...admin, must_change_password: false } }; },
    });
    renderAt("/");
    await screen.findByRole("heading", { level: 1, name: "Choose a new password" });
    await userEvent.type(screen.getByLabelText("One-time password"), "testpass0002");
    await userEvent.type(screen.getByLabelText(/New password/), "testpass0003");
    await userEvent.click(screen.getByRole("button", { name: "Save password" }));
    await screen.findByRole("navigation", { name: "Primary" });
    const call = fn.mock.calls.find(([u]) => String(u).endsWith("/auth/password"));
    expect(body(call?.[1])).toEqual({ current_password: "testpass0002", new_password: "testpass0003" });
  });
});
