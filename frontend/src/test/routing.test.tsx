import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const alertsAbsent = mod("alerts", { status: "absent", reason: "implementation not installed", ui_routes: ["/alerts"], analyses: ["manual alerts"], provides: ["alerts.manual"] });
const discoveryMissing = mod("discovery", { status: "dependency_missing", reason: "required capability unavailable", ui_routes: ["/discovery"], analyses: ["ranked review periods"], missing_capabilities: ["analytics.baseline"] });
const srcDisabled = mod("src-1", { status: "disabled", reason: "not enabled in settings", ui_routes: ["/setup/sources/src-1"], analyses: ["src-1 retrieval"], provides: ["source.src-1"] });

const analyst = { user_id: "user-a", username: "user-a", roles: ["analyst"] };

/** Signed in as an analyst: navigation is role-aware (21B), and these checks are about modules. */
function setup(...extra: ReturnType<typeof mod>[]) {
  stubApi({ "/auth/me": { body: analyst }, "/modules": { body: modulesResponse([core, ...extra]) } });
}

describe("module-aware routes", () => {
  it("shows the unavailable page, not the content, for an unavailable module URL", async () => {
    setup(alertsAbsent);
    renderAt("/alerts");
    expect(await screen.findByRole("heading", { level: 1, name: "Module unavailable" })).toBeTruthy();
    const main = screen.getByRole("main");
    expect(within(main).getByText("alerts")).toBeTruthy();
    expect(within(main).getByText("Not installed")).toBeTruthy();
    expect(within(main).getByText("implementation not installed")).toBeTruthy();
    expect(within(main).getByText("manual alerts")).toBeTruthy();
    expect(within(main).queryByText(/No alerts reported/)).toBeNull();
  });

  it("omits unavailable modules from navigation and keeps core routes", async () => {
    setup(alertsAbsent, discoveryMissing);
    renderAt("/");
    const nav = await screen.findByRole("navigation", { name: "Primary" });
    expect(within(nav).queryByRole("link", { name: "Alerts" })).toBeNull();
    expect(within(nav).queryByRole("link", { name: "Discovery" })).toBeNull();
    expect(within(nav).getByRole("link", { name: "Investigations" })).toBeTruthy();
    expect(within(nav).getByRole("link", { name: "Modules" })).toBeTruthy();
  });

  it("lists analysis modules without a page of their own only by route, not in navigation", async () => {
    setup(mod("commands"), mod("graph"));
    renderAt("/");
    const nav = await screen.findByRole("navigation", { name: "Primary" });
    expect(within(nav).queryByRole("link", { name: "Commands" })).toBeNull();
    expect(within(nav).queryByRole("link", { name: "Relationships" })).toBeNull();
  });

  it("renders the page and nav entry when the module is available", async () => {
    setup(mod("alerts", { ui_routes: ["/alerts"], analyses: ["manual alerts"] }));
    renderAt("/alerts");
    expect(await screen.findByRole("heading", { level: 1, name: "Alerts" })).toBeTruthy();
    expect(within(screen.getByRole("navigation", { name: "Primary" })).getByRole("link", { name: "Alerts" })).toBeTruthy();
  });

  it("blocks nested and parameterised URLs owned by an unavailable module", async () => {
    setup(discoveryMissing, srcDisabled);
    renderAt("/discovery/anything/deeper");
    expect(await screen.findByRole("heading", { level: 1, name: "Module unavailable" })).toBeTruthy();
    expect(screen.getByText("analytics.baseline")).toBeTruthy();
    expect(screen.getByText("ranked review periods")).toBeTruthy();
  });

  it("blocks a disabled source module's setup page", async () => {
    setup(srcDisabled);
    renderAt("/setup/sources/src-1");
    expect(await screen.findByRole("heading", { level: 1, name: "Module unavailable" })).toBeTruthy();
    expect(screen.getByText("Disabled")).toBeTruthy();
    expect(screen.queryByRole("heading", { name: /Source: src-1/ })).toBeNull();
  });

  it("treats a module the server does not report as unavailable", async () => {
    setup(); // no inference module reported at all
    renderAt("/setup/models");
    expect(await screen.findByRole("heading", { level: 1, name: "Module unavailable" })).toBeTruthy();
    expect(screen.getByText("Not reported")).toBeTruthy();
  });

  it("moves focus to the new page heading after navigation", async () => {
    setup();
    renderAt("/");
    const nav = await screen.findByRole("navigation", { name: "Primary" });
    await userEvent.click(within(nav).getByRole("link", { name: "Findings" }));
    expect(document.activeElement).toBe(screen.getByRole("heading", { level: 1, name: "Findings" }));
  });
});
