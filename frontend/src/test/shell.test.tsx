import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

describe("shell", () => {
  it("collapses and expands navigation from the keyboard", async () => {
    stubApi({ "/modules": { body: modulesResponse([core]) } });
    renderAt("/");
    const toggle = await screen.findByRole("button", { name: "Collapse navigation" });
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(toggle.getAttribute("aria-controls")).toBe("primary-nav");

    const user = userEvent.setup();
    await user.tab(); // skip link
    await user.tab();
    expect(document.activeElement).toBe(toggle);
    await user.keyboard("{Enter}");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.textContent).toContain("Expand navigation");
    expect(document.querySelector(".shell")?.getAttribute("data-collapsed")).toBe("true");
    // Labels stay in the accessibility tree while collapsed.
    expect(within(screen.getByRole("navigation", { name: "Primary" })).getByRole("link", { name: "Overview" })).toBeTruthy();
    await user.keyboard(" ");
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
  });

  it("offers a skip link to the main landmark", async () => {
    stubApi({ "/modules": { body: modulesResponse([core]) } });
    renderAt("/");
    const skip = await screen.findByRole("link", { name: "Skip to content" });
    expect(skip.getAttribute("href")).toBe("#main");
    expect(screen.getByRole("main").id).toBe("main");
  });

  it("lists real module data on the Modules page", async () => {
    stubApi({ "/modules": { body: modulesResponse([core, mod("mod-b", { status: "incompatible", reason: "no common version", analyses: ["analysis-b"] })]) } });
    renderAt("/settings/modules");
    const table = await screen.findByRole("table");
    const rows = within(table).getAllByRole("row");
    expect(rows).toHaveLength(3);
    expect(within(rows[2]!).getByText("mod-b")).toBeTruthy();
    expect(within(rows[2]!).getByText("Incompatible")).toBeTruthy();
    expect(within(rows[2]!).getByText("analysis-b")).toBeTruthy();
  });
});
