import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const srcAbsent = mod("src-a", { status: "absent", reason: "implementation not installed", ui_routes: ["/setup/sources/src-a"], analyses: ["src-a retrieval"], provides: ["source.src-a"] });

describe("empty state", () => {
  it.each(["/", "/investigations", "/findings", "/cases"])("%s shows real setup actions and no counters", async (path) => {
    stubApi({ "/modules": { body: modulesResponse([core, srcAbsent]) }, "/investigations": { body: [] }, "/cases": { body: [] },
              "/sources/status": { body: [] }, "/workspace": { body: { layout: ["my_investigations", "runs_attention", "findings_review", "source_status", "bookmarks"],
                                                                       theme: "system", active_views: {}, views: [], bookmarks: [] } } });
    renderAt(path);
    await screen.findByRole("navigation", { name: "Primary" });
    const main = screen.getByRole("main");
    expect((await within(main).findByRole("link", { name: "Configure a source" })).getAttribute("href")).toBe("/setup/sources");
    expect(within(main).getByRole("link", { name: "Enable modules" }).getAttribute("href")).toBe("/settings/modules");
    expect(within(main).getByText(/No source is available/)).toBeTruthy();
    expect(main.textContent).not.toMatch(/\d/);
    expect(main.querySelector("table, progress, [role=progressbar], svg, canvas")).toBeNull();
  });

  it("disables New Investigation with the reason and a setup link when no source is available", async () => {
    stubApi({ "/modules": { body: modulesResponse([core, srcAbsent]) } });
    renderAt("/");
    await screen.findByRole("navigation", { name: "Primary" });
    const banner = screen.getByRole("banner");
    const button = within(banner).getByRole("button", { name: /New Investigation/ });
    expect(button.getAttribute("aria-disabled")).toBe("true");
    expect(document.getElementById(button.getAttribute("aria-describedby")!)?.textContent).toMatch(/No source is available/);
    expect(within(banner).getByRole("link", { name: "Configure a source" })).toBeTruthy();
  });

  it("enables New Investigation when the server reports a source and the run capability", async () => {
    stubApi({ "/auth/me": { body: { user_id: "user-a", username: "user-a", roles: ["analyst"] } }, "/modules": { body: modulesResponse([core, mod("src-a", { provides: ["source.src-a"] })]) } });
    renderAt("/");
    await screen.findByRole("navigation", { name: "Primary" });
    const banner = screen.getByRole("banner");
    expect(within(banner).getByRole("link", { name: /New Investigation/ }).getAttribute("href")).toBe("/investigations/new");
  });
});

describe("backend states", () => {
  it("shows an explicit error with retry when the server is unreachable, then recovers", async () => {
    let calls = 0;
    stubApi({ "/modules": () => (++calls === 1 ? new TypeError("Failed to fetch") : { body: modulesResponse([core]) }) });
    renderAt("/");
    expect(await screen.findByRole("heading", { level: 1, name: "Cannot reach the ARGUS server" })).toBeTruthy();
    expect(screen.queryByRole("navigation")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Overview" })).toBeTruthy();
  });

  it("shows the server's error code when it rejects the request", async () => {
    stubApi({ "/modules": { status: 500, body: { code: "internal_error", message: "internal error" } } });
    renderAt("/");
    expect(await screen.findByRole("heading", { level: 1, name: "The server rejected the module request" })).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toContain("internal_error");
  });

  it("routes every URL to the setup page when the server answers setup_required", async () => {
    stubApi({ "/modules": { status: 503, body: { code: "setup_required", message: "setup required" } } });
    renderAt("/alerts");
    expect(await screen.findByRole("heading", { level: 1, name: "Setup required" })).toBeTruthy();
    expect(screen.getByText(/browser on the server host/)).toBeTruthy();
    expect(screen.queryByRole("navigation")).toBeNull();
  });
});

describe("refused pages (browser e2e finding)", () => {
  const analyst = { user_id: "user-a", username: "user-a", roles: ["analyst"] };
  const approver = { user_id: "user-c", username: "user-c", roles: ["approver"] };
  const forbidden = { status: 403, body: { code: "forbidden", message: "permission required" } };

  it("explains a permission refusal without offering a pointless retry", async () => {
    stubApi({ "/auth/me": { body: analyst }, "/modules": { body: modulesResponse([core]) }, "/admin/users": forbidden });
    renderAt("/setup/users");
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/Your account's roles do not allow this/);
    expect(alert.textContent).toContain("forbidden");
    expect(within(alert).queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("keeps the page heading on a refused case page", async () => {
    stubApi({ "/auth/me": { body: approver }, "/modules": { body: modulesResponse([core]) }, "/cases/case-1": forbidden });
    renderAt("/cases/case-1");
    expect(await screen.findByRole("heading", { level: 1, name: "Case" })).toBeTruthy();
    expect((await screen.findByRole("alert")).textContent).toMatch(/do not allow this/);
  });
});
